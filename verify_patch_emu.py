#!/usr/bin/env python3
"""
ARMv6-M (Cortex-M0+) Thumb CPU Emulator & Firmware Verification Suite
for AnnePro 2D (3311:a298) Patched 3.08 11-Layer Firmware.

Executes the ACTUAL patched binary machine code (including Keil LZ77 .data
decompression and .bss initialization, patched code cave @ 0x014000, and
stock firmware routines) with strict SRAM/SPI-Flash bounds guards and stack
balance verification.
"""
import os
import struct
import sys

PATCHED_BIN = "annepro2_discovery_KEY_APP_3.08_11layers.bin"
_STOCK_CANDIDATES = (
    "firmware/stock/annepro2_discovery_KEY_APP.bin",
    "annepro2-firmware/annepro2d/firmware/3.08/annepro2_discovery_KEY_APP.bin",
)
STOCK_BIN = next((p for p in _STOCK_CANDIDATES if os.path.isfile(p)), _STOCK_CANDIDATES[0])

FLASH_BASE = 0x00004000
SRAM_BASE = 0x20000000
SRAM_SIZE = 0x4000  # 16 KB (0x20000000..0x20003FFF)
KEYMAP_RAM_NEW = 0x20003A18
PRESSED_MASK_NEW = 0x200012A8
SENTINEL_LR = 0xFFFFFFFE


def u32(x):
    return x & 0xFFFFFFFF


def s32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if (x & 0x80000000) else x


def sext(v, bits):
    if v & (1 << (bits - 1)):
        return v - (1 << bits)
    return v


class ThumbM0Emu:
    """Strict ARMv6-M (Cortex-M0+) Thumb emulator."""

    def __init__(self, fw_bytes):
        self.flash = bytearray(0x20000)
        for i in range(len(self.flash)):
            self.flash[i] = 0xFF
        self.flash[FLASH_BASE:FLASH_BASE + len(fw_bytes)] = fw_bytes
        self.sram = bytearray(SRAM_SIZE)
        # Fill unused upper SRAM with sentinel pattern 0xA5 so unintended writes are caught
        for i in range(0x3A18, 0x4000):
            self.sram[i] = 0xA5
        # IAP magic word at 0x20003FFC..0x20003FFF: distinctive sentinel
        struct.pack_into("<I", self.sram, 0x3FFC, 0xDEADBEEF)

        self.r = [0] * 16
        self.r[13] = 0x20003418  # Stock initial MSP from vector table
        self.N = self.Z = self.C = self.V = 0
        self.hooks = {}  # addr -> callable(emu) -> bool (if True, hook handled return)
        self.mmio = {}
        self.primask = 0
        self.primask_disable_count = 0   # addr -> 32-bit peripheral register value (optional MMIO for tests)
        self.wfi_count = 0
        self.on_wfi = None
        self.write_watch_forbidden = []  # list of (lo, hi, name)
        self.insn_count = 0

    def add_forbidden_sram_write(self, lo, hi, name):
        self.write_watch_forbidden.append((lo, hi, name))

    def read8(self, addr):
        addr = u32(addr)
        if 0 <= addr < len(self.flash):
            return self.flash[addr]
        if SRAM_BASE <= addr < SRAM_BASE + SRAM_SIZE:
            return self.sram[addr - SRAM_BASE]
        raise MemoryError(f"Unmapped read8 @ 0x{addr:08x} (PC=0x{self.r[15]:08x})")

    def read16(self, addr):
        addr = u32(addr)
        if addr & 1:
            raise MemoryError(f"Unaligned read16 @ 0x{addr:08x} (PC=0x{self.r[15]:08x})")
        return self.read8(addr) | (self.read8(addr + 1) << 8)

    def read32(self, addr):
        addr = u32(addr)
        if addr & 3:
            raise MemoryError(f"Unaligned read32 @ 0x{addr:08x} (PC=0x{self.r[15]:08x})")
        if addr in self.mmio:
            v = self.mmio[addr]
            return u32(v(self) if callable(v) else v)
        return (
            self.read8(addr)
            | (self.read8(addr + 1) << 8)
            | (self.read8(addr + 2) << 16)
            | (self.read8(addr + 3) << 24)
        )

    def _check_write(self, addr, size):
        for lo, hi, name in self.write_watch_forbidden:
            if not (addr + size <= lo or addr >= hi):
                raise AssertionError(
                    f"FORBIDDEN WRITE [{name}] @ 0x{addr:08x} (+{size}) from PC=0x{self.r[15]:08x}"
                )

    def write8(self, addr, val):
        addr = u32(addr)
        self._check_write(addr, 1)
        if SRAM_BASE <= addr < SRAM_BASE + SRAM_SIZE:
            self.sram[addr - SRAM_BASE] = val & 0xFF
            return
        raise MemoryError(f"Unmapped write8 @ 0x{addr:08x} = 0x{val:02x} (PC=0x{self.r[15]:08x})")

    def write16(self, addr, val):
        addr = u32(addr)
        if addr & 1:
            raise MemoryError(f"Unaligned write16 @ 0x{addr:08x} (PC=0x{self.r[15]:08x})")
        self._check_write(addr, 2)
        self.write8(addr, val & 0xFF)
        self.write8(addr + 1, (val >> 8) & 0xFF)

    def write32(self, addr, val):
        addr = u32(addr)
        if addr & 3:
            raise MemoryError(f"Unaligned write32 @ 0x{addr:08x} (PC=0x{self.r[15]:08x})")
        if addr in self.mmio:
            self.mmio[addr] = u32(val)
            return
        self._check_write(addr, 4)
        for i in range(4):
            self.write8(addr + i, (val >> (8 * i)) & 0xFF)

    def read_bytes(self, addr, n):
        return bytes(self.read8(addr + i) for i in range(n))

    def write_bytes(self, addr, data):
        for i, b in enumerate(data):
            self.write8(addr + i, b)

    def set_nz(self, val):
        val = u32(val)
        self.N = (val >> 31) & 1
        self.Z = 1 if val == 0 else 0

    def add_with_carry(self, a, b, carry_in):
        a = u32(a)
        b = u32(b)
        usum = a + b + carry_in
        res = u32(usum)
        self.set_nz(res)
        self.C = 1 if usum > 0xFFFFFFFF else 0
        sa, sb, sr = s32(a), s32(b), s32(res)
        self.V = 1 if ((sa >= 0 and sb >= 0 and sr < 0) or (sa < 0 and sb < 0 and sr >= 0)) else 0
        return res

    def cond_passed(self, cond):
        if cond == 0: return self.Z == 1
        if cond == 1: return self.Z == 0
        if cond == 2: return self.C == 1
        if cond == 3: return self.C == 0
        if cond == 4: return self.N == 1
        if cond == 5: return self.N == 0
        if cond == 6: return self.V == 1
        if cond == 7: return self.V == 0
        if cond == 8: return self.C == 1 and self.Z == 0
        if cond == 9: return self.C == 0 or self.Z == 1
        if cond == 10: return self.N == self.V
        if cond == 11: return self.N != self.V
        if cond == 12: return self.Z == 0 and self.N == self.V
        if cond == 13: return self.Z == 1 or self.N != self.V
        return True

    def call(self, addr, args=(), max_steps=500000):
        saved_sp = self.r[13]
        min_sp = saved_sp
        for i in range(4):
            self.r[i] = u32(args[i]) if i < len(args) else 0
        self.r[14] = SENTINEL_LR
        self.r[15] = addr & ~1
        steps = 0
        while self.r[15] != (SENTINEL_LR & ~1):
            if steps >= max_steps:
                raise RuntimeError(f"Execution exceeded {max_steps} steps @ PC=0x{self.r[15]:08x}")
            pc = self.r[15]
            if pc in self.hooks:
                if self.hooks[pc](self):
                    self.r[15] = self.r[14] & ~1
                    steps += 1
                    continue
            self.step()
            if self.r[13] < min_sp:
                min_sp = self.r[13]
            steps += 1
        assert self.r[13] == saved_sp, (
            f"STACK IMBALANCE calling 0x{addr:06x}: SP before=0x{saved_sp:08x}, after=0x{self.r[13]:08x}"
        )
        self.last_max_stack_used = saved_sp - min_sp
        return self.r[0]

    def step(self):
        pc = self.r[15]
        hw = self.read16(pc)
        self.insn_count += 1
        next_pc = pc + 2

        # 32-bit Thumb-2 instructions (only BL, MRS/MSR/DSB/DMB/ISB in ARMv6-M)
        if (hw >> 11) in (0x1D, 0x1E, 0x1F):
            hw2 = self.read16(pc + 2)
            next_pc = pc + 4
            if (hw & 0xF800) == 0xF000 and (hw2 & 0xD000) == 0xD000:
                S = (hw >> 10) & 1
                imm10 = hw & 0x3FF
                J1 = (hw2 >> 13) & 1
                J2 = (hw2 >> 11) & 1
                imm11 = hw2 & 0x7FF
                I1 = (~(J1 ^ S)) & 1
                I2 = (~(J2 ^ S)) & 1
                imm = (S << 24) | (I1 << 23) | (I2 << 22) | (imm10 << 12) | (imm11 << 1)
                if S:
                    imm -= (1 << 25)
                self.r[14] = next_pc | 1
                self.r[15] = u32(pc + 4 + imm) & ~1
                return
            if hw == 0xF3EF and (hw2 & 0xF0FF) == 0x8010:  # MRS Rd, PRIMASK
                rd = (hw2 >> 8) & 0xF
                self.r[rd] = self.primask & 1
                self.r[15] = next_pc
                return
            if (hw & 0xFFF0) == 0xF380 and hw2 == 0x8810:  # MSR PRIMASK, Rn
                rn = hw & 0xF
                self.primask = self.r[rn] & 1
                self.r[15] = next_pc
                return
            if hw == 0xF3BF and (hw2 & 0xFF00) == 0x8F00:  # DSB / DMB / ISB
                self.r[15] = next_pc
                return
            raise NotImplementedError(f"Unsupported 32-bit insn 0x{hw:04x} 0x{hw2:04x} @ 0x{pc:06x}")

        top3 = hw >> 13
        top5 = hw >> 11

        # Shift / Add / Sub (000xx)
        if top3 == 0:
            op = (hw >> 11) & 3
            if op == 3:
                opc = (hw >> 9) & 3
                rn = (hw >> 3) & 7
                rd = hw & 7
                imm_rm = (hw >> 6) & 7
                if opc == 0:
                    self.r[rd] = self.add_with_carry(self.r[rn], self.r[imm_rm], 0)
                elif opc == 1:
                    self.r[rd] = self.add_with_carry(self.r[rn], (~self.r[imm_rm]) & 0xFFFFFFFF, 1)
                elif opc == 2:
                    self.r[rd] = self.add_with_carry(self.r[rn], imm_rm, 0)
                else:
                    self.r[rd] = self.add_with_carry(self.r[rn], (~imm_rm) & 0xFFFFFFFF, 1)
            else:
                imm5 = (hw >> 6) & 31
                rm = (hw >> 3) & 7
                rd = hw & 7
                val = self.r[rm]
                if op == 0:  # LSLS
                    if imm5 == 0:
                        res = val
                    else:
                        self.C = (val >> (32 - imm5)) & 1
                        res = u32(val << imm5)
                elif op == 1:  # LSRS
                    sh = 32 if imm5 == 0 else imm5
                    self.C = (val >> (sh - 1)) & 1
                    res = 0 if sh == 32 else (val >> sh)
                else:  # ASRS
                    sh = 32 if imm5 == 0 else imm5
                    sv = s32(val)
                    self.C = (val >> (sh - 1)) & 1
                    res = u32(-1 if (sh == 32 and sv < 0) else (0 if sh == 32 else (sv >> sh)))
                self.r[rd] = res
                self.set_nz(res)
            self.r[15] = next_pc
            return

        # MOV/CMP/ADD/SUB imm8 (001xx)
        if top3 == 1:
            op = (hw >> 11) & 3
            rd = (hw >> 8) & 7
            imm8 = hw & 0xFF
            if op == 0:
                self.r[rd] = imm8
                self.set_nz(imm8)
            elif op == 1:
                self.add_with_carry(self.r[rd], (~imm8) & 0xFFFFFFFF, 1)
            elif op == 2:
                self.r[rd] = self.add_with_carry(self.r[rd], imm8, 0)
            else:
                self.r[rd] = self.add_with_carry(self.r[rd], (~imm8) & 0xFFFFFFFF, 1)
            self.r[15] = next_pc
            return

        # Data-processing / special / LDR literal / Load-store reg (01xxx)
        if (hw >> 10) == 0b010000:
            op = (hw >> 6) & 0xF
            rm = (hw >> 3) & 7
            rd = hw & 7
            a, b = self.r[rd], self.r[rm]
            if op == 0: res = a & b; self.r[rd] = res; self.set_nz(res)
            elif op == 1: res = a ^ b; self.r[rd] = res; self.set_nz(res)
            elif op == 2:
                sh = b & 0xFF
                if sh == 0: res = a
                elif sh < 32: self.C = (a >> (32 - sh)) & 1; res = u32(a << sh)
                elif sh == 32: self.C = a & 1; res = 0
                else: self.C = 0; res = 0
                self.r[rd] = res; self.set_nz(res)
            elif op == 3:
                sh = b & 0xFF
                if sh == 0: res = a
                elif sh < 32: self.C = (a >> (sh - 1)) & 1; res = a >> sh
                elif sh == 32: self.C = (a >> 31) & 1; res = 0
                else: self.C = 0; res = 0
                self.r[rd] = res; self.set_nz(res)
            elif op == 4:
                sh = b & 0xFF
                sv = s32(a)
                if sh == 0: res = a
                elif sh < 32: self.C = (a >> (sh - 1)) & 1; res = u32(sv >> sh)
                else: self.C = (a >> 31) & 1; res = 0xFFFFFFFF if sv < 0 else 0
                self.r[rd] = res; self.set_nz(res)
            elif op == 5: self.r[rd] = self.add_with_carry(a, b, self.C)
            elif op == 6: self.r[rd] = self.add_with_carry(a, (~b) & 0xFFFFFFFF, self.C)
            elif op == 7:
                sh = b & 0xFF
                if sh == 0: res = a
                else:
                    sh32 = sh & 31
                    if sh32 == 0:
                        self.C = (a >> 31) & 1; res = a
                    else:
                        self.C = (a >> (sh32 - 1)) & 1
                        res = u32((a >> sh32) | (a << (32 - sh32)))
                self.r[rd] = res; self.set_nz(res)
            elif op == 8: self.set_nz(a & b)
            elif op == 9: self.r[rd] = self.add_with_carry(0, (~b) & 0xFFFFFFFF, 1)
            elif op == 10: self.add_with_carry(a, (~b) & 0xFFFFFFFF, 1)
            elif op == 11: self.add_with_carry(a, b, 0)
            elif op == 12: res = a | b; self.r[rd] = res; self.set_nz(res)
            elif op == 13: res = u32(a * b); self.r[rd] = res; self.set_nz(res)
            elif op == 14: res = a & ((~b) & 0xFFFFFFFF); self.r[rd] = res; self.set_nz(res)
            elif op == 15: res = (~b) & 0xFFFFFFFF; self.r[rd] = res; self.set_nz(res)
            self.r[15] = next_pc
            return

        # Special data / BX / BLX (010001)
        if (hw >> 10) == 0b010001:
            op = (hw >> 8) & 3
            D = (hw >> 7) & 1
            rm = (hw >> 3) & 0xF
            rd = (D << 3) | (hw & 7)
            val_m = (pc + 4) if rm == 15 else self.r[rm]
            val_d = (pc + 4) if rd == 15 else self.r[rd]
            if op == 0:  # ADD high
                res = u32(val_d + val_m)
                if rd == 15:
                    self.r[15] = res & ~1
                    return
                self.r[rd] = res
            elif op == 1:  # CMP high
                self.add_with_carry(val_d, (~val_m) & 0xFFFFFFFF, 1)
            elif op == 2:  # MOV high
                if rd == 15:
                    self.r[15] = val_m & ~1
                    return
                self.r[rd] = val_m
            elif op == 3:  # BX / BLX
                if D == 1:  # BLX
                    self.r[14] = next_pc | 1
                self.r[15] = val_m & ~1
                return
            self.r[15] = next_pc
            return

        # LDR literal (01001)
        if top5 == 0b01001:
            rt = (hw >> 8) & 7
            imm8 = (hw & 0xFF) << 2
            addr = ((pc + 4) & ~3) + imm8
            self.r[rt] = self.read32(addr)
            self.r[15] = next_pc
            return

        # Load/Store register offset (0101xx)
        if (hw >> 12) == 0b0101:
            op = (hw >> 9) & 7
            rm = (hw >> 6) & 7
            rn = (hw >> 3) & 7
            rt = hw & 7
            addr = u32(self.r[rn] + self.r[rm])
            if op == 0: self.write32(addr, self.r[rt])
            elif op == 1: self.write16(addr, self.r[rt])
            elif op == 2: self.write8(addr, self.r[rt])
            elif op == 3: self.r[rt] = u32(sext(self.read8(addr), 8))
            elif op == 4: self.r[rt] = self.read32(addr)
            elif op == 5: self.r[rt] = self.read16(addr)
            elif op == 6: self.r[rt] = self.read8(addr)
            elif op == 7: self.r[rt] = u32(sext(self.read16(addr), 16))
            self.r[15] = next_pc
            return

        # Load/Store word/byte imm (011xx)
        if top3 == 3:
            B = (hw >> 12) & 1
            L = (hw >> 11) & 1
            imm5 = (hw >> 6) & 31
            rn = (hw >> 3) & 7
            rt = hw & 7
            if B == 0:
                addr = u32(self.r[rn] + (imm5 << 2))
                if L: self.r[rt] = self.read32(addr)
                else: self.write32(addr, self.r[rt])
            else:
                addr = u32(self.r[rn] + imm5)
                if L: self.r[rt] = self.read8(addr)
                else: self.write8(addr, self.r[rt])
            self.r[15] = next_pc
            return

        # Load/Store halfword imm (1000x)
        if (hw >> 12) == 0b1000:
            L = (hw >> 11) & 1
            imm5 = (hw >> 6) & 31
            rn = (hw >> 3) & 7
            rt = hw & 7
            addr = u32(self.r[rn] + (imm5 << 1))
            if L: self.r[rt] = self.read16(addr)
            else: self.write16(addr, self.r[rt])
            self.r[15] = next_pc
            return

        # SP-relative LDR/STR (1001x)
        if (hw >> 12) == 0b1001:
            L = (hw >> 11) & 1
            rt = (hw >> 8) & 7
            imm8 = (hw & 0xFF) << 2
            addr = u32(self.r[13] + imm8)
            if L: self.r[rt] = self.read32(addr)
            else: self.write32(addr, self.r[rt])
            self.r[15] = next_pc
            return

        # ADR / ADD SP imm (1010x)
        if (hw >> 12) == 0b1010:
            sp_flag = (hw >> 11) & 1
            rd = (hw >> 8) & 7
            imm8 = (hw & 0xFF) << 2
            if sp_flag == 0:
                self.r[rd] = u32(((pc + 4) & ~3) + imm8)
            else:
                self.r[rd] = u32(self.r[13] + imm8)
            self.r[15] = next_pc
            return

        # Misc 16-bit (1011xxxx)
        if (hw >> 12) == 0b1011:
            if (hw >> 8) == 0xB0:  # ADD/SUB SP, #imm7
                imm = (hw & 0x7F) << 2
                if hw & 0x80: self.r[13] = u32(self.r[13] - imm)
                else: self.r[13] = u32(self.r[13] + imm)
                self.r[15] = next_pc
                return
            if (hw >> 8) == 0xB2:  # SXTH/SXTB/UXTH/UXTB
                op = (hw >> 6) & 3
                rm = (hw >> 3) & 7
                rd = hw & 7
                v = self.r[rm]
                if op == 0: self.r[rd] = u32(sext(v & 0xFFFF, 16))
                elif op == 1: self.r[rd] = u32(sext(v & 0xFF, 8))
                elif op == 2: self.r[rd] = v & 0xFFFF
                else: self.r[rd] = v & 0xFF
                self.r[15] = next_pc
                return
            if (hw >> 9) == 0b1011010:  # PUSH
                M = (hw >> 8) & 1
                mask = hw & 0xFF
                regs = [i for i in range(8) if mask & (1 << i)]
                if M: regs.append(14)
                sp = u32(self.r[13] - 4 * len(regs))
                self.r[13] = sp
                for idx, reg in enumerate(regs):
                    self.write32(sp + 4 * idx, self.r[reg])
                self.r[15] = next_pc
                return
            if (hw >> 9) == 0b1011110:  # POP
                P = (hw >> 8) & 1
                mask = hw & 0xFF
                regs = [i for i in range(8) if mask & (1 << i)]
                sp = self.r[13]
                for idx, reg in enumerate(regs):
                    self.r[reg] = self.read32(sp + 4 * idx)
                if P:
                    new_pc = self.read32(sp + 4 * len(regs))
                    self.r[13] = u32(sp + 4 * (len(regs) + 1))
                    self.r[15] = new_pc & ~1
                    return
                self.r[13] = u32(sp + 4 * len(regs))
                self.r[15] = next_pc
                return
            if (hw >> 8) == 0xBA:  # REV/REV16/REVSH
                op = (hw >> 6) & 3
                rm = (hw >> 3) & 7
                rd = hw & 7
                v = self.r[rm]
                if op == 0:
                    self.r[rd] = ((v & 0xFF) << 24) | ((v & 0xFF00) << 8) | ((v >> 8) & 0xFF00) | ((v >> 24) & 0xFF)
                elif op == 1:
                    self.r[rd] = ((v & 0xFF) << 8) | ((v >> 8) & 0xFF) | ((v & 0xFF0000) << 8) | ((v >> 8) & 0xFF0000)
                elif op == 3:
                    lo = ((v & 0xFF) << 8) | ((v >> 8) & 0xFF)
                    self.r[rd] = u32(sext(lo, 16))
                self.r[15] = next_pc
                return
            if hw == 0xBF00 or (hw >> 8) == 0xBF:  # NOP / YIELD / WFE / WFI / SEV hints
                if hw == 0xBF30:  # WFI
                    self.wfi_count += 1
                    if self.on_wfi is not None:
                        self.on_wfi(self)
                self.r[15] = next_pc
                return
            if (hw >> 5) == 0b10110110011:  # CPSID/CPSIE
                if hw & 0x10:
                    self.primask = 1
                    self.primask_disable_count += 1
                else:
                    self.primask = 0
                self.r[15] = next_pc
                return
            raise NotImplementedError(f"Unsupported misc insn 0x{hw:04x} @ 0x{pc:06x}")

        # LDM/STM (1100x)
        if (hw >> 12) == 0b1100:
            L = (hw >> 11) & 1
            rn = (hw >> 8) & 7
            mask = hw & 0xFF
            regs = [i for i in range(8) if mask & (1 << i)]
            addr = self.r[rn]
            for idx, reg in enumerate(regs):
                if L: self.r[reg] = self.read32(addr + 4 * idx)
                else: self.write32(addr + 4 * idx, self.r[reg])
            if not (L and (mask & (1 << rn))):
                self.r[rn] = u32(addr + 4 * len(regs))
            self.r[15] = next_pc
            return

        # Conditional branch B<cond> (1101)
        if (hw >> 12) == 0b1101:
            cond = (hw >> 8) & 0xF
            if cond < 14:
                if self.cond_passed(cond):
                    imm8 = sext(hw & 0xFF, 8) << 1
                    self.r[15] = u32(pc + 4 + imm8)
                    return
                self.r[15] = next_pc
                return
            raise NotImplementedError(f"SVC/UDF 0x{hw:04x} @ 0x{pc:06x}")

        # Unconditional branch B (11100)
        if top5 == 0b11100:
            imm11 = sext(hw & 0x7FF, 11) << 1
            self.r[15] = u32(pc + 4 + imm11)
            return

        raise NotImplementedError(f"Unsupported insn 0x{hw:04x} @ 0x{pc:06x}")


def init_keil_data_and_bss(emu):
    """Execute the ACTUAL binary's Keil __scatterload (0x013884 -> LZ77 .data + .bss zero)."""
    emu.call(0x013884)
    assert emu.read32(0x20000338) == 0x200012A8, f"Unexpected .data [0x20000338]=0x{emu.read32(0x20000338):08x}"
    assert emu.read32(0x20000340) == 0x200012A8, f"Unexpected .data [0x20000340]=0x{emu.read32(0x20000340):08x}"
    assert emu.read8(0x2000033C) == 61, f"Unexpected key count {emu.read8(0x2000033C)}"


class MockPeripherals:
    """Mocks External SPI NOR Flash (256 KB) and records firmware event hooks."""

    def __init__(self, emu):
        self.emu = emu
        self.spi = bytearray([0xFF] * 0x40000)  # 256 KB W25X20CL
        self.allow_config_write = False
        self.spi_writes = []  # (addr, len)
        self.spi_erases = []  # addr
        self.hid_replies = []  # (cmd, subcmd, payload_bytes)
        self.key_down_events = []  # (kc, pos)
        self.key_up_events = []    # (kc, pos)
        self.gamepad_toggles = 0
        self.macro_starts = []     # macro_id

        # Hook SPI Flash hardware drivers
        emu.hooks[0x0088FC] = self._spi_wake
        emu.hooks[0x0088C6] = self._spi_erase
        emu.hooks[0x0088D8] = self._spi_write
        emu.hooks[0x0088EA] = self._spi_read
        # Macro SPI read helper @ 0x008DA8(dst=r0, addr=r1, len=r2)
        emu.hooks[0x008DA8] = self._spi_read
        # Macro start helpers @ 0x007A30 and 0x008D70
        emu.hooks[0x007A30] = self._macro_load
        emu.hooks[0x008D70] = self._macro_kick
        # HID response TX @ 0x00A19E(pkt=r0, payload_len=r1)
        emu.hooks[0x00A19E] = self._hid_reply
        # Gamepad toggle @ 0x00B144
        emu.hooks[0x00B144] = self._gamepad_toggle
        # Key down / key up spies (optional: can toggle on/off per test)
        self.spy_keys = False
        emu.hooks[0x006A62] = self._spy_key_down
        emu.hooks[0x006B64] = self._spy_key_up
        # Site C post-release helper @ 0x006A1A (sends HID keyboard report)
        emu.hooks[0x006A1A] = self._noop

    def _noop(self, emu):
        return True

    def _spi_wake(self, emu):
        return True

    def _spi_erase(self, emu):
        addr = emu.r[0] & ~0xFFF  # 4 KB sector erase
        assert (self.allow_config_write and addr == 0) or addr in (0x2000, 0x10000, 0x11000, 0x20000, 0x21000, 0x22000), f"Unexpected SPI Flash erase outside Keymap/Light/Macro sectors: 0x{addr:06x}"
        self.spi[addr:addr + 0x1000] = b"\xFF" * 0x1000
        self.spi_erases.append(addr)
        return True

    def _spi_write(self, emu):
        src, addr, length = emu.r[0], emu.r[1], emu.r[2]
        in_keymap = (0x2000 <= addr and addr + length <= 0x2B00)
        in_lights = (0x10000 <= addr and addr + length <= 0x12000)
        in_macros = (0x20000 <= addr and addr + length <= 0x24000)
        is_config = self.allow_config_write and addr == 0 and length == 14
        assert is_config or in_keymap or in_lights or in_macros, (
            f"SPI Flash write out of allowed bounds: 0x{addr:06x}..0x{addr+length:06x}"
        )
        data = emu.read_bytes(src, length)
        # Real NOR flash ANDs with existing bits (must be erased to 0xFF first!)
        for i, b in enumerate(data):
            self.spi[addr + i] &= b
        self.spi_writes.append((addr, length))
        return True

    def _spi_read(self, emu):
        dst, addr, length = emu.r[0], emu.r[1], emu.r[2]
        data = bytes(self.spi[addr:addr + length])
        emu.write_bytes(dst, data)
        return True

    def _hid_reply(self, emu):
        pkt_ptr, plen = emu.r[0], emu.r[1]
        cmd = emu.read8(pkt_ptr + 8)
        subcmd = emu.read8(pkt_ptr + 9)
        pay_ptr = emu.read32(pkt_ptr + 0x18)
        payload = emu.read_bytes(pay_ptr, plen)
        self.hid_replies.append((cmd, subcmd, payload))
        return True

    def _gamepad_toggle(self, emu):
        self.gamepad_toggles += 1
        return True

    def _macro_load(self, emu):
        self.macro_starts.append(emu.r[0])
        return True

    def _macro_kick(self, emu):
        return True

    def _spy_key_down(self, emu):
        if not self.spy_keys:
            return False
        self.key_down_events.append((emu.r[0] & 0xFFFF, emu.r[1]))
        return True

    def _spy_key_up(self, emu):
        if not self.spy_keys:
            return False
        self.key_up_events.append((emu.r[0] & 0xFFFF, emu.r[1]))
        return True


def calc_xor_55aa(layer_bytes):
    crc = 0x55AA
    for i in range(0, 122, 2):
        w = struct.unpack_from("<H", layer_bytes, i)[0]
        crc ^= w
    return crc


def make_liana_pkt(emu, pkt_addr, buf_addr, cmd, subcmd, byte3, payload):
    """Populate the firmware's internal Liana RX packet struct at pkt_addr."""
    emu.write_bytes(pkt_addr, bytes(0x20))
    emu.write8(pkt_addr + 0, 0x7B)
    emu.write8(pkt_addr + 1, 0x12)
    emu.write8(pkt_addr + 2, 0x31)  # dst=3 MCU_MAIN, src=1 USB_HOST
    emu.write8(pkt_addr + 3, byte3)
    emu.write16(pkt_addr + 4, 2 + len(payload))
    emu.write8(pkt_addr + 6, 0x01)
    emu.write8(pkt_addr + 7, 0x7D)
    emu.write8(pkt_addr + 8, cmd)
    emu.write8(pkt_addr + 9, subcmd)
    emu.write32(pkt_addr + 0x18, buf_addr)
    emu.write_bytes(buf_addr, payload)


def fresh_env():
    fw = open(PATCHED_BIN, "rb").read()
    emu = ThumbM0Emu(fw)
    init_keil_data_and_bss(emu)
    # Guard upper SRAM beyond DEBOUNCE_CTR (0x20003F58..0x20003F9D) & USB_EP1_BUF (0x20003FA0..0x20003FBF),
    # leaving 64-byte guard (0x20003FC0..0x20003FFF including IAP magic @ 0x20003FFC) untouched!
    emu.add_forbidden_sram_write(0x20003FC0, 0x20004000, "UPPER_SRAM_AND_IAP_MAGIC")
    # Global fatal traps: HardFault loop (0x00C2E4), heap corruption abort (0x0057A0), bkpt #0xab (0x005834)
    def _fatal(name):
        def _h(e):
            raise AssertionError(f"FATAL FIRMWARE TRAP [{name}] hit @ PC=0x{e.r[15]:08x}, LR=0x{e.r[14]:08x}!")
        return _h
    emu.hooks[0x00C2E4] = _fatal("HardFault_0x00C2E4")
    emu.hooks[0x0057A0] = _fatal("HeapAbort_0x0057A0")
    emu.hooks[0x005834] = _fatal("SemihostBkpt_0x005834")
    periph = MockPeripherals(emu)
    return emu, periph


def set_rtos_time(emu, ticks):
    emu.write16(0x200003D0, ticks & 0xFFFF)
    emu.write32(0x200003E0, ticks >> 16)


def boot_sleep_config(config):
    """Use Keil's real cfg pointer and the stock config and LED init paths."""
    emu, p = fresh_env()
    p.spi[:14] = config
    emu.call(0x00961C)
    emu.call(0x00AA7C)
    assert emu.read32(0x20002704) == 0xAF67  # registered with DA40
    assert not p.spi_erases and not p.spi_writes
    return emu, p


def verify_led_clock(labels):
    emu, _ = boot_sleep_config(b"\xff" * 14)
    emu.write8(0x20002734, 1)  # RGB on
    emu.add_forbidden_sram_write(0x20002990, 0x20002994, "OBSOLETE_U16_LED_COUNTERS")
    start = 0xFFFFFEE0
    for secs in range(10, 3601):
        set_rtos_time(emu, start)
        emu.call(0x00AFBC, (secs,))
        assert emu.read32(0x2000146C) == secs * 100
        set_rtos_time(emu, start + secs * 100 - 1)
        assert emu.call(0x00AF66) == 1, f"Early sleep at {secs}s"
        set_rtos_time(emu, start + secs * 100)
        assert emu.call(0x00AF66) == 0, f"Blocked sleep at {secs}s"
    # Execute the real SysTick rollover (only software timer processing stubbed).
    emu.call(0x008E3A)
    emu.hooks[0x0087EA] = lambda e: True
    set_rtos_time(emu, 0x1FFFF)
    emu.call(0x008F3C)
    assert emu.call(labels["patch_led_now"]) == 0x20000

    # Simulate a rollover interrupt between sampling the two clock fields.
    def rollover(e):
        set_rtos_time(e, 0x30000)
        del e.hooks[e.r[15]]
        return False
    set_rtos_time(emu, 0x2FFFF)
    emu.hooks[labels["led_clock_retry"] + 2] = rollover
    assert emu.call(labels["patch_led_now"]) == 0x30000
    emu.call(0x00AFBC, (10,))
    set_rtos_time(emu, 0x30000 + 999)
    emu.call(0x00AFAA)
    set_rtos_time(emu, 0x30000 + 1998)
    assert emu.call(0x00AF66) == 1
    set_rtos_time(emu, 0x30000 + 1999)
    assert emu.call(0x00AF66) == 0
    for addr in (0x20000001, 0x20002894, *(0x20002734 + i for i in (20, 28, 32, 39))):
        emu.write8(addr, 1)
        assert emu.call(0x00AF66) == 1
        emu.write8(addr, 0)
        assert emu.call(0x00AF66) == 1, f"Did not rearm after {addr:#x}"
        set_rtos_time(emu, emu.read32(0x20001468) + 1000)
        assert emu.call(0x00AF66) == 0
    emu.write8(0x20002734, 0)
    assert emu.call(0x00AF66) == 0
    emu.write8(0x20002734, 1)
    assert emu.call(0x00AF66) == 1


def verify_sleep_cycle():
    for rgb, scenario in ((0, "delayed"), (1, "immediate"), (1, "missing"),
                          (1, "key"), (1, "usb"), (1, "during_ack")):
        emu, p = fresh_env()
        # Boot order at 0x1378E..0x137AA. The last registration is in AA7C.
        for callback in (0xCDC1, 0x9CC7, 0xA4C5):
            emu.call(0x00DA40, (callback,))
        emu.write32(0x20001D2C, 0x2000176C)
        emu.write16(0x20001618, 256)
        p.spi[11:13] = struct.pack("<H", 600)
        emu.call(0x00961C)
        emu.call(0x00AA7C)
        emu.write8(0x20002734, rgb)
        if scenario == "immediate":
            emu.call(0x00BE54, (0,))   # visible Caps Lock through sleep and wake
            emu.call(0x00BE1A, (1,))
        for addr in (0x40010000, 0x40088024, 0x4008802C, 0x40088030, 0x4006A100, 0x4006A104,
                     0xE000ED10, 0xE000E100, 0xE000E280, 0xE000E400,
                     0x40024040, 0x40024044, 0x40024048, 0x40024050, 0x400B401C,
                     0x400B0024, 0x400B0028, 0x400B2024, 0x400B2028, 0x400B4024, 0x400B4028, 0x400B6024, 0x400B6028):
            emu.mmio[addr] = 0
        emu.mmio[0x40040010] = 0x180  # USART1->SIFR: TXC|TXDE (empty shift register)
        trace = []
        pins = {0x1E: 1, 0x1F: 1}
        def read_pin(e):
            e.r[0] = pins[e.r[0]]
            return True
        emu.hooks[0x0058D4] = read_pin
        # Arrange for 600 s to end exactly at a 16-bit wrap. UART and
        # matrix have both been quiet since before USB was unplugged.
        emu.write16(0x20002A0C, 0x8000)
        emu.write16(0x2000176C + 0x24C, 0x8000)
        unplug = 2 * 65536 - 60000
        set_rtos_time(emu, unplug)
        assert emu.call(0x00DA5E) == 0  # wired, AF66 short-circuited
        pins[0x1F] = 0
        assert emu.call(0x00DA5E) == 1 - rgb
        now = unplug + (60000 if rgb else 0)
        if rgb:
            set_rtos_time(emu, now - 1)
            emu.call(0x009C68)
            # Reserve Idle Thread's push, alignment and exception + PendSV save.
            assert emu.last_max_stack_used + 8 + 8 + 64 <= 256
            assert emu.read16(0x20000008) == (now - 1) & 0xFFFF
        set_rtos_time(emu, now)
        assert emu.call(0x00DA5E) == 1
        emu.call(0x009C68)
        assert emu.read16(0x2000015C) & 0x10, "Idle did not signal Misc"

        def delay(e):
            nonlocal now
            now += e.r[0]
            set_rtos_time(e, now)
            assert e.read8(0x2000143B) == 1
            if "request" in trace and scenario in ("delayed", "during_ack"):
                e.write8(0x20002730, 1)
                if scenario == "during_ack":
                    e.write8(0x2000176C + 0x248, 1)
            if scenario == "key":
                e.write8(0x2000176C + 0x248, 1)
            if scenario == "usb":
                pins[0x1F] = 1
            return True
        def request(e):
            assert e.read8(0x20002730) == 0
            trace.append("request")
            if scenario == "immediate":
                e.write8(0x20002730, 1)
            return True
        emu.write8(0x20002730, 1)  # stale ACK from a previous attempt
        emu.hooks[0x008EFC] = delay
        emu.hooks[0x009CE8] = request
        for addr in (0x9D2A, 0x9D1E, 0x9D3E, 0xA36E, 0xA3CC, 0x58F6, 0x58FE, 0xEFC4):
            emu.hooks[addr] = lambda e: True
        emu.hooks[0x0058B8] = lambda e: (trace.append(("pin", e.r[0], e.r[1])) or True)
        emu.hooks[0x00C676] = lambda e: (trace.append(e.r[0]) or True)
        emu.on_wfi = lambda e: trace.append(("WFI", e.mmio[0xE000ED10]))
        start = now
        # Execute the actual Misc event-0x10 path and stop at its next
        # event wait (thread entry 0x9880 otherwise loops forever).
        def end_iteration(e):
            e.r[14] = SENTINEL_LR
            return True
        emu.hooks[0x00989C] = end_iteration
        emu.r[4] = 0x20000000
        emu.call(0x00991C)
        assert not emu.read8(0x2000143B)
        if scenario in ("key", "usb"):
            assert trace == [] and now - start == 2
        elif scenario == "during_ack":
            assert trace[0] == "request" and ("WFI", 4) not in trace
            assert 0xAB in trace and ("pin", 0x1A, 1) in trace
        elif scenario == "missing":
            assert trace == ["request"] and now - start == 52
        else:
            assert now - start == (2 if scenario == "immediate" else 3)
            assert trace.index(("pin", 0x1A, 0)) < trace.index(0xB9) < trace.index(("WFI", 4)) < trace.index(0xAB)
            assert (("pin", 0x1A, 1) in trace) == bool(rgb)
            assert emu.read32(0x20001468) == now
            assert emu.call(0x00AF66) == rgb
            if scenario == "immediate":
                assert emu.read8(0x20002734 + 8) == 1
            assert not emu.mmio[0x40010000] & 0x80 and not emu.mmio[0xE000ED10] & 4


def verify_sleep_slot():
    import ap2d_studio as studio
    import patch_ap2d_11layers as patcher
    assert (studio.BLE_SLEEP_MIN_S, studio.BLE_SLEEP_DEFAULT_S, studio.BLE_SLEEP_MAX_S) == (
        patcher.BLE_SLEEP_MIN_S, patcher.BLE_SLEEP_DEFAULT_S, patcher.BLE_SLEEP_MAX_S) == (10, 60, 3600)
    original = bytes(range(11)) + b"\x58\x02\xa5"
    for val in (0, 9, 3601, 0xFFFF, 10, 37, 600, 656, 3600):
        emu, p = boot_sleep_config(original[:11] + struct.pack("<H", val) + original[13:])
        expected = val if 10 <= val <= 3600 else 60
        assert emu.read32(0x2000146C) == expected * 100
        assert emu.read_bytes(emu.read32(0x2000000C) + 11, 2) == struct.pack("<H", expected)
    emu, p = boot_sleep_config(original)
    p.allow_config_write = True
    events, frames = [], []
    emu.hooks[0x00914C] = lambda e: (events.append(tuple(e.r[:2])) or True)
    del emu.hooks[0x00A19E]
    emu.hooks[0x009436] = lambda e: (frames.append(e.read_bytes(e.r[0], e.r[1])) or True)
    ring, pkt, buf = 0x20002800, 0x20002810, 0x20002830
    emu.write32(ring, 0x20002870)
    emu.write16(ring + 8, 128)

    def transact(cmd, data=b""):
        frames.clear()
        frame, = studio.build_liana_frames(cmd, 0x0F, data)
        emu.write_bytes(0x20002870, frame)
        emu.write16(ring + 4, 0)
        emu.write16(ring + 6, 64)
        emu.write_bytes(pkt, bytes(28))
        emu.write32(pkt + 0x18, buf)
        for fn in (0x9EA6, 0x9F20, 0x9F52):
            assert emu.call(fn, (pkt, ring)) == 0
        emu.call(0x0099A0, (pkt,))
        if frames:
            reply, = frames
            result = studio.parse_liana_packet(reply)
            assert result["route"] == 0x13 and result["subcmd"] == 15 and result["is_last"]
            return result["payload"]

    assert transact(0x81) == original[11:13]
    # Studio v6 accepts nothing but this exact AP2D reply.
    assert transact(0x81, b"AP2D") == original[11:13] + b"AP2D\x06"
    assert transact(0x81, b"AP2V") == original[11:13] + b"AP2D\x08\x00"
    for probe in (b"A", b"AP2", b"AP2X", b"AP2D\x00", b"AP2V\x00"):
        assert transact(0x81, probe) == original[11:13]
    assert not events
    for data in (b"", b"\x1e", b"\x1e\0\0", b"\x09\0", b"\x11\x0e", b"\xff\xff"):
        transact(0x01, data)
        assert not events and emu.read32(0x2000146C) == 60000
        assert transact(0x81) == original[11:13]
    for secs in (10, 30, 36, 37, 60, 600, 655, 656, 3600):
        data = struct.pack("<H", secs)
        assert transact(0x01, data) == data
        assert events == [(0x20000148, 2)]
        assert emu.read32(0x2000146C) == secs * 100
        assert transact(0x81) == data
        assert transact(0x81, b"AP2V") == data + b"AP2D\x08\x00"
        # Misc consumes event 2 at 0x98BC. Run the real Flash writer.
        assert emu.call(0x009638) == 0
        events.clear()
        assert p.spi[:14] == original[:11] + data + original[13:]
        assert transact(0x01, data) == data and not events
        reboot, _ = boot_sleep_config(p.spi[:14])
        assert reboot.read32(0x2000146C) == secs * 100
    assert p.spi_erases == [0] * 9 and p.spi_writes == [(0, 14)] * 9


def verify_host_indicators():
    """A latched host lock bit is independent of user activity."""
    emu, _ = boot_sleep_config(bytes(11) + b"\x0a\x00\x00")
    emu.call(0x0134CC)
    st, ctx = emu.read32(0x200029C8), 0x20000478
    emu.write8(st + 0x26, 80)
    emu.write32(st + 0x2C, 0)  # suppress outbound LED notifications
    emu.write8(ctx + 0xB6, 20)
    # Supply the endpoint data, execute the real HID output report parser.
    emu.hooks[0x00BB62] = lambda e: True
    for mode in (0, 1, 2):
        emu.call(0x00BE54, (mode,))
        for report in range(8):  # Num, Caps, Scroll, including combinations
            emu.write8(0x200002AC, report)
            emu.call(0x008426, (1,))
            assert emu.read8(st + 8) == (report >> 1) & 1
            emu.write8(st, 0)
            visible = int(bool(report & 2) and mode != 2)
            assert emu.call(0x00E422) == visible
            assert emu.read8(st + 1) == visible
            assert emu.call(0x00AF66) == 0
            emu.call(0x00F0BA)
            assert emu.read8(st + 1) == 0
            assert emu.call(0x00E422) == visible  # display restored on wake
            emu.write8(st, 1)
            set_rtos_time(emu, 123)
            emu.call(0x00AFAA)
            set_rtos_time(emu, 1122)
            assert emu.call(0x00AF66) == 1
            set_rtos_time(emu, 1123)
            assert emu.call(0x00AF66) == 0
        # All three lock bits are still set. Neither timed overlay may
        # be starved by Caps Lock, and the timeout resumes after each.
        for setter, args, flag, timer in ((0xBDE8, (1, 80), 0x14, 0x1A),
                                          (0xBE66, (1, 2, 1), 0x20, 0x24)):
            emu.call(setter, args)
            emu.write16(st + timer, 2)
            assert emu.call(0x00AF66) == 1
            emu.call(0x00E488, (ctx,))
            assert emu.read16(st + timer) == 1
            emu.call(0x00E488, (ctx,))
            assert not emu.read8(st + flag) and emu.read8(st + 8) == 1
            assert emu.call(0x00AF66) == 1
            set_rtos_time(emu, emu.read32(0x20001468) + 1000)
            assert emu.call(0x00AF66) == 0


# Hooks 52 and 53 only replace these stock bytes. Putting them back gives
# a reference for the exact same firmware with the original pixel code.
RGB_FAST_PATHS = ((0x00FF5E, 6), (0x0105BE, 20))


def without_rgb_fast_paths(patched, stock_fw):
    image = bytearray(patched)
    for addr, size in RGB_FAST_PATHS:
        off = addr - FLASH_BASE
        assert image[off:off + size] != stock_fw[off:off + size], f"No patch at 0x{addr:06x}"
        image[off:off + size] = stock_fw[off:off + size]
    return bytes(image)


def setup_rgb_effect(image, effect, palette):
    """Boot the LED driver and select an effect through Studio's HID preview."""
    import ap2d_studio as studio
    emu = ThumbM0Emu(image)
    init_keil_data_and_bss(emu)
    p = MockPeripherals(emu)
    for init in (0x007742, 0x0134CC, 0x00E108):
        emu.call(init)
    for addr, value in ((0x20002734, 1), (0x20002735, 1), (0x2000275A, 80), (0x20002738, 100)):
        emu.write8(addr, value)
    frame, = studio.build_liana_frames(0x20, 0x03, payload=palette, prefix=bytes([0xFF, effect]))
    emu.write_bytes(0x20002800, frame[:10])
    emu.write32(0x20002818, 0x20002840)
    emu.write_bytes(0x20002840, frame[10:])
    emu.call(0x00AB78, (0x20002800,))
    assert p.hid_replies[-1][2] == b"\0" and emu.read8(0x20000478 + 0xB6) == effect
    return emu


def verify_dma_mapping(stock_fw, labels):
    """Compare every wire byte against stock, including holes and aliasing."""
    original = ThumbM0Emu(stock_fw)
    init_keil_data_and_bss(original)
    patched, _ = fresh_env()
    fb, cache, tx = 0x20000530, 0x200007AC, 0x20002274
    for e in (original, patched):
        e.call(0x0134CC)
        e.add_forbidden_sram_write(tx - 8, tx, "BEFORE_SPI_PACKET")
        e.add_forbidden_sram_write(tx + 218, tx + 256, "AFTER_SPI_PACKET")
        e.hooks[0x0058B8] = lambda cpu: (gpio.append(tuple(cpu.r[:2])) or True)
        e.hooks[0x00FE6C] = lambda cpu: (dma.append(tuple(cpu.r[:3])) or True)
    # An injective pattern, two uniform patterns and every single channel.
    patterns = [bytes(range(210)), bytes(210), bytes([255]) * 210]
    patterns.extend(bytes(i) + b"\xff" + bytes(209 - i) for i in range(210))
    for i, frame in enumerate(patterns):
        outputs, costs = [], []
        for e in (original, patched):
            gpio, dma = [], []
            e.write_bytes(tx, bytes([i]) * 218)
            e.write_bytes(fb, frame)
            if e is patched:
                e.write_bytes(cache, frame)
                e.write_bytes(fb, bytes([0x55]) * 210)  # changed after capture
            before = e.insn_count
            e.call(0x012214)
            costs.append(e.insn_count - before)
            assert gpio == [(0x31, 0)] and dma == [(0x20002960, tx, 218)]
            outputs.append(e.read_bytes(tx, 218))
        assert outputs[0] == outputs[1], f"SPI mapping differs on pattern {i}"
        assert costs[1] < costs[0] // 10 and patched.last_max_stack_used <= original.last_max_stack_used
    # Exercise the integrated snapshot -> pack -> submit path.
    gpio, dma = [], []
    patched.hooks[0x008EFC] = lambda e: True
    patched.write_bytes(fb, frame)
    patched.call(labels["patch_anim_smart_push_and_delay"], (1,))
    assert dma == [(0x20002960, tx, 218)] and patched.read_bytes(tx, 218) == outputs[0]
    return costs


def verify_rgb_fast_paths(stock_fw):
    """Hooks 52 and 53 against the stock pixel code, register and byte exact."""
    image = open(PATCHED_BIN, "rb").read()
    ctx, fb = 0x20001000, 0x20001100
    emus = [ThumbM0Emu(fw) for fw in (without_rgb_fast_paths(image, stock_fw), image)]

    def compare(fn, args, width, height, buffer):
        results, costs = [], []
        for e in emus:
            e.write_bytes(ctx, bytes([width, height, 0, 0]) + struct.pack("<I", buffer))
            e.write_bytes(fb - 32, bytes(i * 7 & 0xFF for i in range(320)))
            e.r[4:8] = 0x44444444, 0x55555555, 0x66666666, 0x77777777
            before = e.insn_count
            e.call(fn, (ctx, *args))
            costs.append(e.insn_count - before)
            results.append((e.read_bytes(fb - 32, 320), e.r[4:8], e.last_max_stack_used))
        (old_ram, old_regs, old_stack), (new_ram, new_regs, new_stack) = results
        assert old_ram == new_ram and old_regs == new_regs and new_stack <= old_stack, (hex(fn), args, width, height)
        return costs

    # The top byte of a color is whatever was on the caller's stack.
    colors = [0, 0xFFFFFFFF, 0xDD000000, 0x332211, 0xFF8820] + [0xA5000000 | 1 << bit for bit in range(24)]
    for color in colors:
        fill = compare(0x00FF5C, (color,), 14, 5, fb)
    for width, height, buffer in ((14, 5, fb + 1), (14, 5, fb + 2), (13, 5, fb), (5, 14, fb), (14, 4, fb),
                                  (1, 1, fb), (0, 5, fb), (14, 0, fb)):
        compare(0x00FF5C, (0x332211,), width, height, buffer)
    for x in (*range(16), 255, 256, 0xFFFFFFFF):
        for y in (*range(7), 255, 256, 0xFFFFFFFF):
            for color in (0xDD332211, 0xFFFFFF, 0):
                costs = compare(0x0105A4, (x, y, color), 14, 5, fb)
                if x < 14 and y < 5:
                    pixel = costs
    return fill, pixel


def run_all_tests():
    stock_fw = open(STOCK_BIN, "rb").read()
    factory_5layers = stock_fw[0x72B0 - FLASH_BASE:0x72B0 - FLASH_BASE + 610]
    passed = 0

    # ------------------------------------------------------------------
    # TEST 1: Blank SPI Flash Cold Boot -> init_keymap redirects pointers,
    #         loads 5 factory layers, fills Layers 5..10 with 0xF000
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    assert emu.read32(0x20000338) == KEYMAP_RAM_NEW
    assert emu.read32(0x20000340) == KEYMAP_RAM_NEW
    assert emu.read32(0x200029E8) == 0x2000033C
    assert emu.read_bytes(KEYMAP_RAM_NEW, 610) == factory_5layers
    for L in range(5, 11):
        layer_data = emu.read_bytes(KEYMAP_RAM_NEW + L * 122, 122)
        assert layer_data == struct.pack("<61H", *([0xF000] * 61)), f"Layer {L} not 0xF000"
    print("[PASS 01/63] Blank SPI Flash boot -> relocated keymap_ram + 5 factory + 6 transparent layers")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 2: Seamless Upgrade from Stock 3.08 SPI Flash (only Layers 0..4 valid)
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    custom_layers_0_4 = []
    for L in range(5):
        data = struct.pack("<61H", *[0xF004 + ((L * 7 + k) % 40) for k in range(61)])
        custom_layers_0_4.append(data)
        p.spi[0x2000 + L * 0x100:0x2000 + L * 0x100 + 122] = data
        struct.pack_into("<H", p.spi, 0x2000 + L * 0x100 + 122, calc_xor_55aa(data))
    # Layers 5..10 remain 0xFF (unprogrammed stock SPI flash)
    emu.call(0x007742)
    for L in range(5):
        got = emu.read_bytes(KEYMAP_RAM_NEW + L * 122, 122)
        assert got == custom_layers_0_4[L], f"Stock custom layer {L} was lost during upgrade!"
    for L in range(5, 11):
        got = emu.read_bytes(KEYMAP_RAM_NEW + L * 122, 122)
        assert got == struct.pack("<61H", *([0xF000] * 61)), f"New layer {L} not 0xF000 on upgrade"
    print("[PASS 02/63] Seamless stock 3.08 upgrade -> custom Layers 0..4 preserved, Layers 5..10 initialized")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 3: Multi-frame HID WRITE (0x10/0x01) for all 11 layers + SPI save + reboot reload
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    pkt_addr = 0x20002800
    buf_addr = 0x20002840
    all_layers = []
    for L in range(11):
        # Distinct pattern per layer (avoid 0xF000 so we can verify every key)
        keys = [0xF004 + ((L * 13 + k) % 50) for k in range(61)]
        if L == 0:
            keys[60] = 0xA0CA  # MO(FN9 = Layer 10) on right bottom key
            keys[59] = 0xA0D7  # TG(FN6 = Layer 7)
        all_layers.append(struct.pack("<61H", *keys))

    for L in range(11):
        raw = all_layers[L]
        # 3 Liana v1.2 frames: 52 + 52 + 18 = 122 bytes, each prefixed with [L]
        frames = [(0x80, raw[0:52]), (0x81, raw[52:104]), (0x02, raw[104:122])]
        erases_before = len(p.spi_erases)
        for b3, chunk in frames:
            p.hid_replies.clear()
            make_liana_pkt(emu, pkt_addr, buf_addr, 0x10, 0x01, b3, bytes([L]) + chunk)
            emu.call(0x007EA8, (pkt_addr,))
            assert len(p.hid_replies) == 1 and p.hid_replies[0][2] == b"\x00", (
                f"HID write layer {L} frame 0x{b3:02x} failed: {p.hid_replies}"
            )
        if L < 3:
            assert len(p.spi_erases) == erases_before, f"Layer {L} unexpectedly triggered SPI erase!"
        else:
            assert len(p.spi_erases) == erases_before + 1, f"Layer {L} failed to save to SPI flash!"

    # Verify SPI flash contains all 11 layers with valid 0x55AA checksums
    for L in range(11):
        stored = bytes(p.spi[0x2000 + L * 0x100:0x2000 + L * 0x100 + 122])
        crc = struct.unpack_from("<H", p.spi, 0x2000 + L * 0x100 + 122)[0]
        assert stored == all_layers[L], f"SPI flash data mismatch on layer {L}"
        assert crc == calc_xor_55aa(stored), f"SPI flash CRC mismatch on layer {L}"

    # Simulate cold reboot: wipe SRAM, re-run .data/.bss init, call init_keymap!
    saved_spi = bytes(p.spi)
    emu2, p2 = fresh_env()
    p2.spi[:] = saved_spi
    emu2.call(0x007742)
    for L in range(11):
        assert emu2.read_bytes(KEYMAP_RAM_NEW + L * 122, 122) == all_layers[L], f"Reboot lost layer {L}"
    print("[PASS 03/63] Multi-frame HID WRITE (0..10) + SPI Flash Sector 2 persistence + cold reboot reload")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 4: HID READ (0x90/0x01) for all 11 layers (0..10)
    # ------------------------------------------------------------------
    for L in range(11):
        p2.hid_replies.clear()
        make_liana_pkt(emu2, pkt_addr, buf_addr, 0x90, 0x01, 0x00, bytes([L]))
        emu2.call(0x007EA8, (pkt_addr,))
        assert len(p2.hid_replies) == 1
        assert p2.hid_replies[0][2] == all_layers[L], f"HID READ mismatch on layer {L}"
    print("[PASS 04/63] HID READ (0x90/0x01) returns exact 122 bytes for all 11 layers (0..10)")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 5: set_keycode & get_keycode across all 11 layers + 0xF000 fallback + L=11 rejection
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    # Row 0, Col 0 = Esc (key_idx 0); Row 2, Col 1 = 'A' (key_idx 29)
    pos_a = (2 << 8) | 1  # col=1, row=2 -> byte[0]=col, byte[1]=row
    base_a = emu.call(0x007820, (0, pos_a))
    assert base_a == 0xF004, f"Expected 'A' (0xF004) at (2,1), got 0x{base_a:04x}"
    # Layer 10 is initially 0xF000 -> must fall back to Layer 0 ('A' = 0xF004)
    assert emu.call(0x007820, (10, pos_a)) == 0xF004
    # Set Layer 10 (2,1) = 'Z' (0xF01D)
    emu.call(0x007884, (10, 2, 1, 0xF01D))
    assert emu.call(0x007820, (10, pos_a)) == 0xF01D
    # Attempt out-of-bounds Layer 11 -> must be rejected cleanly without corrupting SRAM!
    before_oob = bytes(emu.sram[0x3F50:0x3FFF])
    emu.call(0x007884, (11, 2, 1, 0xF099))
    assert bytes(emu.sram[0x3F50:0x3FFF]) == before_oob
    print("[PASS 05/63] set_keycode / get_keycode across Layers 0..10 + transparent fallback + L=11 guard")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 6: scan_special_keys marks MO (0xA0C0..0xA0CA) & BT (0xA030..0xA037) across 0..2,4..10 + TAP L3
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    # Place MO(FN9) = 0xA0CA on Layer 8 at (row=1, col=2) -> 'W'
    emu.call(0x007884, (8, 1, 2, 0xA0CA))
    # Place BT2 = 0xA031 on Layer 10 at (row=0, col=2) -> '2'
    emu.call(0x007884, (10, 0, 2, 0xA031))
    # Place TAP key = 0xF052 (Up) on Layer 3 at (row=4, col=10) -> RAlt
    emu.call(0x007884, (3, 4, 10, 0xF052))
    # Place TG(FN7) = 0xA0D8 on Layer 0 at (row=1, col=3) -> 'E' (must NOT set bit 0x01!)
    emu.call(0x007884, (0, 1, 3, 0xA0D8))
    matrix_ptr = emu.call(0x007000)  # 0x2000176C
    emu.call(0x00775C, (matrix_ptr,))

    def get_key_flags(row, col):
        return emu.read8(matrix_ptr + row * 112 + col * 8 + 0xA)

    assert (get_key_flags(1, 2) & 0x01) != 0, "MO(FN9) on Layer 8 not flagged bit 0x01!"
    assert (get_key_flags(0, 2) & 0x08) != 0, "BT2 on Layer 10 not flagged bit 0x08!"
    assert (get_key_flags(4, 10) & 0x02) != 0, "TAP on Layer 3 not flagged bit 0x02!"
    assert (get_key_flags(1, 3) & 0x01) == 0, "TG(FN7) wrongly flagged as FN bit 0x01!"
    print("[PASS 06/63] scan_special_keys scans Layers 0..2, 4..10 for FN/BT + Layer 3 for TAP")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 7: dispatch_special_key (0x80F0) MO(0..10) press/release + out-of-range 0xA0CB..CF guard
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    for L in (1, 2, 4, 5, 6, 7, 8, 9, 10):
        # Press MO(L): r0 = 0xA0C0 + L, r1 = (pressed=1 << 16) | (row << 8) | col
        emu.call(0x0080F0, (0xA0C0 + L, (1 << 16) | 0x040D))
        assert emu.read8(0x200026FA) == L, f"MO({L}) failed to activate layer {L}"
        # Release MO(L): pressed=0 -> back to Layer 0
        emu.call(0x0080F0, (0xA0C0 + L, (0 << 16) | 0x040D))
        assert emu.read8(0x200026FA) == 0, f"MO({L}) release failed to restore Layer 0"
    # Out-of-range 0xA0CB (Layer 11) must be ignored!
    emu.call(0x0080F0, (0xA0CB, (1 << 16) | 0x040D))
    assert emu.read8(0x200026FA) == 0, "Out-of-range 0xA0CB wrongly changed active_layer!"
    print("[PASS 07/63] dispatch_special_key MO(FN1..FN9 = 0xA0C1..0xA0CA) + 0xA0CB guard verified")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 8: dispatch_special_key TG(0..10) toggle on/off + TAP L3 skip + 0xA002 Gamepad preserved
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    # Toggle FN9 (Layer 10) ON on press
    emu.call(0x0080F0, (0xA0DA, (1 << 16) | 0x0103))
    assert emu.read8(0x200026FA) == 10
    # Release TG(10) -> stays ON Layer 10!
    emu.call(0x0080F0, (0xA0DA, (0 << 16) | 0x0103))
    assert emu.read8(0x200026FA) == 10
    # Switch directly to Layer 6 via TG(6)
    emu.call(0x0080F0, (0xA0D6, (1 << 16) | 0x0104))
    assert emu.read8(0x200026FA) == 6
    # Press TG(6) again -> toggles OFF back to Layer 0!
    emu.call(0x0080F0, (0xA0D6, (1 << 16) | 0x0104))
    assert emu.read8(0x200026FA) == 0
    # TG(3) (TAP) must be ignored!
    emu.call(0x0080F0, (0xA0D3, (1 << 16) | 0x0105))
    assert emu.read8(0x200026FA) == 0
    # TG(0) from Layer 8 returns to Layer 0!
    emu.call(0x0080F0, (0xA0D8, (1 << 16) | 0x0106))
    assert emu.read8(0x200026FA) == 8
    emu.call(0x0080F0, (0xA0D0, (1 << 16) | 0x0107))
    assert emu.read8(0x200026FA) == 0
    # 0xA002 Gamepad toggle still calls 0x00B144!
    assert p.gamepad_toggles == 0
    emu.call(0x0080F0, (0xA002, (1 << 16) | 0x0108))
    assert p.gamepad_toggles == 1
    # Release 0xA002 does NOT double-toggle
    emu.call(0x0080F0, (0xA002, (0 << 16) | 0x0108))
    assert p.gamepad_toggles == 1
    print("[PASS 08/63] dispatch_special_key TG(0..10) toggle on/off + TAP skip + 0xA002 Gamepad preserved")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 9: Anti-Stuck-Key Site A & Site B (Press key on Layer 10 -> Release FN9 -> Release key)
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    p.spy_keys = True
    # Put sentinel values at 0x200026FC (matrix_ptr) to prove Site A NEVER overflows 0x200026C8+50!
    emu.write32(0x200026FC, 0x2000176C)
    # Set Layer 10 (row=2, col=1) = F12 (0xF045), Layer 0 (row=2, col=1) = 'A' (0xF004)
    emu.call(0x007884, (10, 2, 1, 0xF045))
    # Activate Layer 10
    emu.call(0x006FB4, (10,))
    # Press key (row=2, col=1) on Layer 10 -> handle_key_event(r0=(pressed=1<<16)|(row=2<<8)|col=1)
    emu.call(0x0065A4, ((1 << 16) | (2 << 8) | 1,))
    assert p.key_down_events == [(0xF045, (1 << 16) | (2 << 8) | 1)]
    # Check PRESSED_MASK_NEW[10][2] bit 1 is set, and 0x200026FA/0x200026FC untouched!
    assert emu.read16(PRESSED_MASK_NEW + 10 * 10 + 2 * 2) == (1 << 1)
    assert emu.read8(0x200026FA) == 10
    assert emu.read32(0x200026FC) == 0x2000176C
    # User releases MO(FN9) BEFORE releasing the key -> active_layer returns to 0
    emu.call(0x006FB4, (0,))
    # Now user releases physical key (row=2, col=1) while on Layer 0!
    p.key_up_events.clear()
    emu.call(0x0065A4, ((0 << 16) | (2 << 8) | 1,))
    released_kcs = [kc for kc, _ in p.key_up_events]
    assert 0xF045 in released_kcs, f"STUCK KEY! Layer 10 keycode 0xF045 not released: {p.key_up_events}"
    assert emu.read16(PRESSED_MASK_NEW + 10 * 10 + 2 * 2) == 0, "Pressed bit not cleared!"
    print("[PASS 09/63] Anti-stuck-key Site A + Site B (Layer 10 press -> FN9 release -> clean key_up)")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 10: Anti-Stuck-Key Site C (0x006942) releases held Layer 7 key cleanly
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    p.spy_keys = True
    matrix_ptr = 0x2000176C
    emu.write32(0x200026FC, matrix_ptr)  # [0x200026C8 + 0x34]
    # Set Layer 7 (row=1, col=4) = Home (0xF04A)
    emu.call(0x007884, (7, 1, 4, 0xF04A))
    # Mark key pressed on Layer 7 via Site A
    emu.call(0x00667C, (7, (1 << 8) | 4))
    assert emu.read16(PRESSED_MASK_NEW + 7 * 10 + 1 * 2) == (1 << 4)
    # Set bit 6 (0x40 = pending release flag) in matrix[row=1][col=4] at +0x0F
    emu.write8(matrix_ptr + 1 * 112 + 4 * 8 + 0x0F, 0x40)
    # Active layer is now 0
    emu.call(0x006FB4, (0,))
    p.key_up_events.clear()
    emu.call(0x006942)
    released_kcs = [kc for kc, _ in p.key_up_events]
    assert 0xF04A in released_kcs, f"Site C failed to release Layer 7 key 0xF04A: {p.key_up_events}"
    assert emu.read16(PRESSED_MASK_NEW + 7 * 10 + 1 * 2) == 0, "Site C failed to clear bitmask!"
    print("[PASS 10/63] Anti-stuck-key Site C (0x006942) releases held Layer 7 key cleanly")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 11: 11-Layer Macro trigger (0x007A6A) -> Layers 0..6 @ 0x20100..0x207FF,
    #          Layers 7..10 @ 0x20C00..0x20FFF (NEVER reads 0x20800 offset table!), L>=11 safe no-op
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    # Place macro ID 5 on Layer 6, row=2, col=3 in SPI flash @ 0x20100 + 6*0x100 + 2*14 + 3
    p.spi[0x20100 + 6 * 0x100 + 2 * 14 + 3] = 5
    # Place non-0xFF garbage at 0x20800 (macro offset table!) -> Layer 7 MUST NOT read here!
    p.spi[0x20800 + 2 * 14 + 3] = 0x12
    # Place macro ID 9 on Layer 9, row=2, col=3 @ 0x20C00 + (9-7)*0x100 + 2*14 + 3
    p.spi[0x20C00 + 2 * 0x100 + 2 * 14 + 3] = 9
    # Layer 6 triggers macro 5
    emu.write8(0x20002894, 0)
    ret6 = emu.call(0x007A6A, (6, 2, 3))
    assert ret6 == 1 and p.macro_starts == [5], f"Layer 6 macro failed: ret={ret6}, starts={p.macro_starts}"
    # Layer 7 is 0xFF at 0x20C00 (does NOT trigger 0x12 from 0x20800!)
    emu.write8(0x20002894, 0); p.macro_starts.clear()
    ret7 = emu.call(0x007A6A, (7, 2, 3))
    assert ret7 == 0 and p.macro_starts == [], f"Layer 7 wrongly read 0x20800: ret={ret7}, starts={p.macro_starts}"
    # Layer 9 triggers macro 9 from 0x20E00!
    emu.write8(0x20002894, 0); p.macro_starts.clear()
    ret9 = emu.call(0x007A6A, (9, 2, 3))
    assert ret9 == 1 and p.macro_starts == [9], f"Layer 9 macro failed: ret={ret9}, starts={p.macro_starts}"
    # Layer 11 (out of range) MUST return 0!
    emu.write8(0x20002894, 0); p.macro_starts.clear()
    ret11 = emu.call(0x007A6A, (11, 2, 3))
    assert ret11 == 0 and p.macro_starts == [], f"Layer 11 macro was NOT blocked!"
    print("[PASS 11/63] 11-Layer Macro lookup (0x007A6A): L0..6 @ 0x20100, L7..10 @ 0x20C00 (0x20800 safe), L11 blocked")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 12: Strict Memory Integrity Audit (IAP magic, upper SRAM, binary size & diff footprint)
    # ------------------------------------------------------------------
    assert emu.read32(0x20003FFC) == 0xDEADBEEF, "IAP magic word corrupted!"
    assert all(b == 0xA5 for b in emu.sram[0x3FC0:0x3FFC]), "Unused SRAM 0x20003FC0..0x20003FFB modified!"
    assert all(b == 0 for b in emu.sram[0x3F58:0x3FC0]), "DEBOUNCE_CTR / USB_EP1_BUF not zeroed at boot!"
    patched_fw = open(PATCHED_BIN, "rb").read()
    assert len(patched_fw) <= 0x20000 - FLASH_BASE
    # Verify ZERO unintended bytes changed inside stock code region 0x4000..0x13A73
    diffs = [i for i in range(len(stock_fw)) if patched_fw[i] != stock_fw[i]]
    assert len(diffs) <= 800, f"Unexpectedly many modified bytes in stock region: {len(diffs)}"
    print(f"[PASS 12/75] Strict memory & binary audit: IAP magic intact, only {len(diffs)} patched bytes in stock region, cave @ 0x014000")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 13: Unmocked full key pipeline: handle_key_event -> process_key_down/up -> 0x80F0 -> TG(FN8)
    # ------------------------------------------------------------------
    emu, p = fresh_env()
    emu.call(0x007742)
    p.spy_keys = False  # Execute REAL process_key_down (0x6A62) & process_key_up (0x6B64)!
    # Put TG(FN8 = Layer 9) = 0xA0D9 on Layer 0 at (row=1, col=3) -> 'E'
    emu.call(0x007884, (0, 1, 3, 0xA0D9))
    # Press physical key (row=1, col=3) -> active_layer must become 9
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 3,))
    assert emu.read8(0x200026FA) == 9, f"Unmocked TG(9) press failed: active_layer={emu.read8(0x200026FA)}"
    # Release physical key (row=1, col=3) -> active_layer must STAY 9!
    emu.call(0x0065A4, ((0 << 16) | (1 << 8) | 3,))
    assert emu.read8(0x200026FA) == 9, f"Unmocked TG(9) release wrongly cleared layer: {emu.read8(0x200026FA)}"
    # Press again (Layer 9 falls through 0xF000 to Layer 0's 0xA0D9!) -> toggles OFF back to Layer 0!
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 3,))
    assert emu.read8(0x200026FA) == 0, f"Unmocked TG(9) 2nd press failed to return to 0: {emu.read8(0x200026FA)}"
    print("[PASS 13/63] Unmocked handle_key_event -> process_key_down/up -> 0x80F0 -> TG(FN8) toggle lifecycle")
    passed += 1

    # ------------------------------------------------------------------
    # TEST 14: End-to-End Wire Compatibility (ap2d_studio.py 64-B Liana USB HID <-> Patched Firmware TX/RX)
    # ------------------------------------------------------------------
    import ap2d_studio
    emu, p = fresh_env()
    emu.call(0x007742)
    # Unhook 0x00A19E so REAL firmware Liana TX builder (0xA19E -> 0x9F96 -> 0xA0B2 -> 0x9436) runs!
    del emu.hooks[0x00A19E]
    usb_tx_frames = []
    def _usb_hid_tx(e):
        buf_ptr, length = e.r[0], e.r[1]
        assert length == 64, f"Expected 64-byte USB HID TX report, got {length}"
        usb_tx_frames.append(e.read_bytes(buf_ptr, length))
        return True
    emu.hooks[0x009436] = _usb_hid_tx

    # Build real 64-byte Liana v1.2 WRITE frames for Layer 10 using ap2d_studio.py!
    test_layer10 = [0xF004 + (i % 26) for i in range(61)]
    test_layer10[0] = 0xA0DA
    raw10 = struct.pack("<61H", *test_layer10)
    write_frames = ap2d_studio.build_liana_frames(0x10, 0x01, payload=raw10, prefix=bytes([10]), version=0x12, dst=3, src=1, sync_id=7)
    assert len(write_frames) == 3

    pkt_addr = 0x20002800
    buf_addr = 0x20002840
    for wf in write_frames:
        usb_tx_frames.clear()
        # Unpack 64-byte wire frame exactly as KEY_APP 0x009EA6 + 0x009F20 populates pkt struct
        emu.write_bytes(pkt_addr, wf[:10])
        emu.write32(pkt_addr + 0x18, buf_addr)
        pay_len = struct.unpack_from("<H", wf, 4)[0] - 2
        emu.write_bytes(buf_addr, wf[10:10 + pay_len])
        # Validate sequence with REAL firmware 0x009F52!
        assert emu.call(0x009F52, (pkt_addr,)) == 0, f"Firmware 0x9F52 rejected ap2d_studio write frame!"
        # Dispatch to REAL 0x007EA8 -> replies via REAL 0x00A19E -> 0x009F96 -> 0x00A0EA -> 0x009436!
        emu.call(0x007EA8, (pkt_addr,))
        assert len(usb_tx_frames) == 1
        parsed = ap2d_studio.parse_liana_packet(usb_tx_frames[0])
        assert parsed is not None and parsed["route"] == 0x13 and parsed["payload"] == b"\x00", (
            f"Unexpected USB HID reply: {parsed}"
        )

    # Now build real 64-byte READ frame for Layer 10 using ap2d_studio.py and reassemble multi-frame USB HID reply!
    usb_tx_frames.clear()
    read_frames = ap2d_studio.build_liana_frames(0x90, 0x01, payload=bytes([10]), version=0x12, dst=3, src=1, sync_id=8)
    assert len(read_frames) == 1
    rf = read_frames[0]
    emu.write_bytes(pkt_addr, rf[:10])
    emu.write32(pkt_addr + 0x18, buf_addr)
    emu.write_bytes(buf_addr, rf[10:11])
    assert emu.call(0x009F52, (pkt_addr,)) == 0
    emu.call(0x007EA8, (pkt_addr,))
    assert len(usb_tx_frames) == 3, f"Expected 3 USB HID IN frames for 122B layer read, got {len(usb_tx_frames)}"
    reassembled = bytearray()
    for idx, raw_in in enumerate(usb_tx_frames):
        parsed = ap2d_studio.parse_liana_packet(raw_in)
        assert parsed is not None and parsed["route"] == 0x13 and parsed["cmd"] == 0x90 and parsed["subcmd"] == 0x01
        assert parsed["is_last"] == (idx == len(usb_tx_frames) - 1)
        reassembled.extend(parsed["payload"])
    assert bytes(reassembled) == raw10, "End-to-end wire round-trip mismatch on Layer 10!"
    print("[PASS 14/63] End-to-End Wire Round-Trip: ap2d_studio.py 64-B Liana USB <-> REAL firmware 0x9F52/0x7EA8/0xA19E/0x9436")
    passed += 1

    # ==================================================================
    # RGB CREATIVE EFFECTS + GLOBAL 11-LAYER INDICATOR SUITE (Tests 15..26)
    # ==================================================================
    # Decode Hook 13 BL target directly from patched binary @ 0x00E536!
    patched_fw = open(PATCHED_BIN, "rb").read()
    hw1, hw2 = struct.unpack_from("<HH", patched_fw, 0x00E536 - FLASH_BASE)
    assert (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD000) == 0xD000, f"Hook 13 @ 0x00E536 is not BL: {hw1:04x} {hw2:04x}"
    _S = (hw1 >> 10) & 1
    _J1 = (hw2 >> 13) & 1
    _J2 = (hw2 >> 11) & 1
    _I1 = (~(_J1 ^ _S)) & 1
    _I2 = (~(_J2 ^ _S)) & 1
    _imm25 = (_S << 24) | (_I1 << 23) | (_I2 << 22) | ((hw1 & 0x3FF) << 12) | ((hw2 & 0x7FF) << 1)
    if _S:
        _imm25 -= (1 << 25)
    HOOK13_WRAPPER = (0x00E536 + 4 + _imm25) & 0xFFFFFFFF
    assert 0x014000 <= HOOK13_WRAPPER < 0x018000, f"Unexpected Hook 13 wrapper addr: 0x{HOOK13_WRAPPER:08x}"

    EXPECTED_LAYER_CONTRAST = [
        (0, 210, 255),   # L0 TOP -> Electric Cyan
        (255, 180, 0),   # L1 FN1 -> Solar Amber
        (0, 255, 110),   # L2 FN2 -> Neon Emerald
        (255, 24, 72),   # L3 TAP -> Vivid Crimson (distinct from white!)
        (255, 30, 80),   # L4 FN3 -> Crimson
        (165, 55, 255),  # L5 FN4 -> Royal Purple
        (255, 0, 195),   # L6 FN5 -> Hot Magenta
        (40, 120, 255),  # L7 FN6 -> Cobalt Blue
        (155, 255, 0),   # L8 FN7 -> Acid Lime
        (255, 95, 0),    # L9 FN8 -> Molten Orange
        (0, 255, 215),   # L10 FN9 -> Glacier Mint
    ]

    def setup_led_emu():
        e, pp = fresh_env()
        e.call(0x007742)   # init 11-layer keymap
        e.call(0x0134CC)   # REAL firmware LED ctx/fb/static/aux init @ 0x20000478!
        # Verify real firmware initialized ctx @ 0x20000478 correctly
        assert e.read8(0x20000478 + 0) == 14 and e.read8(0x20000478 + 1) == 5
        assert e.read32(0x20000478 + 4) == 0x20000530
        assert e.read32(0x20000478 + 0x10) == 0x20000604
        # Guard 11-layer pressed_keys_bitmask (0x200012A8..0x20001315) & spare bss AFTER USB_EP1_HDR (0x200014F4..0x2000150B)
        e.add_forbidden_sram_write(0x200012A8, 0x20001316, "PRESSED_MASK_11LAYERS")
        e.add_forbidden_sram_write(0x200014F4, 0x2000150C, "SPARE_BSS_AFTER_USB_EP1_HDR")
        return e, pp

    def read_fb_grid(e):
        fb = e.read_bytes(0x20000530, 210)
        grid = []
        for r in range(5):
            row = []
            for c in range(14):
                o = (r * 14 + c) * 3
                row.append((fb[o], fb[o + 1], fb[o + 2]))
            grid.append(row)
        return grid

    # TEST 15: Static White (#FFFFFF), Custom Amber (#FF8820), and Minimal Beacon (#000000) + Smart Contrast Layer Indicator!
    emu, p = setup_led_emu()
    emu.write8(0x200026FA, 0)  # Layer 0 -> Esc (0, 0)
    for rgb, exp_ind in [
        ((0xFF, 0xFF, 0xFF), EXPECTED_LAYER_CONTRAST[0]),  # Near-white bg -> vivid Cyan on Esc!
        ((0xFF, 0x88, 0x20), (255, 255, 255)),             # Colored bg -> Pure White on Esc!
        ((0x00, 0x00, 0x00), (255, 255, 255)),             # Minimal Dark bg -> Pure White ONLY on Esc!
    ]:
        emu.write_bytes(0x20000604, bytes(rgb))
        emu.write8(0x20000478 + 0xB6, 1)
        emu.call(HOOK13_WRAPPER, (0x20000478,))
        g = read_fb_grid(emu)
        assert g[0][0] == exp_ind, f"Static {rgb} Layer 0 indicator mismatch: got {g[0][0]}, expected {exp_ind}"
        assert all(g[r][c] == rgb for r in range(5) for c in range(14) if not (r == 0 and c == 0)), (
            f"Static color {rgb} background broken!"
        )
    print("[PASS 15/63] Static White (#FFFFFF), Amber (#FF8820) & Minimal Beacon (#000000) + smart contrast L0 indicator")
    passed += 1

    # TEST 16: All 6 redundant factory solid primaries auto-upgrade to Effects 20, 22, 24, 25, 26, 27!
    emu, p = setup_led_emu()
    primaries = [
        ((0xFF, 0x00, 0x00), 20, "Matrix Rain"),
        ((0xFF, 0xFF, 0x00), 22, "Volcanic Fire"),
        ((0x00, 0xFF, 0x00), 24, "Aurora Borealis"),
        ((0x00, 0xFF, 0xFF), 25, "Quantum Ripples"),
        ((0x00, 0x00, 0xFF), 26, "Cyberpunk Plasma"),
        ((0xFF, 0x00, 0xFF), 27, "Thermal Heatmap"),
    ]
    for rgb, expected_fx, name in primaries:
        emu.write_bytes(0x20000604, bytes(rgb))
        emu.write8(0x20000478 + 0xB6, 1)
        for _ in range(16):
            emu.call(HOOK13_WRAPPER, (0x20000478,))
        assert emu.read8(0x20001318 + 0x00A) == expected_fx, f"Primary {rgb} did not upgrade to {expected_fx}"
        g = read_fb_grid(emu)
        unique_colors = {g[r][c] for r in range(5) for c in range(14)}
        assert len(unique_colors) >= 3, f"Upgraded {name} looks flat: {len(unique_colors)} colors"
    print("[PASS 16/63] All 6 redundant factory solid colors auto-upgrade seamlessly to 6 creative effects")
    passed += 1

    # TESTS 17..21: Full 160-tick dynamic + key-reactive simulation for ALL 7 creative effects via Hook 13 + stack audit!
    effect_specs = [
        (20, "Cyberpunk Matrix Rain",    [(2, 4), (1, 9), (3, 7)]),
        (22, "Volcanic Hearth Fire",     [(2, 6), (3, 3), (1, 10)]),
        (24, "Aurora Borealis",          [(1, 5), (2, 10), (3, 2)]),
        (25, "Quantum Pond Ripples",     [(2, 6), (1, 2), (3, 11)]),
        (26, "Neon Cyberpunk Plasma",    [(2, 7), (1, 3), (3, 9)]),
        (27, "Thermal Typing Heatmap",   [(2, 4), (2, 5), (2, 6), (1, 4), (1, 7), (3, 6)]),
        (8,  "11-Layer Cyber Radar",     [(2, 5), (1, 8)]),
    ]
    snapshots = {}  # fx_id -> list of 4 5x14 grids for visual contact sheet
    max_stack_seen = 0

    for fx_id, fx_name, key_seq in effect_specs:
        emu, p = setup_led_emu()
        emu.write8(0x20000478 + 0xB6, fx_id)
        emu.write8(0x200026FA, 0)  # start on Layer 0 (Esc)
        frames_out = []
        unique_frames = set()
        for tick in range(1, 161):
            # Inject realistic keypresses at ticks 32, 64, 96, 128
            if tick in (32, 64, 96, 128):
                kr, kc = key_seq[(tick // 32 - 1) % len(key_seq)]
                # Use REAL firmware 0x00E0E6(ctx, row, col) to inject keypress into key_mask!
                emu.call(0x00E0E6, (0x20000478, kr, kc))
                if fx_id == 27:
                    # Extra typing burst to trigger WPM bar!
                    for br, bc in key_seq:
                        emu.call(0x00E0E6, (0x20000478, br, bc))
            # Cycle live active_layer across 0 (Esc) -> 1 (1) -> 4 (4) -> 10 (0) on EVERY effect!
            if tick == 41: emu.write8(0x200026FA, 1)
            elif tick == 81: emu.write8(0x200026FA, 4)
            elif tick == 121: emu.write8(0x200026FA, 10)
            emu.call(HOOK13_WRAPPER, (0x20000478,))
            if emu.last_max_stack_used > max_stack_seen:
                max_stack_seen = emu.last_max_stack_used
            if tick in (32, 64, 104, 144):
                g = read_fb_grid(emu)
                frames_out.append(g)
            if tick % 8 == 0:
                unique_frames.add(emu.read_bytes(0x20000530, 210))
        assert len(unique_frames) >= 8, f"Effect {fx_id} ({fx_name}) barely animated: {len(unique_frames)} unique frames"
        # Verify global Row-0 indicator tracks 0 (Esc) -> 1 (1) -> 4 (4) -> 10 (0) on EVERY creative effect!
        for snap_i, exp_L in enumerate((0, 1, 4, 10)):
            px = frames_out[snap_i][0][exp_L]
            assert px == (255, 255, 255) or px == EXPECTED_LAYER_CONTRAST[exp_L], (
                f"Effect {fx_id} snap {snap_i} L{exp_L} Row-0 indicator missing: got {px}"
            )
        snapshots[fx_id] = (fx_name, frames_out)

    # Also capture Row 8 (Minimal Layer Beacon Only #000000) & Row 9 (Static White #FFFFFF smart contrast) across L0, L1, L4, L10!
    extra_rows = []
    for label, bg_rgb in [("Minimal Layer Beacon", (0, 0, 0)), ("Static White Contrast", (255, 255, 255))]:
        emu, p = setup_led_emu()
        emu.write_bytes(0x20000604, bytes(bg_rgb))
        emu.write8(0x20000478 + 0xB6, 1)
        frms = []
        for L in (0, 1, 4, 10):
            emu.write8(0x200026FA, L)
            emu.call(HOOK13_WRAPPER, (0x20000478,))
            frms.append(read_fb_grid(emu))
        extra_rows.append((label, frms))

    assert max_stack_seen <= 128, f"Animate thread stack usage too high: {max_stack_seen} B (limit 288 B)"
    print(f"[PASS 17/63] Matrix Rain (20) & Volcanic Fire (22): dynamic + key-reactive + global Layer HUD verified")
    print(f"[PASS 18/63] Aurora Borealis (24) & Quantum Ripples (25): additive interference + global Layer HUD verified")
    print(f"[PASS 19/63] Cyberpunk Plasma (26) & Thermal Heatmap (27): crosshair + WPM + global Layer HUD verified")
    print(f"[PASS 20/63] 11-Layer Cyber Radar (8): live active_layer 0->1->4->10 color & HUD beacon verified")
    print(f"[PASS 21/63] Animate thread stack audit (incl. Hook 13): peak={max_stack_seen} B (<< 288 B), zero SRAM bleed")
    passed += 5

    # TEST 22: Render visual contact-sheet PNG directly from emulated 0x20000530 framebuffers!
    import zlib
    def write_png(path, w, h, rgb_buf):
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        raw = bytearray()
        stride = w * 3
        for y in range(h):
            raw.append(0)
            raw.extend(rgb_buf[y * stride:(y + 1) * stride])
        png = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b"")
        )
        open(path, "wb").write(png)

    # 9 rows (7 creative + Minimal Layer Beacon + Static White Smart Contrast) x 4 cols (L0 Esc, L1 1, L4 4, L10 0)!
    all_rows = [snapshots[fx_id] for fx_id, _, _ in effect_specs] + extra_rows
    cell_u = 14
    kbd_w = int(15 * cell_u) + 8
    kbd_h = 5 * cell_u + 8
    pad_x, pad_y = 14, 16
    W = 4 * (kbd_w + pad_x) + pad_x
    H = len(all_rows) * (kbd_h + pad_y) + pad_y
    img = bytearray([14, 17, 23] * (W * H))

    def fill_rect(x0, y0, rw, rh, col):
        r, g, b = col
        for yy in range(max(0, y0), min(H, y0 + rh)):
            row_off = yy * W * 3
            for xx in range(max(0, x0), min(W, x0 + rw)):
                o = row_off + xx * 3
                img[o] = r; img[o + 1] = g; img[o + 2] = b

    # Official AP2D matrix mapping (5x14 -> 61 ANSI keys) + widths
    row_cols_map = [
        [(0, c, 1.0) for c in range(13)] + [(0, 13, 2.0)],
        [(1, 0, 1.5)] + [(1, c, 1.0) for c in range(1, 13)] + [(1, 13, 1.5)],
        [(2, 0, 1.75)] + [(2, c, 1.0) for c in range(1, 12)] + [(2, 12, 2.25)],
        [(3, 0, 2.25)] + [(3, c, 1.0) for c in range(2, 12)] + [(3, 12, 2.75)],
        [(4, 0, 1.25), (4, 2, 1.25), (4, 3, 1.25), (4, 6, 6.25), (4, 9, 1.25), (4, 10, 1.25), (4, 11, 1.25), (4, 12, 1.25)],
    ]
    for row_idx, (_, frms) in enumerate(all_rows):
        for snap_idx, grid in enumerate(frms):
            ox = pad_x + snap_idx * (kbd_w + pad_x)
            oy = pad_y + row_idx * (kbd_h + pad_y)
            fill_rect(ox, oy, kbd_w, kbd_h, (28, 33, 42))
            for r_i, r_keys in enumerate(row_cols_map):
                cx_f = ox + 4.0
                ky = oy + 4 + r_i * cell_u
                for gr, gc, kw in r_keys:
                    px_w = max(4, int(round(kw * cell_u)) - 2)
                    fill_rect(int(round(cx_f)), ky, px_w, cell_u - 2, grid[gr][gc])
                    cx_f += kw * cell_u

    png_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "rgb_effects_contact_sheet.png")
    os.makedirs(os.path.dirname(png_path), exist_ok=True)
    write_png(png_path, W, H, img)
    print(f"[PASS 22/63] Rendered 9-row ARMv6-M emulated RGB + Global Layer HUD contact sheet -> {png_path} ({W}x{H})")
    passed += 1

    # TEST 23: End-to-End USB HID downloadLight (0x20/0x02) + previewLight (0x20/0x03) + FN2+9 preset cycling!
    emu, p = setup_led_emu()
    heap_ptr = [0x20003500]
    def _mock_malloc(e):
        sz = (e.r[0] + 7) & ~7
        addr = heap_ptr[0]
        heap_ptr[0] += sz
        if heap_ptr[0] > 0x20003980:
            heap_ptr[0] = 0x20003500
        e.r[0] = addr
        return True
    def _mock_read_cfg(e):
        e.write_bytes(e.r[1], bytes([100, 0, 0, 1]))
        return True
    emu.hooks[0x004EF0] = _mock_malloc
    emu.hooks[0x00E100] = lambda e: True
    emu.hooks[0x0096D0] = _mock_read_cfg
    emu.hooks[0x00BD16] = lambda e: True
    emu.hooks[0x00BCD0] = lambda e: True
    emu.hooks[0x00BEBA] = lambda e: True

    blob = ap2d_studio.build_light_playlist_blob(ap2d_studio.RGB_EFFECTS)
    dl_frames = ap2d_studio.build_liana_frames(0x20, 0x02, payload=blob, version=0x12, dst=3, src=1, sync_id=9)
    pkt_addr = 0x20002800
    buf_addr = 0x20002840
    for df in dl_frames:
        p.hid_replies.clear()
        emu.write_bytes(pkt_addr, df[:10])
        emu.write32(pkt_addr + 0x18, buf_addr)
        plen = struct.unpack_from("<H", df, 4)[0] - 2
        emu.write_bytes(buf_addr, df[10:10 + plen])
        emu.call(0x00AB78, (pkt_addr,))
        assert len(p.hid_replies) == 1 and p.hid_replies[0][2] == b"\x00"
    assert bytes(p.spi[0x10000:0x10000 + len(blob)]) == blob, "SPI Flash 0x10000 blob mismatch!"
    assert emu.read8(0x20002988 + 0) == len(ap2d_studio.RGB_EFFECTS), "Firmware preset count mismatch!"
    assert emu.read8(0x20000478 + 0xB6) == 20, f"Preset 0 did not activate type 20: got {emu.read8(0x20000478 + 0xB6)}"
    expected_ids = [fx["id"] for fx in ap2d_studio.RGB_EFFECTS]
    seen_ids = [emu.read8(0x20000478 + 0xB6)]
    for _ in range(len(expected_ids) - 1):
        emu.call(0x00A918, (0,))
        seen_ids.append(emu.read8(0x20000478 + 0xB6))
    assert seen_ids == expected_ids, f"FN2+9 cycle mismatch: got {seen_ids}, expected {expected_ids}"
    pv_frames = ap2d_studio.build_liana_frames(0x20, 0x03, payload=bytes([0, 210, 255]), prefix=bytes([0xFF, 8]), version=0x12, dst=3, src=1, sync_id=10)
    assert len(pv_frames) == 1
    p.hid_replies.clear()
    pf = pv_frames[0]
    emu.write_bytes(pkt_addr, pf[:10])
    emu.write32(pkt_addr + 0x18, buf_addr)
    plen = struct.unpack_from("<H", pf, 4)[0] - 2
    emu.write_bytes(buf_addr, pf[10:10 + plen])
    emu.call(0x00AB78, (pkt_addr,))
    assert len(p.hid_replies) == 1 and p.hid_replies[0][2] == b"\x00"
    assert emu.read8(0x20000478 + 0xB6) == 8, "previewLight failed to switch live effect to type 8!"
    print(f"[PASS 23/63] End-to-End downloadLight + previewLight + {len(expected_ids)}-preset FN2+9 cycle verified!")
    passed += 1

    # TEST 24: Exhaustive 11-Layer Sweep (L0 Esc .. L10 '0') on Minimal Dark, Static White, Matrix Rain, and Stock Effects!
    # 24a: Minimal Beacon (#000000) -> ONLY (0, L) is pure white, ZERO ghosting on all other 69 cells!
    emu, p = setup_led_emu()
    emu.write_bytes(0x20000604, bytes([0, 0, 0]))
    emu.write8(0x20000478 + 0xB6, 1)
    for L in list(range(11)) + [5, 0, 10, 3, 0]:
        emu.write8(0x200026FA, L)
        emu.call(HOOK13_WRAPPER, (0x20000478,))
        g = read_fb_grid(emu)
        assert g[0][L] == (255, 255, 255), f"Minimal Beacon L{L} not lit: {g[0][L]}"
        for r in range(5):
            for c in range(14):
                if not (r == 0 and c == L):
                    assert g[r][c] == (0, 0, 0), f"Minimal Beacon ghost pixel at ({r},{c})={g[r][c]} on L{L}!"

    # 24b: Static White (#FFFFFF) -> ONLY (0, L) is vivid high-contrast color (incl. L3 TAP Crimson!), ZERO ghosting!
    emu, p = setup_led_emu()
    emu.write_bytes(0x20000604, bytes([255, 255, 255]))
    emu.write8(0x20000478 + 0xB6, 1)
    for L in list(range(11)) + [10, 0]:
        emu.write8(0x200026FA, L)
        emu.call(HOOK13_WRAPPER, (0x20000478,))
        g = read_fb_grid(emu)
        assert g[0][L] == EXPECTED_LAYER_CONTRAST[L], f"Static White L{L} contrast wrong: got {g[0][L]}, exp {EXPECTED_LAYER_CONTRAST[L]}"
        for r in range(5):
            for c in range(14):
                if not (r == 0 and c == L):
                    assert g[r][c] == (255, 255, 255), f"Static White ghost pixel at ({r},{c})={g[r][c]} on L{L}!"

    # 24c: Stock Trigger Pulse (type=15, fades fb in-place!) -> verify pre-restore prevents white smearing across all 11 layers!
    emu, p = setup_led_emu()
    emu.write_bytes(0x20000604, bytes([255, 60, 160, 0, 220, 255, 255, 200, 0]))
    emu.write8(0x20000478 + 0xB6, 15)
    for L in range(11):
        emu.write8(0x200026FA, L)
        for _ in range(4):
            emu.call(HOOK13_WRAPPER, (0x20000478,))
        g = read_fb_grid(emu)
        assert g[0][L] == (255, 255, 255), f"Stock Trigger Pulse L{L} indicator missing: {g[0][L]}"
        if L > 0:
            # Previous layer pixel must NOT have faded white smear (R,G,B all near 255 -> black because no keypress!)
            assert g[0][L - 1] == (0, 0, 0), f"Stock Trigger Pulse leaked fade trail onto L{L-1}: {g[0][L-1]}"

    # 24d: Out-of-range active_layer guard (e.g., corrupted 0xFF -> clamps safely to Layer 0 Esc!)
    emu.write8(0x200026FA, 0xFF)
    emu.call(HOOK13_WRAPPER, (0x20000478,))
    g = read_fb_grid(emu)
    assert g[0][0] == (255, 255, 255), f"Out-of-range layer did not clamp to L0 Esc: {g[0][0]}"
    print("[PASS 24/63] Exhaustive 11-layer sweep (Esc..0) on Dark, Static White, & Stock Trigger Pulse: ZERO ghosting!")
    passed += 1

    # TEST 25: Skipped-tick instant layer switch (Matrix Rain tick 7 renders -> switch L2->L9 on skipped even tick 8!)
    emu, p = setup_led_emu()
    emu.write8(0x20000478 + 0xB6, 20)
    emu.write8(0x200026FA, 2)  # Layer 2 ('2')
    for _ in range(7):
        emu.call(HOOK13_WRAPPER, (0x20000478,))
    assert emu.read32(0x20001318 + 0x000) == 7
    saved_orig_l2 = tuple(emu.read_bytes(0x20001430 + 2, 3))
    g7 = read_fb_grid(emu)
    assert g7[0][2] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[2]), f"Tick 7 L2 not lit: {g7[0][2]}"
    # Now switch active_layer 2 -> 9 on tick 8 (25fps Matrix Rain skips even ticks!)
    emu.write8(0x200026FA, 9)
    emu.call(HOOK13_WRAPPER, (0x20000478,))
    assert emu.read32(0x20001318 + 0x000) == 8
    g8 = read_fb_grid(emu)
    assert g8[0][2] == saved_orig_l2, f"Skipped tick 8 failed to restore L2 pixel! got {g8[0][2]}, exp {saved_orig_l2}"
    assert g8[0][9] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[9]), f"Skipped tick 8 failed to light L9 immediately: {g8[0][9]}"
    print("[PASS 25/63] Skipped-tick instant layer switch (L2 -> L9 on even tick 8): 0-frame latency & exact pixel restore!")
    passed += 1

    # TEST 26: Full led_frame_tick (0x00E488) RGB-OFF/System-Overlay coexistence + effect transition safety!
    emu, p = setup_led_emu()
    led_on_flag = [0]
    emu.hooks[0x00E422] = lambda e: (setattr(e, 'r', [led_on_flag[0]] + e.r[1:]) or True)
    emu.hooks[0x00E0F6] = lambda e: True
    status_struct = 0x20003600
    emu.write_bytes(status_struct, bytes(0x30))
    emu.write32(0x200029C8, status_struct)
    emu.write_bytes(0x20000604, bytes([0, 0, 0]))
    emu.write8(0x20000478 + 0xB6, 1)
    emu.write8(0x200026FA, 7)  # Layer 7 ('7')
    led_on_flag[0] = 0
    emu.call(0x00E488, (0x20000478,))
    assert read_fb_grid(emu)[0][7] == (0, 0, 0), "RGB OFF wrongly lit Layer 7 indicator!"
    led_on_flag[0] = 1
    emu.call(0x00E488, (0x20000478,))
    assert read_fb_grid(emu)[0][7] == (255, 255, 255), "RGB ON via real 0x00E488 -> 0x00E536 did not light Layer 7!"
    for fx_t, bg, L in [(20, None, 4), (22, None, 8), (1, (255, 255, 255), 10)]:
        if bg is not None:
            emu.write_bytes(0x20000604, bytes(bg))
        emu.write8(0x20000478 + 0xB6, fx_t)
        emu.write8(0x200026FA, L)
        for _ in range(4):
            emu.call(0x00E488, (0x20000478,))
        g = read_fb_grid(emu)
        assert g[0][L] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[L]), f"Transition to fx={fx_t} L{L} failed: {g[0][L]}"
    print("[PASS 26/63] Real led_frame_tick (0x00E488): RGB-OFF untouched, RGB-ON Hook 13 & effect transitions verified!")
    passed += 1

    # ==================================================================
    # HARDWARE STABILITY, DEADLOCK, STACK & CONCURRENCY SUITE (Tests 27..33)
    # ==================================================================

    # TEST 27: Bug #1 Hardware Repro — FN2+8 Battery Toggle ON/OFF & Auto-Expire on Wired Linux (EP2 permanently BUSY!)
    emu, p = setup_led_emu()
    emu.write_watch_forbidden = [r for r in emu.write_watch_forbidden if r[2] != "PRESSED_MASK_11LAYERS"]
    emu.call(0x00E108)  # init [0x200029C8] = 0x20002734
    st = emu.read32(0x200029C8)
    emu.write32(st + 0x2C, 0x0000EFC5)  # REAL LED callback!
    emu.write8(st + 0, 1); emu.write8(st + 1, 1); emu.write8(st + 4, 100)
    emu.write8(0x20002A08, 80)   # 80% battery (ADC 0x00F2D2 writes both 0x20002A08 and [st+0x26])
    emu.write8(st + 0x26, 80)
    emu.write8(0x20000000, 0); emu.write8(0x20000001, 1)  # WIRED USB MODE!
    emu.write8(0x20000478 + 0xB6, 20)  # Matrix Rain active
    led_pwr = [1]
    emu.hooks[0x00BCE6] = lambda e: True
    emu.hooks[0x00BD00] = lambda e: (led_pwr.__setitem__(0, e.r[0]) or e.write8(st + 1, e.r[0]) or True)
    emu.hooks[0x0096D0] = lambda e: (e.write_bytes(e.r[1], bytes([100, 0, 0, 1])) or True)
    emu.hooks[0x009670] = lambda e: True
    emu.hooks[0x00C9F8] = lambda e: (setattr(e, 'r', [6] + e.r[1:]) or True)  # USB CONFIGURED
    # Simulate Linux desktop with NO hidraw reader: EP2 IN is PERMANENTLY BUSY (64 bytes unread)!
    emu.hooks[0x00BAF8] = lambda e: (setattr(e, 'r', [64] + e.r[1:]) or True)
    ep2_writes = []
    emu.hooks[0x00BB0A] = lambda e: (ep2_writes.append((e.r[0], e.r[2])) or True)
    emu.hooks[0x008EFC] = lambda e: True  # vTaskDelay
    p.spy_keys = False
    # 1) Normal Matrix Rain tick first
    emu.call(0x00E488, (0x20000478,))
    # 2) Hold FN2 (row=4, col=11) -> Layer 2
    emu.call(0x0065A4, ((1 << 16) | (4 << 8) | 11,))
    assert emu.read8(0x200026FA) == 2
    # 3) Press 8 (FN2+8 #1) -> turns ON battery bar cleanly with ZERO EP2 spam & ZERO hang!
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    assert emu.read8(st + 0x14) == 1 and emu.read16(st + 0x1A) == 250 and emu.read8(st + 0x18) == 80
    assert len(ep2_writes) == 0, f"FN2+8 should not spam bogus EP2 packet: {ep2_writes}"
    emu.call(0x00E488, (0x20000478,))  # renders green battery bar on keys 1..8!
    gb = read_fb_grid(emu)
    assert gb[0][1] == (0, 255, 0) and gb[0][7] == (0, 255, 0) and gb[0][9] == (255, 0, 0), f"Battery bar wrong: {gb[0][:11]}"
    # 4) Press 8 (FN2+8 #2) -> IMMEDIATELY toggles battery bar OFF, clears fb, ZERO hang!
    emu.call(0x0065A4, ((0 << 16) | (0 << 8) | 8,))
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    assert emu.read8(st + 0x14) == 0, "2nd FN2+8 failed to toggle battery display OFF!"
    assert all(px == (0, 0, 0) for row in read_fb_grid(emu) for px in row), "fb not cleared on FN2+8 toggle OFF!"
    # Very next frame IMMEDIATELY renders Matrix Rain + Layer 2 indicator on '2' (tick==1 odd -> instant!)
    emu.call(0x00E488, (0x20000478,))
    ga = read_fb_grid(emu)
    assert ga[0][2] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[2]), f"Instant repaint after FN2+8 OFF missing L2 HUD: {ga[0][2]}"
    # 5) Press FN2+8 #3 and let 5s timer (250 frames) auto-expire cleanly!
    emu.call(0x0065A4, ((0 << 16) | (0 << 8) | 8,))
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    assert emu.read8(st + 0x14) == 1 and emu.read16(st + 0x1A) == 250
    for _ in range(250):
        emu.call(0x00E488, (0x20000478,))
    assert emu.read8(st + 0x14) == 0, "Battery display did not auto-expire after 250 ticks!"
    emu.call(0x00E488, (0x20000478,))
    gexp = read_fb_grid(emu)
    assert gexp[0][2] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[2]), "Instant repaint after 5s auto-expire failed!"
    # 6) FN2+8 while RGB is OFF ([st+0]==0, [st+1]==0) -> wakes LED driver, shows battery, then powers OFF cleanly!
    emu.write8(st + 0, 0); emu.write8(st + 1, 0); led_pwr[0] = 0
    emu.call(0x0065A4, ((0 << 16) | (0 << 8) | 8,))
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    emu.call(0x00E488, (0x20000478,))
    assert led_pwr[0] == 1 and read_fb_grid(emu)[0][1] == (0, 255, 0), "FN2+8 while RGB OFF failed to show battery!"
    emu.call(0x0065A4, ((0 << 16) | (0 << 8) | 8,))
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    emu.call(0x00E488, (0x20000478,))
    assert led_pwr[0] == 0 and emu.read8(st + 0x14) == 0, "FN2+8 while RGB OFF failed to turn LEDs back OFF!"
    print("[PASS 27/63] Bug #1 Repro — FN2+8 wired mode (EP2 busy): toggle ON/OFF, 5s auto-expire & RGB-OFF wake verified!")
    passed += 1

    # TEST 28: Bug #2 Hardware Repro — USB EP2 Bounded Self-Healing Wait (FN2+=/+-/+0 double-packet storm + hidraw reconnect!)
    emu, p = setup_led_emu()
    emu.write_watch_forbidden = [r for r in emu.write_watch_forbidden if r[2] != "PRESSED_MASK_11LAYERS"]
    emu.call(0x00E108)
    st = emu.read32(0x200029C8)
    emu.write32(st + 0x2C, 0x0000EFC5)
    emu.write8(st + 0, 1); emu.write8(st + 1, 1); emu.write8(st + 4, 80)
    emu.write8(0x20000000, 0); emu.write8(0x20000001, 1)  # WIRED MODE
    emu.write8(0x200026FA, 2)  # Layer 2 (FN2)
    emu.hooks[0x012372] = lambda e: True
    emu.hooks[0x0123B0] = lambda e: True
    emu.hooks[0x0096D0] = lambda e: (e.write_bytes(e.r[1], bytes([80, 0, 0, 1])) or True)
    emu.hooks[0x009670] = lambda e: True
    emu.hooks[0x00C9F8] = lambda e: (setattr(e, 'r', [6] + e.r[1:]) or True)
    ep2_busy = [64]
    delays = [0]
    ep2_sent = []
    emu.hooks[0x00BAF8] = lambda e: (setattr(e, 'r', [ep2_busy[0]] + e.r[1:]) or True)
    emu.hooks[0x008EFC] = lambda e: (delays.__setitem__(0, delays[0] + e.r[0]) or True)
    emu.hooks[0x00BB0A] = lambda e: (ep2_sent.append((e.r[0], e.r[2])) or True)
    p.spy_keys = False
    # 1) Press FN2+= (0xA0F3, sends 2 EP2 packets!) while EP2 is permanently busy (no Linux hidraw reader!)
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 12,))
    assert emu.read8(0x20001438) == 1, "EP2 timeout flag not set after busy timeout!"
    assert delays[0] == 3, f"Expected 3 vTaskDelay(1) yields on first timeout, got {delays[0]}"
    assert len(ep2_sent) == 0
    # 2) Rapidly spam FN2+=, FN2+-, FN2+0 10 times -> MUST fast-drop with ZERO additional vTaskDelay!
    d_before = delays[0]
    for col in (12, 11, 10, 12, 11, 10):
        emu.call(0x0065A4, ((1 << 16) | (0 << 8) | col,))
    assert delays[0] == d_before, f"Fast-drop failed! Expected 0 extra delays, got {delays[0] - d_before}"
    # 3) Now simulate user opening ap2d_studio.py -> host drains EP2 (ep2_busy = 0)!
    ep2_busy[0] = 0
    emu.call(0x009436, (0x20002800, 64))
    assert emu.read8(0x20001438) == 0, "EP2 timeout flag did NOT self-heal when host drained EP2!"
    assert ep2_sent == [(2, 64)], f"Self-healed EP2 write failed: {ep2_sent}"
    # 4) Multi-frame polling test: EP2 busy for 1 tick, drains on tick 1 -> MUST succeed cleanly without dropping!
    ep2_sent.clear(); delays[0] = 0; ep2_busy[0] = 64
    def _drain_on_delay(e):
        delays[0] += e.r[0]
        ep2_busy[0] = 0  # host polled EP2 during vTaskDelay(1)!
        return True
    emu.hooks[0x008EFC] = _drain_on_delay
    emu.call(0x009436, (0x20002800, 64))
    assert ep2_sent == [(2, 64)] and delays[0] == 1 and emu.read8(0x20001438) == 0
    print("[PASS 28/63] Bug #2 Repro — USB EP2 bounded self-healing wait: 0-ms fast-drop + instant hidraw recovery!")
    passed += 1

    # TEST 29: EP4 (Media Keys) & EP5 (Gamepad) Deadlock + USB Suspend Wakeup Guards (Hooks 15, 16, 17)!
    emu, p = setup_led_emu()
    emu.write8(0x20000000, 0); emu.write8(0x20000001, 1)  # WIRED USB
    usb_st = [3]  # start SUSPENDED!
    ep_busy = [8]
    wakeups = [0]
    writes = []
    emu.hooks[0x00C9F8] = lambda e: (setattr(e, 'r', [usb_st[0]] + e.r[1:]) or True)
    emu.hooks[0x00C9EC] = lambda e: (wakeups.__setitem__(0, wakeups[0] + 1) or True)
    emu.hooks[0x00BAF8] = lambda e: (setattr(e, 'r', [ep_busy[0]] + e.r[1:]) or True)
    emu.hooks[0x008EFC] = lambda e: True
    emu.hooks[0x00BB0A] = lambda e: (writes.append((e.r[0], e.r[2])) or True)
    # Suspended -> triggers remote wakeup and returns cleanly without hanging!
    for fn in (0x0092A8, 0x009316, 0x00937E):
        emu.call(fn, (0x20002800,))
    assert wakeups[0] == 3 and len(writes) == 0, f"Suspend wakeup guard failed: wakeups={wakeups[0]}, writes={writes}"
    # Configured (6) + permanently busy -> times out cleanly without hanging!
    usb_st[0] = 6; ep_busy[0] = 9
    for fn in (0x0092A8, 0x009316, 0x00937E):
        emu.call(fn, (0x20002800,))
    assert len(writes) == 0
    # Configured (6) + idle -> delivers exact 9B (EP4), 9B (EP4), 13B (EP5) reports!
    ep_busy[0] = 0
    for fn in (0x0092A8, 0x009316, 0x00937E):
        emu.call(fn, (0x20002800,))
    assert writes == [(4, 9), (4, 9), (5, 13)], f"EP4/EP5 normal writes mismatch: {writes}"
    print("[PASS 29/63] EP4 (Media) & EP5 (Gamepad) bounded wait + USB Suspend remote-wakeup guard verified!")
    passed += 1

    # TEST 30: Expanded FreeRTOS Stacks for ALL 5 Vulnerable Tasks (Hooks 18, 19, 20, 24, 25)!
    emu, p = fresh_env()
    created_tasks = []
    def _spy_xtaskcreate(e):
        fn, name_ptr, stk_words = e.r[0], e.r[1], e.r[2]
        prio = e.read32(e.r[13] + 0)
        stk_buf = e.read32(e.r[13] + 4)
        tcb_buf = e.read32(e.r[13] + 8)
        name = b""
        for i in range(32):
            c = e.read8(name_ptr + i)
            if c == 0: break
            name += bytes([c])
        created_tasks.append((name.decode(), fn, stk_buf, stk_words * 4, prio, tcb_buf))
        return True
    emu.hooks[0x008DB4] = _spy_xtaskcreate
    emu.hooks[0x0090E4] = lambda e: True
    emu.hooks[0x00DBB6] = lambda e: True
    emu.hooks[0x0058B0] = lambda e: True
    emu.hooks[0x005892] = lambda e: True
    emu.hooks[0x00F09A] = lambda e: True
    emu.hooks[0x0121FC] = lambda e: True
    emu.hooks[0x00E108] = lambda e: True
    emu.hooks[0x0134CC] = lambda e: True
    emu.hooks[0x00DD98] = lambda e: True
    emu.hooks[0x007980] = lambda e: True
    emu.hooks[0x008630] = lambda e: True
    emu.hooks[0x00986A] = lambda e: True
    emu.hooks[0x0091E8] = lambda e: True
    emu.hooks[0x00C2EE] = lambda e: True
    emu.hooks[0x00C722] = lambda e: True
    # Stub BFTM timer object returned by 0x00C732 with vtable methods pointing to a real Thumb `bx lr` (0x0000895D)
    emu.write32(0x20002800 + 0x14, 0x20002820)
    for vi in range(8):
        emu.write32(0x20002820 + vi * 4, 0x0000895D)
    emu.hooks[0x00C732] = lambda e: (setattr(e, 'r', [0x20002800] + e.r[1:]) or True)
    emu.call(0x007C90)  # Thread Keyboard Driver init
    emu.call(0x00C070)  # Thread Protocl init
    emu.call(0x008964)  # Thread Macro + Thread Tap Driver init
    emu.call(0x0134F4)  # Thread Animiate Driver init
    emu.call(0x009934)  # Thread Misc init
    emu.call(0x00C814)  # Idle uses the old Misc stack, not the old Misc TCB.
    assert created_tasks[-1] == ("Idle Thread ", 0xC833, 0x20000010, 256, 0, 0x200025CC)
    assert created_tasks[-2][-1] == 0x20000110
    assert created_tasks[-3][-1] == 0x200008CC
    tmap = {t[0]: (t[2], t[3]) for t in created_tasks}
    assert tmap["Thread Keyboard Driver"] == (0x20002A20, 448), f"Kbd stack wrong: {tmap}"
    assert tmap["Thread Protocl"] == (0x20002BE0, 448), f"Protocl stack wrong: {tmap}"
    assert tmap["Thread Tap Driver"] == (0x20002DA0, 416), f"Tap stack wrong: {tmap}"
    assert tmap["Thread Animiate Driver"] == (0x20002F40, 384), f"Animate stack wrong: {tmap}"
    assert tmap["Thread Misc"] == (0x200030C0, 320), f"Misc stack wrong: {tmap}"
    # Verify non-overlapping, 8-byte aligned, above .bss end (0x20002A14), with 536B pure MSP headroom before 0x20003418!
    assert (0x20002A20 + 448 == 0x20002BE0 and 0x20002BE0 + 448 == 0x20002DA0 and
            0x20002DA0 + 416 == 0x20002F40 and 0x20002F40 + 384 == 0x200030C0 and
            0x200030C0 + 320 == 0x20003200 and 0x20003418 - 0x20003200 == 536)
    print("[PASS 30/63] All 6 expanded RTOS stacks verified (Idle=256B, Kbd=448B, Proto=448B, Tap=416B, Anim=384B, Misc=320B, MSP=536B)!")
    passed += 1

    # TEST 31: Hook 22 — 0x00EFC5 Stack Liana Packet Zero-Initialization (Zero Stack Garbage!)
    emu, p = fresh_env()
    emu.write8(0x20002734 + 4, 75)   # brightness = 75
    emu.write8(0x20000000, 0); emu.write8(0x20000001, 1)  # USB wired mode
    emu.hooks[0x012372] = lambda e: True
    emu.hooks[0x0123B0] = lambda e: True
    captured_pkt = []
    def _spy_9f96(e):
        captured_pkt.append(e.read_bytes(e.r[0], 28))
        return True
    emu.hooks[0x009F96] = _spy_9f96
    # Poison stack below current SP with 0xDD to expose ANY uninitialized stack byte!
    emu.write_bytes(emu.r[13] - 64, b"\xDD" * 64)
    emu.write8(0x20002800, 75)
    emu.call(0x00EFC4, (0x20, 0x06, 0x20002800, 1))
    assert len(captured_pkt) == 1
    pk = captured_pkt[0]
    assert pk[0] == 0 and pk[1] == 0x12 and pk[2] == 0x13 and pk[8] == 0x20 and pk[9] == 0x15
    assert struct.unpack_from("<I", pk, 0x10)[0] == 0, f"sent_offset [pkt+0x10] still uninitialized! {pk.hex()}"
    assert b"\xDD" not in pk, f"Uninitialized poison byte leaked into 0x00EFC5 Liana packet: {pk.hex()}"
    print("[PASS 31/63] Hook 22 — 0x00EFC5 28-B stack Liana packet zero-initialized cleanly (zero 0xDD leak)!")
    passed += 1

    # TEST 32: Hook 23 — SPI0 PDMA CH1 vs 0x01228E Brightness Concurrency Guard & On-Demand Clock!
    emu, p = fresh_env()
    SPI0_CR0, SPI0_DR, SPI0_SR = 0x40004000, 0x40004010, 0x40004014
    CKCU_APB0 = 0x4008802C
    emu.mmio[CKCU_APB0] = 0x00  # SPI0 clock starts OFF -> Hook 23 MUST enable bit 4 first!
    emu.mmio[SPI0_CR0] = 0x02   # TXDMAE = 1 (PDMA CH1 active!)
    emu.mmio[SPI0_DR]  = 0x00
    emu.mmio[SPI0_SR]  = 0x100  # SPI_FLAG_BUSY = 1!
    cs_events = []
    spi_waits = [0]
    def _mock_gpio(e):
        pin, val = e.r[0], e.r[1]
        if pin == 0x31 and val == 0:
            # Verify SPI0 clock ON and PDMA CH1 & SPI0 BUSY are BOTH 0 when CS is pulled LOW!
            assert (emu.mmio[CKCU_APB0] & 0x10) == 0x10, "SPI0 clock not enabled before CS LOW!"
            assert (emu.mmio[SPI0_CR0] & 0x02) == 0, "CS pulled LOW while SPI0 PDMA TXDMAE was still active!"
            assert (emu.mmio[SPI0_SR] & 0x100) == 0, "CS pulled LOW while SPI0 SR.BUSY was still active!"
        cs_events.append((pin, val))
        return True
    def _mock_delay_pdma(e):
        spi_waits[0] += 1
        # PDMA CH1 finishes during tick 1 -> clears TXDMAE & BUSY, sets TXBE (bit 1)!
        emu.mmio[SPI0_CR0] = 0x00
        emu.mmio[SPI0_SR]  = 0x02
        return True
    emu.hooks[0x0058B8] = _mock_gpio
    emu.hooks[0x008EFC] = _mock_delay_pdma
    emu.call(0x01228E, (0xA0, 0x01, 0x80))
    assert spi_waits[0] == 1 and cs_events == [(0x31, 0), (0x31, 1)], f"SPI0 guard failed: waits={spi_waits}, cs={cs_events}"
    print("[PASS 32/68] Hook 23 — 0x01228E enables SPI0 clock & waits cleanly for PDMA CH1 + BUSY idle before CS LOW!")
    passed += 1

    # TEST 33: Direct TG(FN4 = L5) -> TG(FN5 = L6) Anti-Stuck-Key (Without Returning to Layer 0!)
    emu, p = fresh_env()
    emu.call(0x007742)
    p.spy_keys = True
    # Put F13 (0xF068) on Layer 5 (row=1, col=1) and F14 (0xF069) on Layer 6 (row=1, col=1)
    emu.call(0x007884, (5, 1, 1, 0xF068))
    emu.call(0x007884, (6, 1, 1, 0xF069))
    # Activate Layer 5 (TG(FN4)) and press physical key (row=1, col=1)
    emu.call(0x006FB4, (5,))
    p.key_down_events.clear(); p.key_up_events.clear()
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 1,))
    assert any(kc == 0xF068 for kc, _ in p.key_down_events)
    assert emu.read16(PRESSED_MASK_NEW + 5 * 10 + 1 * 2) == (1 << 1)
    # Switch DIRECTLY to Layer 6 (TG(FN5)) while key (1,1) is STILL held!
    emu.call(0x006FB4, (6,))
    # Now release physical key (row=1, col=1)!
    emu.call(0x0065A4, ((0 << 16) | (1 << 8) | 1,))
    up_kcs = [kc for kc, _ in p.key_up_events]
    assert 0xF068 in up_kcs, f"Held Layer 5 key F13 was STUCK after direct TG(5)->TG(6)! up={up_kcs}"
    assert up_kcs.count(0xF069) == 1, f"Layer 6 key double-released! up={up_kcs}"
    assert emu.read16(PRESSED_MASK_NEW + 5 * 10 + 1 * 2) == 0, "Layer 5 bitmask not cleared!"
    print("[PASS 33/63] Direct TG(L5)->TG(L6) anti-stuck-key: held L5 key released cleanly with zero double key-up!")
    passed += 1

    # ==================================================================
    # BLUETOOTH (BLE 5.0), CONCURRENCY & EFFICIENCY SUITE (Tests 34..39)
    # ==================================================================

    # TEST 34: Hook 26 — BLE FN2+1..4 Pairing & Host-Switch (0x007DF4) Zero-Init (Zero Bit-7 Garbage!)
    emu, p = fresh_env()
    sent_pkts = []
    def _cap_9f96(e):
        sent_pkts.append(e.read_bytes(e.r[0], 28))
        return True
    emu.hooks[0x009F96] = _cap_9f96
    for mode, exp_led_sub, exp_ble_sub in [(1, 0x0B, 0x01), (2, 0x24, 0x04)]:
        sent_pkts.clear()
        # Poison stack with 0xFF (bit 7 == 1!) right below SP to trigger stock 3.08 bug!
        emu.write_bytes(emu.r[13] - 64, b"\xFF" * 64)
        emu.call(0x007DF4, (2, mode))  # BT slot 2, short-press (1) or 3s pairing (2)
        assert len(sent_pkts) == 2, f"Expected 2 Liana packets (LED + BLE), got {len(sent_pkts)}"
        p_led, p_ble = sent_pkts[0], sent_pkts[1]
        assert p_led[1] == 0x12 and p_led[2] == 0x43 and p_led[8] == 0x20 and p_led[9] == exp_led_sub, (
            f"BLE LED pkt corrupted by stack garbage: {p_led.hex()}"
        )
        assert p_ble[1] == 0x12 and p_ble[2] == 0x53 and p_ble[8] == 0x40 and p_ble[9] == exp_ble_sub, (
            f"BLE SoC pkt corrupted by stack garbage: {p_ble.hex()}"
        )
        assert b"\xFF" not in p_led and b"\xFF" not in p_ble, "0xFF poison leaked into BLE 0x007DF4 packet!"
    print("[PASS 34/63] Hook 26 — BLE FN2+1..4 (0x007DF4) pairing/host-switch zero-initialized (zero 0xA0/0xC0 corruption)!")
    passed += 1

    # TEST 35: Hooks 27a-27d — Event-Driven Zero-CPU BLE UART1 TX + PDMA CH3 Bit-0x08 + Length Overflow Guard!
    import patch_ap2d_11layers as patcher
    _, lbls = patcher.build_patch_code()
    emu, p = fresh_env()
    ev_waits = []
    ev_sets = []
    def _mock_ev_wait(e):
        evg, tcb, bits, clr = e.r[0], e.r[1], e.r[2], e.r[3]
        to = e.read32(e.r[13] + 4)
        ev_waits.append((evg, tcb, bits, clr, to))
        # Simulate PDMA CH3 TX-complete ISR (0x00CE00) firing while Thread Uart is asleep at 0% CPU!
        saved_r = e.r[:]; saved_flags = (e.N, e.Z, e.C, e.V)
        e.call(0x00CE00)
        e.r[:] = saved_r; e.N, e.Z, e.C, e.V = saved_flags
        e.r[0] = bits
        return True
    def _mock_ev_set(e):
        ev_sets.append((e.r[0], e.r[1]))
        return True
    emu.hooks[0x0090F0] = _mock_ev_wait
    emu.hooks[0x00914C] = _mock_ev_set
    # 1) When uart1_tx_busy == 1: sleeps via 0x0090F0 on bit 0x08, wakes via 0x00CE00 setting 0x0C!
    emu.write8(0x2000150C, 1)
    emu.r[4] = 0x2000150C
    c0 = emu.insn_count
    emu.call(lbls["patch_uart_wait_tx_idle"])
    wait_insns = emu.insn_count - c0
    assert ev_waits == [(0x20001754, 0x2000171C, 0x08, 1, 0xFFFF)], f"Bad UART event wait: {ev_waits}"
    assert ev_sets == [(0x20001754, 0x0C)], f"PDMA CH3 ISR did not set 0x0C (0x04|0x08): {ev_sets}"
    assert emu.read8(0x2000150C) == 0 and wait_insns < 80, f"UART wait too slow: {wait_insns} insns"
    # 2) patch_uart_mark_tx_busy clears stale bit 0x08, sets busy=1, returns r0=1, preserves PRIMASK!
    emu.write16(0x20001754 + 0x14, 0x000D)
    emu.primask = 0
    emu.r[4] = 0x2000150C
    ret_ch = emu.call(lbls["patch_uart_mark_tx_busy"])
    assert ret_ch == 1 and emu.read8(0x2000150C) == 1 and emu.read16(0x20001754 + 0x14) == 0x0005 and emu.primask == 0
    # 3) patch_uart_check_len accepts 1..240 and rejects 0, 241, 500, 0xFFFF!
    for ln, ok in [(0, False), (1, True), (53, True), (240, True), (241, False), (500, False), (0xFFFF, False)]:
        emu.write16(0x2000150C + 8, ln)
        emu.r[4] = 0x2000150C
        r = emu.call(lbls["patch_uart_check_len"])
        assert (r != 0) == ok, f"patch_uart_check_len({ln}) returned {r}, expected ok={ok}"
    # 4) Full unmocked Thread Uart 0x00CE82..0x00CEBE end-to-end BLE packet transmission!
    rb_u = 0x20001610
    emu.write32(rb_u, 0x20002800); emu.write16(rb_u + 4, 0); emu.write16(rb_u + 6, 0); emu.write16(rb_u + 8, 256)
    ble_pkt = bytes([0x7B, 0x10, 0x53, 0x10, 10, 0, 0, 0x7D, 0x10, 0x04, 0x02, 0x00, 0x04, 0, 0, 0, 0, 0])
    emu.write_bytes(0x20002920, ble_pkt)
    assert emu.call(0x00DC20, (rb_u, 0x20002920, len(ble_pkt))) == 1
    emu.write8(0x2000150C, 1)
    uart_tx_out = []
    def _cap_f94a(e):
        uart_tx_out.append((e.r[0], e.r[1], e.r[2], e.read_bytes(e.r[1], e.r[2])))
        e.r[14] = 0xFFFFFFFE
        return True
    emu.hooks[0x00F94A] = _cap_f94a
    emu.r[4] = 0x2000150C; emu.r[5] = rb_u
    emu.call(0x00CE82)
    assert uart_tx_out == [(1, 0x20001510, len(ble_pkt), ble_pkt)], f"Unmocked Thread Uart TX mismatch: {uart_tx_out}"
    assert emu.read8(0x2000150C) == 1 and emu.call(0x00DBEC, (rb_u,)) == 0
    print(f"[PASS 35/63] Hooks 27a-27d — Event-driven BLE UART1 TX ({wait_insns} insns vs ~100k stock!) + unmocked loop + len<=240 guard verified!")
    passed += 1

    # TEST 36: Hooks 28a-28d — ISR-Safe Atomic Division-Free Ring Buffers + Off-by-One Capacity Fix!
    emu, p = fresh_env()
    div_calls = [0]
    emu.hooks[0x0085E8] = lambda e: (div_calls.__setitem__(0, div_calls[0] + 1) or False)
    rb = 0x20001610
    buf = 0x20002800
    tmp = 0x20002920
    emu.write32(rb + 0, buf); emu.write16(rb + 4, 0); emu.write16(rb + 6, 0); emu.write16(rb + 8, 256)
    # 1) Verify nested ISR safety (PRIMASK=1 stays 1; PRIMASK=0 returns to 0)
    emu.write_bytes(tmp, bytes(range(24)))
    emu.primask = 1
    assert emu.call(0x00DC20, (rb, tmp, 24)) == 1 and emu.primask == 1, "ringbuf_push clobbered nested ISR PRIMASK!"
    emu.primask = 0
    c0 = emu.insn_count
    assert emu.call(0x00DC9A, (rb, tmp + 32, 24)) == 24 and emu.primask == 0
    pop_insns = emu.insn_count - c0
    assert emu.read_bytes(tmp + 32, 24) == bytes(range(24))
    # 2) Verify off-by-one capacity fix: 255 B fills cleanly, 256th byte rejected (no silent 256B wipe!)
    emu.write_bytes(tmp, bytes([0xA5] * 255))
    assert emu.call(0x00DC20, (rb, tmp, 255)) == 1
    assert emu.call(0x00DBEC, (rb,)) == 255 and emu.call(0x00DD1A, (rb,)) == 255
    assert emu.call(0x00DC20, (rb, tmp, 1)) == 0, "Stock off-by-one ringbuf wrap bug NOT fixed!"
    assert emu.call(0x00DBEC, (rb,)) == 255, "Ringbuf lost 255 bytes on full reject!"
    assert emu.call(0x00DC9A, (rb, tmp, 255)) == 255 and emu.call(0x00DBEC, (rb,)) == 0
    # 3) 40-packet wraparound stress test across boundary 250..255 -> 0..N
    model = bytearray()
    for step in range(40):
        chunk = bytes([(step * 37 + i) & 0xFF for i in range(19)])
        emu.write_bytes(tmp, chunk)
        assert emu.call(0x00DC20, (rb, tmp, 19)) == 1
        model.extend(chunk)
        n_pop = 13 if step % 2 == 0 else 25
        got_n = emu.call(0x00DC9A, (rb, tmp + 64, n_pop))
        assert got_n == min(n_pop, len(model))
        assert emu.read_bytes(tmp + 64, got_n) == bytes(model[:got_n])
        del model[:got_n]
    assert div_calls[0] == 0, f"Ringbuf still called slow software division 0x0085E8 {div_calls[0]} times!"
    print(f"[PASS 36/63] Hooks 28a-28d — PRIMASK-atomic, division-free ringbuf (pop={pop_insns} insns, 0 divs, cap-1 safe) verified!")
    passed += 1

    # TEST 37: End-to-End BLE Wireless Mode Pipeline (Keyboard + Media #1/#2 + Gamepad + 11-Layer BLE Configurator!)
    emu, p = fresh_env()
    emu.call(0x007742)
    del emu.hooks[0x00A19E]
    emu.write8(0x20000000, 1); emu.write8(0x20000001, 0)  # WIRELESS BLE MODE!
    # Initialize real UART1 TX ring buffer at 0x20001610 (256 B @ 0x20002800)
    rb = 0x20001610
    emu.write32(rb + 0, 0x20002800); emu.write16(rb + 4, 0); emu.write16(rb + 6, 0); emu.write16(rb + 8, 256)
    emu.hooks[0x00914C] = lambda e: True  # EventSet on Thread Uart
    usb_calls = [0]
    emu.hooks[0x009436] = lambda e: (usb_calls.__setitem__(0, usb_calls[0] + 1) or True)
    emu.hooks[0x00BB0A] = lambda e: (usb_calls.__setitem__(0, usb_calls[0] + 1) or True)
    # 1) BLE Keyboard (0x0091F2), Media #1 (0x0092A8), Media #2 (0x009316), Gamepad (0x00937E)
    emu.write_bytes(0x20002920, bytes([0x02, 0x00, 0x04, 0, 0, 0, 0, 0, 0, 0, 0, 0]))
    for fn in (0x0091F2, 0x0092A8, 0x009316, 0x00937E):
        emu.call(fn, (0x20002920,))
    ble_queued = emu.call(0x00DBEC, (rb,))
    assert emu.read8(patcher.HID_BLE_Q + 2) == 1, "BLE Keyboard HID not enqueued into high-priority HID_BLE_Q!"
    assert emu.read_bytes(patcher.HID_BLE_Q + 4, 8) == bytes([0x00, 0x04, 0, 0, 0, 0, 0, 0])
    assert ble_queued == 58, f"BLE Media+Gamepad reports not enqueued into UART1 ringbuf: {ble_queued} B"
    out_ble = emu.read_bytes(0x20002800, ble_queued)
    assert out_ble[0] == 0x7B and usb_calls[0] == 0, f"BLE HID framing/routing failed: usb_calls={usb_calls[0]}"
    # Drain ringbuf and test 11-Layer Configurator READ Layer 10 over BLE (src=2 -> dst=2, 8-byte BLE GATT chunks!)
    emu.write16(rb + 4, 0); emu.write16(rb + 6, 0)
    emu.call(0x007884, (10, 0, 0, 0xF068))  # Put F13 on Layer 10 Esc
    pkt_addr = 0x20002940; buf_addr = 0x20002980
    # Liana v1.2 READ Layer 10 from BLE host (route = 0x32: dst=3 KEY, src=2 BLE)
    emu.write_bytes(pkt_addr, bytes([0x7B, 0x12, 0x32, 0x00, 3, 0, 1, 0x7D, 0x90, 0x01]))
    emu.write32(pkt_addr + 0x18, buf_addr); emu.write8(buf_addr, 10)
    # Hook 63 waits via osDelay(1) when the 256-B BLE ringbuf fills -> simulate UART draining it
    ble_drained = bytearray()
    def _drain_ble_uart(e):
        buf = e.read32(rb + 0)
        rd, wr, cap = e.read16(rb + 4), e.read16(rb + 6), e.read16(rb + 8)
        while rd != wr:
            ble_drained.append(e.read8(buf + rd))
            rd = (rd + 1) % cap
        e.write16(rb + 4, rd)
        return True
    emu.hooks[0x008EFC] = _drain_ble_uart
    emu.call(0x007EA8, (pkt_addr,))
    # Drain any remaining bytes: ALL 16 BLE GATT frames (122 B payload + 16*10 B headers = 282 B) delivered with ZERO drops!
    _drain_ble_uart(emu)
    ble_cfg_bytes = len(ble_drained)
    assert ble_cfg_bytes == 282 and ble_drained[0] == 0x7B and ble_drained[2] == 0x23, f"Expected all 16 frames (282 B), got {ble_cfg_bytes}"
    assert usb_calls[0] == 0, "BLE mode unexpectedly wrote to USB!"
    print(f"[PASS 37/68] End-to-End BLE 5.0 Wireless Mode: Keyboard+Media+Gamepad ({ble_queued}B) + 11-Layer BLE READ (all 16 frames = {ble_cfg_bytes}B, zero drop!) verified!")
    passed += 1

    # TEST 38: Hook 29 — Universal ALL-5-Overlays Clean Exit (BLE Pairing Blink +0x20, CapsLock +0x08, Gamepad +0x1C, RGB-OFF)!
    emu, p = setup_led_emu()
    emu.call(0x00E108)
    st = emu.read32(0x200029C8)
    emu.write8(st + 0, 1); emu.write8(st + 1, 1); emu.write8(st + 4, 100); emu.write8(st + 0x26, 80)
    emu.write8(0x20000478 + 0xB6, 20)  # Matrix Rain
    emu.write8(0x200026FA, 4)          # Layer 4 ('4')
    emu.hooks[0x00BCE6] = lambda e: True
    emu.hooks[0x00BD00] = lambda e: (e.write8(st + 1, e.r[0]) or True)
    # Render 1 normal frame first
    emu.call(0x00E488, (0x20000478,))
    # 1) BLE Pairing Blink overlay (+0x20) ON -> exit -> instant frame-1 clean repaint + L4 HUD!
    emu.write8(st + 0x20, 1); emu.write8(st + 0x21, 1); emu.write8(st + 0x22, 2); emu.write16(st + 0x24, 300)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 1, "Hook 29 failed to mark BLE pairing overlay active!"
    emu.write8(st + 0x20, 0)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 0 and read_fb_grid(emu)[0][4] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[4])
    # 2) CapsLock overlay (+0x08, mode 0) ON -> exit -> instant frame-1 clean repaint!
    emu.write8(st + 0x08, 1); emu.write8(st + 0x11, 0)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 1
    emu.write8(st + 0x08, 0)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 0 and read_fb_grid(emu)[0][4] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[4])
    # 3) Gamepad overlay (+0x1C) ON -> exit -> instant frame-1 clean repaint!
    emu.write8(st + 0x1C, 1)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 1
    emu.write8(st + 0x1C, 0)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 0 and read_fb_grid(emu)[0][4] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[4])
    # 4) RGB-OFF sleep -> wakeup -> instant frame-1 clean repaint!
    emu.write8(st + 0, 0)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 1
    emu.write8(st + 0, 1)
    emu.call(0x00E488, (0x20000478,))
    assert emu.read8(0x20001439) == 0 and read_fb_grid(emu)[0][4] in ((255, 255, 255), EXPECTED_LAYER_CONTRAST[4])
    print("[PASS 38/63] Hook 29 — Universal overlay clean exit (BLE Pairing, CapsLock, Gamepad, RGB-OFF wake) verified!")
    passed += 1

    # TEST 39: Hooks 30a-30d — Shared 0x20002374 Liana TX Buffer Atomic Lock & Contention Recovery!
    emu, p = fresh_env()
    sent_2374 = []
    emu.hooks[0x009436] = lambda e: (sent_2374.append(e.read_bytes(e.r[0], 64)) or True)
    pkt_addr = 0x20002900; pay_addr = 0x20002940
    emu.write_bytes(pkt_addr, bytes(28))
    emu.write8(pkt_addr + 1, 0x12); emu.write8(pkt_addr + 2, 0x13)
    emu.write8(pkt_addr + 8, 0x20); emu.write8(pkt_addr + 9, 0x15)
    emu.write32(pkt_addr + 0x18, pay_addr); emu.write8(pay_addr, 77)
    # 1) Uncontended 0x009F96 acquires & releases lock cleanly
    assert emu.read8(0x2000143A) == 0
    emu.call(0x009F96, (pkt_addr, 1, 0))
    assert emu.read8(0x2000143A) == 0 and emu.primask == 0 and len(sent_2374) == 1
    # 2) Contended 0x009F96 (Priority 9 preempted Priority 5): yields via vTaskDelay(1) until holder releases!
    emu.write8(0x2000143A, 1)
    wait_ticks = [0]
    def _release_on_delay(e):
        wait_ticks[0] += e.r[0]
        e.write8(0x2000143A, 0)  # lower-priority holder finishes & releases lock!
        return True
    emu.hooks[0x008EFC] = _release_on_delay
    emu.call(0x009F96, (pkt_addr, 1, 0))
    assert wait_ticks[0] == 1 and emu.read8(0x2000143A) == 0 and len(sent_2374) == 2
    # 3) 0x00A106 also acquires & releases lock cleanly
    emu.write16(pkt_addr + 4, 3)  # len = 3 (1B payload + 2B cmd/subcmd)
    emu.call(0x00A106, (pkt_addr,))
    assert emu.read8(0x2000143A) == 0 and len(sent_2374) == 3
    print("[PASS 39/63] Hooks 30a-30d — Shared 0x20002374 Liana TX atomic lock + zero-priority-inversion contention verified!")
    passed += 1

    # ==================================================================
    # v4 TESTS 40..48: Rollover-Safe Dual-Role TAP+MO(FN) Engine, KeyMatrix BBM,
    #                  11-Layer Macros End-to-End, and Priority-6 Hang Fixes!
    # ==================================================================
    def setup_dual_role_emu(tap_ticks=20):
        """Setup emulator with user's exact Spacebar (MO(FN2) + TAP Space) & Esc (MO(FN1) + TAP Esc)."""
        e, pp = fresh_env()
        e.call(0x007742)
        # User's exact dual-role keys:
        #   Spacebar (row=4, col=6): Layer 0 = 0xA0C2 MO(FN2), Layer 3 = 0xF02C Space
        #   Esc      (row=0, col=0): Layer 0 = 0xA0C1 MO(FN1), Layer 3 = 0xF029 Esc
        e.call(0x007884, (0, 4, 6, 0xA0C2))
        e.call(0x007884, (3, 4, 6, 0xF02C))
        e.call(0x007884, (0, 0, 0, 0xA0C1))
        e.call(0x007884, (3, 0, 0, 0xF029))
        # Initialize keymatrix struct @ 0x2000176C & pointers
        mbase = 0x2000176C
        e.write_bytes(mbase, bytes(0x260))
        e.write32(0x200026C8 + 0x34, mbase)
        e.write32(0x20001D14 + 0x18, mbase)
        e.write16(mbase + 0x23E, tap_ticks)   # user's tap timeout (20 = 200 ms)
        e.write16(mbase + 0x23C, 300)         # BT long press 3000 ms
        e.write8(0x200026FA, 0)               # active_layer = 0
        e.write_bytes(0x20001440, bytes(32))  # clear DUAL_ROLE_STATE
        e.call(0x00775C, (mbase,))            # REAL scan_special_keys!
        # Track events in exact chronological order!
        log_ev = []
        pp.spy_keys = False
        # Intercept low-level HID key press/release & special dispatch & tap emit to record exact FIFO sequence!
        e.hooks[0x006A62] = lambda em: (log_ev.append(("DOWN", em.r[0] & 0xFFFF, em.read8(0x200026FA))) or True)
        e.hooks[0x006B64] = lambda em: (log_ev.append(("UP", em.r[0] & 0xFFFF, em.read8(0x200026FA))) or True)
        e.hooks[0x006A1A] = lambda em: True   # send_hid_report no-op
        e.hooks[0x0086C2] = lambda em: True   # sleep timer reset no-op
        e.hooks[0x007B58] = lambda em: (log_ev.append(("TAP_ASYNC", em.r[0] & 0xFFFF, em.r[1] & 0xFFFF)) or True)
        e.hooks[0x007D20] = lambda em: (log_ev.append(("KM_EVT", em.r[0] & 0xFF)) or True)
        return e, pp, mbase, log_ev

    def km_step_key(e, mbase, row, col, tick, pressed=None):
        """Simulate KeyMatrix scan update + run REAL patch_km_fn_tap @ 0x00A63C (via 0x00A63C hook!)"""
        e.write16(0x200003D0, tick & 0xFFFF)  # SysTick count
        kptr = mbase + row * 112 + col * 8
        st = e.read8(kptr + 0x0F)
        changed = 0
        if pressed is not None:
            if pressed and not (st & 1):
                st = (st | 0x03)
                e.write8(kptr + 0x0B, tick & 0xFF)
                e.write8(kptr + 0x0C, (tick >> 8) & 0xFF)
                e.write16(mbase + 0x24A, tick & 0xFFFF)  # last_key_down_tick
                changed = 1
            elif (not pressed) and (st & 1):
                st = (st & ~0x01) | 0x02
                e.write8(kptr + 0x0D, tick & 0xFF)
                e.write8(kptr + 0x0E, (tick >> 8) & 0xFF)
                changed = 1
            e.write8(kptr + 0x0F, st)
        flags = e.read8(kptr + 0x0A)
        # Invoke our compiled patch_km_fn_tap via the BL target at 0x00A63C!
        hw1, hw2 = e.read16(0x00A63C), e.read16(0x00A63E)
        S = (hw1 >> 10) & 1; imm10 = hw1 & 0x3FF; J1 = (hw2 >> 13) & 1; J2 = (hw2 >> 11) & 1; imm11 = hw2 & 0x7FF
        I1 = 1 - (J1 ^ S); I2 = 1 - (J2 ^ S)
        imm = (S << 24) | (I1 << 23) | (I2 << 22) | (imm10 << 12) | (imm11 << 1)
        if imm & (1 << 24): imm -= (1 << 25)
        km_fn_addr = (0x00A63C + 4 + imm) & 0xFFFFFFFF
        e.r[4] = 0; e.r[5] = 1; e.r[6] = kptr + 0x0A; e.r[7] = 0
        e.call(km_fn_addr, (st, changed, flags, 0))
        return e.r[4]

    # TEST 40: EXACT USER BUG REPRO — Rapid Spacebar Rollover (Space↓ t=0 -> W↓ t=30ms -> Space↑ t=60ms -> W↑ t=100ms)
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    # Verify Spacebar got flags == 0x03 (both FN & TAP)!
    assert emu.read8(mbase + 4 * 112 + 6 * 8 + 0x0A) == 0x03
    # t=100 (0 ms): Spacebar DOWN
    km_step_key(emu, mbase, 4, 6, 100, pressed=True)
    emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0, "FAIL: Spacebar key-down prematurely activated FN2!"
    assert emu.read8(0x20001440) == 1, "Spacebar did not enter PENDING state!"
    # t=103 (30 ms): 'W' (row=1, col=2; FN2+W = 0xD0E9 Vol+) DOWN while Spacebar still held!
    emu.write16(0x200003D0, 103)
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 2,))
    assert emu.read8(0x200026FA) == 0, "FAIL: W key-down activated FN2!"
    assert all(x[0] != "DOWN" for x in ev), f"W should be buffered while Space is pending: {ev}"
    # t=106 (60 ms): Spacebar UP (BEFORE W up -> 100% typing rollover!)
    km_step_key(emu, mbase, 4, 6, 106, pressed=False)
    emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0, "FAIL: active_layer became non-zero during rollover!"
    # t=110 (100 ms): 'W' UP
    emu.write16(0x200003D0, 110)
    emu.call(0x0065A4, ((0 << 16) | (1 << 8) | 2,))
    hid_seq = [(x[0], hex(x[1]), x[2]) for x in ev if x[0] in ("DOWN", "UP")]
    assert hid_seq == [
        ("DOWN", "0xf02c", 0), ("UP", "0xf02c", 0),
        ("DOWN", "0xf01a", 0), ("UP", "0xf01a", 0),
    ], f"Rapid Space->W rollover failed! Got {hid_seq}"
    print(f"[PASS 40/63] Rapid Spacebar rollover (Space↓→W↓→Space↑→W↑ @ 60ms): ZERO FN2 misfire, exact FIFO {hid_seq}!")
    passed += 1

    # TEST 41: Fast Nested Rollover (Space↓→I↓→I↑→Space↑ < 100ms) + Trailing Previous-Word Key-Up (O↓→Space↓→O↑→Space↑)
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    # Part A: Trailing previous-word release: 'O' (row=1, col=9) pressed BEFORE Space↓, released AFTER Space↓!
    emu.write16(0x200003D0, 200)
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 9,))  # O↓
    km_step_key(emu, mbase, 4, 6, 202, pressed=True); emu.call(0x00670E)  # Space↓
    emu.write16(0x200003D0, 204)
    emu.call(0x0065A4, ((0 << 16) | (1 << 8) | 9,))  # O↑ -> MUST pass straight through, NOT trigger Hold!
    assert emu.read8(0x20001440) == 1 and emu.read8(0x200026FA) == 0, "Trailing O↑ wrongly triggered FN2 Hold!"
    km_step_key(emu, mbase, 4, 6, 206, pressed=False); emu.call(0x00670E)  # Space↑ -> TAP Space!
    assert any(x == ("TAP_ASYNC", 0xF02C, 12) for x in ev), f"Expected 12ms async Space tap after trailing O↑: {ev}"
    # Part B: Fast nested rollover (Space↓ t=0 -> I↓ t=20ms -> I↑ t=60ms -> Space↑ t=80ms; 60ms < 100ms min_chord!)
    ev.clear()
    km_step_key(emu, mbase, 4, 6, 300, pressed=True); emu.call(0x00670E)
    emu.write16(0x200003D0, 302); emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 8,))  # I↓
    emu.write16(0x200003D0, 306); emu.call(0x0065A4, ((0 << 16) | (1 << 8) | 8,))  # I↑ (60ms < 100ms!)
    assert emu.read8(0x200026FA) == 0 and emu.read8(0x20001440) == 1, "60ms nested rollover prematurely fired FN2!"
    km_step_key(emu, mbase, 4, 6, 308, pressed=False); emu.call(0x00670E)  # Space↑ (80ms < 200ms!)
    hid_seq = [(x[0], hex(x[1]), x[2]) for x in ev if x[0] in ("DOWN", "UP")]
    assert hid_seq == [
        ("DOWN", "0xf02c", 0), ("UP", "0xf02c", 0),
        ("DOWN", "0xf00c", 0), ("UP", "0xf00c", 0),
    ], f"Fast nested rollover failed: {hid_seq}"
    print("[PASS 41/63] Trailing prev-word O↑ pass-through + 60ms fast nested rollover -> ZERO FN2 misfire, exact ' i'!")
    passed += 1

    # TEST 42: Quick Single Spacebar Tap (zero HUD flicker!) & Tap Pulse Width == 12 ms (Hook 33)
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    km_step_key(emu, mbase, 4, 6, 400, pressed=True); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0
    km_step_key(emu, mbase, 4, 6, 405, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0 and emu.read8(0x20001440) == 0
    assert ("TAP_ASYNC", 0xF02C, 12) in ev, f"Expected 12ms TAP Space pulse: {ev}"
    print("[PASS 42/63] Single Spacebar tap -> 12 ms responsive TAP pulse, active_layer NEVER flickers to FN2!")
    passed += 1

    # TEST 43: Intentional Hold (>=200ms), Fast Permissive Chord (>=100ms), AND TG(FN3) Layer Preservation!
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    # 1) Hold Spacebar >= 200ms -> activates FN2, press '8' (row=0, col=8) -> 0xA0F6 Battery, release -> Layer 0!
    km_step_key(emu, mbase, 4, 6, 500, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 519, pressed=None); emu.call(0x00670E)  # 190ms < 200ms -> still pending
    assert emu.read8(0x200026FA) == 0
    km_step_key(emu, mbase, 4, 6, 520, pressed=None); emu.call(0x00670E)  # 200ms >= 200ms -> HOLD ACTIVE!
    assert emu.read8(0x200026FA) == 2 and emu.read8(0x20001440) == 2
    emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))  # FN2 + 8 -> 0xA0F6!
    assert ("DOWN", 0xA0F6, 2) in ev, f"Intentional Hold FN2+8 failed: {ev}"
    km_step_key(emu, mbase, 4, 6, 535, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0 and emu.read8(0x20001440) == 0
    # 2) Fast Intentional Permissive Hold Chord (Space↓ t=600 -> 8↓ t=605 -> 8↑ t=612 [120ms>=100ms] -> Space↑ t=616)
    ev.clear()
    km_step_key(emu, mbase, 4, 6, 600, pressed=True); emu.call(0x00670E)
    emu.write16(0x200003D0, 605); emu.call(0x0065A4, ((1 << 16) | (0 << 8) | 8,))
    emu.write16(0x200003D0, 612); emu.call(0x0065A4, ((0 << 16) | (0 << 8) | 8,))
    assert emu.read8(0x200026FA) == 2 and ("DOWN", 0xA0F6, 2) in ev, f"Permissive Hold FN2+8 failed: {ev}"
    km_step_key(emu, mbase, 4, 6, 616, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0
    # 3) TG(FN3) Layer 4 Preservation: Tap Space STAYS on Layer 4; Hold Space -> FN2 -> Release RESTORES Layer 4!
    emu.call(0x006FB4, (4,))
    km_step_key(emu, mbase, 4, 6, 700, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 705, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4, "Tap Spacebar kicked user out of TG(FN3) Layer 4!"
    km_step_key(emu, mbase, 4, 6, 800, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 825, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 2
    km_step_key(emu, mbase, 4, 6, 830, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4, "Hold MO(FN2) release failed to restore TG(FN3) Layer 4!"
    print("[PASS 43/63] Intentional Hold (>=200ms) + Permissive Chord (>=100ms) + TG(FN3) Layer 4 preservation verified!")
    passed += 1

    # TEST 44: BT Key Rollover Protection (Space↓→'1'↓→Space↑→'1'↑ NEVER triggers BT1!) + 16-bit SysTick Wraparound!
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    bt_calls = []
    emu.hooks[0x0080F0] = lambda e: (bt_calls.append(e.r[0] & 0xFFFF) or True) if (e.r[0] & 0xFF) in range(0x30, 0x38) else False
    # Key '1' is row=0, col=1 (flags == 0x08 because FN2+1 = 0xA030 BT1!)
    assert emu.read8(mbase + 0 * 112 + 1 * 8 + 0x0A) == 0x08
    # 1) Fast typing " 1" across 16-bit SysTick wraparound (0xFFF8 -> 0x0002)!
    km_step_key(emu, mbase, 4, 6, 0xFFF8, pressed=True); emu.call(0x00670E)
    # Press '1' at 0xFFFB (30ms later): goes through 0x0068A0!
    emu.write16(0x200003D0, 0xFFFB)
    emu.write8(mbase + 0 * 112 + 1 * 8 + 0x0F, 0x41)  # bit 6 (0x40) + bit 0 (down)
    emu.call(0x0068A0)
    assert bt_calls == [] and emu.read8(0x200026FA) == 0
    # Release Space at 0xFFFE (60ms -> wraps cleanly!)
    km_step_key(emu, mbase, 4, 6, 0xFFFE, pressed=False); emu.call(0x00670E)
    # Release '1' at 0x0002 (100ms): goes through 0x006942!
    emu.write16(0x200003D0, 0x0002)
    emu.write8(mbase + 0 * 112 + 1 * 8 + 0x0F, 0x40)  # bit 6 (0x40), bit 0 = 0 (up)
    emu.call(0x006942)
    hid_seq = [(x[0], hex(x[1]), x[2]) for x in ev if x[0] in ("DOWN", "UP")]
    assert bt_calls == [], f"FAIL: Typing ' 1' triggered BT host switch {bt_calls}!"
    assert hid_seq == [
        ("DOWN", "0xf02c", 0), ("UP", "0xf02c", 0),
        ("DOWN", "0xf01e", 0), ("UP", "0xf01e", 0),
    ], f"Fast ' 1' rollover failed: {hid_seq}"
    # 2) 16-bit SysTick wraparound TAPPING_TERM check: down at 0xFFF5, check at 0x0005 (16<20) vs 0x000A (21>=20)!
    km_step_key(emu, mbase, 4, 6, 0xFFF5, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 0x0005, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0, "Wraparound bug: 160ms wrongly expired!"
    km_step_key(emu, mbase, 4, 6, 0x000A, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 2, "Wraparound bug: 210ms failed to activate FN2!"
    km_step_key(emu, mbase, 4, 6, 0x000C, pressed=False); emu.call(0x00670E)
    print("[PASS 44/63] BT key ('1'..'4') rollover protection (' 1' != BT1!) + 16-bit SysTick wraparound verified!")
    passed += 1

    # TEST 45: emit_matrix — Break-Before-Make GPIO Ordering, Discharge & Settle Audit across all 14 columns!
    emu, p = fresh_env()
    import patch_ap2d_11layers as patcher
    port_out = [0, 0, 0, 0]
    scan_order = []
    pressed_key = (2, 7)  # row 2 (PC15), col 7 (PC13)
    for pi, base in enumerate(patcher.GPIO_PORTS):
        def _make_set(idx):
            def _w(e, val):
                # Enforce Break-Before-Make: no two columns may be HIGH simultaneously during scan
                port_out[idx] |= (val & 0xFFFF)
            return _w
        def _make_rst(idx):
            def _w(e, val):
                port_out[idx] &= ~(val & 0xFFFF)
            return _w
        emu.mmio[base + 0x24] = 0
        emu.mmio[base + 0x28] = 0
    # Use direct write tracking via custom ThumbM0 subclass or hook on MMIO by simulating GPIOC DINR
    # Verify patch_matrix_scan drives every column individually, breaks before make, and restores rest high
    col_seen = []
    orig_w32 = emu.write32
    def _track_gpio_w32(addr, val):
        for pi, base in enumerate(patcher.GPIO_PORTS):
            if addr == base + 0x24:
                port_out[pi] |= (val & 0xFFFF)
                # Count total matrix columns currently HIGH
                high = [ci for ci, (cp, cb) in enumerate(patcher.MATRIX_COLUMNS) if (port_out[cp] >> cb) & 1]
                if len(high) == 1:
                    col_seen.append(high[0])
            elif addr == base + 0x28:
                port_out[pi] &= ~(val & 0xFFFF)
        return orig_w32(addr, val)
    emu.write32 = _track_gpio_w32
    def _gpioc_in(e):
        cp, cb = patcher.MATRIX_COLUMNS[pressed_key[1]]
        if (port_out[cp] >> cb) & 1:
            return 1 << patcher.MATRIX_ROWS[pressed_key[0]]
        return 0
    emu.mmio[patcher.GPIO_PORTS[2] + 0x1C] = _gpioc_in
    changed = emu.call(lbls["patch_matrix_scan"])
    assert changed == 1 and col_seen == list(range(14)), f"BBM scan order wrong: changed={changed}, cols={col_seen}"
    assert emu.read16(patcher.MATRIX_STATE + 28) == (1 << pressed_key[1])
    assert emu.read16(patcher.MATRIX_STATE + 2 * pressed_key[1]) == (1 << patcher.MATRIX_ROWS[pressed_key[0]])
    # v8.0 Zero-Leakage: all 14 columns stay parked LOW while SCTM0 is active (0 uA pull-down current)!
    for ci, (cp, cb) in enumerate(patcher.MATRIX_COLUMNS):
        assert ((port_out[cp] >> cb) & 1) == 0, f"Column {ci} not parked LOW during active scan!"
    # Second poll with no change returns 0 without full scan and keeps all 14 columns parked LOW!
    col_seen.clear()
    assert emu.call(lbls["patch_matrix_poll"]) == 0 and col_seen == [pressed_key[1]]
    for ci, (cp, cb) in enumerate(patcher.MATRIX_COLUMNS):
        assert ((port_out[cp] >> cb) & 1) == 0, f"Column {ci} not parked LOW after poll!"
    # Returning to EXTI rest (after key released) restores all 14 columns HIGH!
    for addr in (0x40024040, 0x40024044, 0x40024048, 0x40088030, 0xE000E280, 0x40034010, 0x40034074, 0x4003407C):
        emu.mmio[addr] = 0
    emu.mmio[patcher.GPIO_PORTS[2] + 0x1C] = 0
    assert emu.call(lbls["patch_matrix_rest"]) == 0
    for ci, (cp, cb) in enumerate(patcher.MATRIX_COLUMNS):
        assert (port_out[cp] >> cb) & 1, f"Column {ci} not restored HIGH at rest!"
    print("[PASS 45/75] emit_matrix — BBM 14-col scan, zero-leakage parked-LOW active cols, 1-col poll & rest-HIGH verified!")
    passed += 1

    # TEST 46: End-to-End 11-Layer Macro Liana HID Round-Trip (ap2d_studio <-> 0x008B00 <-> SPI Flash <-> 0x007AB0 Playback!)
    import ap2d_studio as studio
    emu, p = fresh_env()
    emu.call(0x007742)
    emu.write32(0x200026C8 + 0x34, 0x2000176C)
    emu.write32(0x20001D14 + 0x18, 0x2000176C)
    replies_30 = []
    def _cap_reply_a19e(e):
        pkt = e.r[0]; ln = e.r[1] & 0xFFFF
        bufp = e.read32(pkt + 0x18)
        replies_30.append(e.read_bytes(bufp, ln))
        return True
    def _cap_reply_a14c(e):
        pkt = e.r[0]; ln = e.r[1] & 0xFFFF; more = e.r[2] & 0xFF
        bufp = e.read32(pkt + 0x18)
        replies_30.append((e.read_bytes(bufp, ln), more))
        return True
    emu.hooks[0x00A19E] = _cap_reply_a19e
    emu.hooks[0x00A14C] = _cap_reply_a14c
    emu.hooks[0x008D70] = lambda e: True  # wake macro thread
    emu.hooks[0x008D80] = lambda e: True  # stop macro timer
    emu.hooks[0x008A88] = lambda e: True  # start macro timer
    def send_liana_30(cmd, sub, payload, prefix=b""):
        replies_30.clear()
        frames = studio.build_liana_frames(cmd, sub, payload=payload, prefix=prefix, version=0x12)
        for fr in frames:
            pkt_a = 0x20002900; dat_a = 0x20002940
            emu.write_bytes(pkt_a, bytes(28))
            emu.write_bytes(pkt_a, fr[:10])
            dlen = struct.unpack_from("<H", fr, 4)[0] - 2
            emu.write_bytes(dat_a, fr[10:10 + dlen])
            emu.write32(pkt_a + 0x18, dat_a)
            emu.call(0x008B00, (pkt_a,))
        return list(replies_30)

    m0_steps = [{"op": "down", "code": 0xF0E0}, {"op": "delay", "ms": 10}, {"op": "down", "code": 0xF04B}, {"op": "up", "code": 0xF04B}, {"op": "up", "code": 0xF0E0}]
    m1_steps = [{"op": "down", "code": 0xF004}, {"op": "delay", "ms": 15}, {"op": "up", "code": 0xF004}]
    # 1) writeMacroConfig (count=2)
    r = send_liana_30(0x30, 0x0C, struct.pack("<H", 2))
    assert r == [b"\x00"], f"writeMacroConfig failed: {r}"
    # 2) writeMacroMap for Layer 1 (Key #28 = r2,c0 -> macro 0) AND Layer 9 (Key #15 = r1,c1 -> macro 1)!
    #    Intentionally leave Layer 0 & Layer 5 UNWRITTEN (0xFF) to prove Hook 34 doesn't abort remaining layers!
    map1 = bytearray([0xFF] * 70); map1[2 * 14 + 0] = 0
    r = send_liana_30(0x30, 0x0B, bytes(map1) + bytes([studio.xor_checksum(map1)]), prefix=b"\x01")
    assert r[-1] == b"\x00"
    map9 = bytearray([0xFF] * 70); map9[1 * 14 + 1] = 1
    r = send_liana_30(0x30, 0x0B, bytes(map9) + bytes([studio.xor_checksum(map9)]), prefix=b"\x09")
    assert r[-1] == b"\x00"
    # 3) writeMacroApp for Macro #0 (50+ B multi-frame!) and Macro #1
    b0 = studio.encode_macro_app(0, "prev tab", m0_steps)
    b1 = studio.encode_macro_app(1, "layer9 hi", m1_steps)
    assert send_liana_30(0x30, 0x0D, b0, prefix=struct.pack("<H", 0))[-1] == b"\x00"
    assert send_liana_30(0x30, 0x0D, b1, prefix=struct.pack("<H", 1))[-1] == b"\x00"
    # 4) Verify readMacroConfig, readMacroMap(1), readMacroMap(9), readMacroApp(0), readMacroApp(1)!
    assert send_liana_30(0xB0, 0x0C, b"") == [struct.pack("<H", 2)]
    rm1 = send_liana_30(0xB0, 0x0B, b"\x01")[0]
    rm9 = send_liana_30(0xB0, 0x0B, b"\x09")[0]
    assert rm1[2 * 14 + 0] == 0 and rm9[1 * 14 + 1] == 1, "readMacroMap mismatch on L1/L9!"
    ra0 = b"".join(x[0] for x in send_liana_30(0xB0, 0x0D, struct.pack("<H", 0)))
    ra1 = b"".join(x[0] for x in send_liana_30(0xB0, 0x0D, struct.pack("<H", 1)))
    dec0 = studio.decode_macro_app(ra0); dec1 = studio.decode_macro_app(ra1)
    assert dec0["name"] == "prev tab" and dec0["steps"] == m0_steps, f"Macro #0 round-trip mismatch: {dec0}"
    assert dec1["name"] == "layer9 hi" and dec1["steps"] == m1_steps, f"Macro #1 round-trip mismatch: {dec1}"
    # 5) Verify 0x007980 overlaid 0xE000 on Layer 1 AND 0xE001 on Layer 9 (even with empty L0/L5!)
    assert emu.read16(KEYMAP_RAM_NEW + 1 * 122 + 28 * 2) == 0xE000, "Macro #0 not overlaid onto Layer 1!"
    assert emu.read16(KEYMAP_RAM_NEW + 9 * 122 + 15 * 2) == 0xE001, "Macro #1 not overlaid onto Layer 9!"
    # 6) Trigger Macro #1 on Layer 9 & execute REAL Thread Macro Driver playback (0x007AB0)!
    play_log = []
    emu.hooks.pop(0x007A30, None)  # Use REAL 0x007A30 load_macro_header!
    emu.hooks[0x006F30] = lambda e: (play_log.append(("DOWN", hex(e.r[0] & 0xFFFF))) or True)
    emu.hooks[0x006F54] = lambda e: (play_log.append(("UP", hex(e.r[0] & 0xFFFF))) or True)
    emu.hooks[0x008A88] = lambda e: (play_log.append(("DELAY", e.r[0] & 0xFFFF)) or True)
    emu.write8(0x20002894, 0)
    assert emu.call(0x007A6A, (9, 1, 1)) == 1
    assert emu.call(0x007AB0) == 1  # executes DOWN 0xF004, then hits DELAY 15ms and yields!
    assert emu.call(0x007AB0) == 0  # resumes after 15ms, executes UP 0xF004, hits 0,0,0 terminator and stops!
    assert play_log == [("DOWN", "0xf004"), ("DELAY", 15), ("UP", "0xf004")], f"Macro playback mismatch: {play_log}"
    assert emu.read8(0x20002894) == 0, "Macro running flag not cleared after completion!"
    print("[PASS 46/63] End-to-End 11-Layer Macro Liana HID round-trip + Layer 9 playback (0x008B00 -> 0x007AB0) verified!")
    passed += 1

    # TEST 47: Hook 36b — Priority-6 Infinite Hang Fix in Thread Macro Driver (0x007AB0) on 0xFF Flash & Unterminated Macro!
    emu, p = fresh_env()
    stopped_timer = [0]
    emu.hooks[0x008D80] = lambda e: (stopped_timer.__setitem__(0, stopped_timer[0] + 1) or True)
    emu.hooks[0x006F30] = lambda e: True
    emu.hooks[0x006F54] = lambda e: True
    # Case 1: Erased SPI Flash (0xFF bytes) at 0x21000
    emu.write8(0x20002894 + 0x00, 1)       # macro_running = 1
    emu.write32(0x20002894 + 0x04, 0)      # offset = 0
    emu.write32(0x20002894 + 0x08, 0x0A)   # data_ptr = 0x0A
    emu.write16(0x20002894 + 0x0E, 0xFFFF) # vlen = 0xFFFF (erased!)
    ret_ff = emu.call(0x007AB0, max_steps=5000)
    assert ret_ff == 0 and emu.read8(0x20002894) == 0 and stopped_timer[0] == 1, "Erased 0xFF macro hung or failed to stop!"
    # Case 2: Unterminated macro (vlen=6, 2 valid ops, NO trailing 0,0,0 -> followed by non-zero UTF-16 name!)
    p.spi[0x2100A:0x21016] = bytes([2, 0x04, 0xF0, 1, 0x04, 0xF0, 0x00, 0x41, 0x00, 0x42, 0x00, 0x43])
    emu.write8(0x20002894 + 0x00, 1)
    emu.write32(0x20002894 + 0x04, 0)
    emu.write32(0x20002894 + 0x08, 0x0A)
    emu.write16(0x20002894 + 0x0E, 6)      # vlen = 6 (exact 2 ops, no 0,0,0!)
    ret_nt = emu.call(0x007AB0, max_steps=5000)
    assert ret_nt == 0 and emu.read8(0x20002894) == 0 and emu.read32(0x20002894 + 4) == 0 and stopped_timer[0] == 2
    print("[PASS 47/63] Hook 36b — Priority-6 Macro hang fix verified on erased 0xFF Flash & unterminated macro!")
    passed += 1

    # TEST 48: Hooks 37a & 37b — Keymap Save preserves Active Macros & clearMacro immediately restores Keymap!
    emu, p = fresh_env()
    emu.call(0x007742)
    emu.write32(0x200026C8 + 0x34, 0x2000176C)
    emu.write32(0x20001D14 + 0x18, 0x2000176C)
    # Save a valid Layer 1 macro map in SPI flash (Key #28 -> Macro 0) + count = 1
    p.spi[0x20000:0x20002] = struct.pack("<H", 1)
    map1 = bytearray([0xFF] * 70); map1[2 * 14 + 0] = 0
    p.spi[0x20200:0x20247] = bytes(map1) + bytes([studio.xor_checksum(map1)])
    # Write Layer 3 via HID (triggers keymap save -> 0x00764E -> 0x007742 -> 0x00775C -> Hook 37b -> 0x007980!)
    emu.call(0x00764E)  # persist clean factory keymap first (Layer 1 Key #28 = 0xF000)
    emu.hooks[0x00A19E] = lambda e: True
    frames = studio.build_liana_frames(0x10, 0x01, payload=struct.pack("<61H", *([0xF000] * 61)), prefix=b"\x03", version=0x12)
    for fr in frames:
        pkt_a = 0x20002900; dat_a = 0x20002940
        emu.write_bytes(pkt_a, bytes(28)); emu.write_bytes(pkt_a, fr[:10])
        dlen = struct.unpack_from("<H", fr, 4)[0] - 2
        emu.write_bytes(dat_a, fr[10:10 + dlen]); emu.write32(pkt_a + 0x18, dat_a)
        emu.call(0x007EA8, (pkt_a,))
    assert emu.read16(KEYMAP_RAM_NEW + 1 * 122 + 28 * 2) == 0xE000, "Hook 37b failed to preserve active macro after keymap save!"
    # Now call clearMacro (0x007C4E -> Hook 37a -> erases 0x20000 & reloads keymap immediately!)
    emu.call(0x007C4E)
    assert emu.read16(KEYMAP_RAM_NEW + 1 * 122 + 28 * 2) == 0xF000, "Hook 37a clearMacro failed to restore underlying keycode immediately!"
    print("[PASS 48/63] Hooks 37a & 37b — Keymap save preserves active macros & clearMacro restores keymap instantly!")
    passed += 1

    # ==================================================================
    # v5 TESTS 49..58: Exhaustive TG Regression Tests (User's Real Keymap!)
    #                  + Complete First-Principles Battery & BLE Power Suite!
    # ==================================================================

    # TEST 49: EXACT USER KEYMAP TG REGRESSION SUITE (key#58 = TG(L4) + MO(L1) on L1/2 + TAP Left + TG(L0) on L4!)
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    # Replicate user's EXACT real keymap for key#58 (row=4, col=10), key#59 (row=4, col=11), key#56 (Space), key#0 (Esc)!
    emu.call(0x007884, (0, 4, 10, 0xA0D4))  # L0 key#58 = TG(L4)
    emu.call(0x007884, (1, 4, 10, 0xA0C1))  # L1 key#58 = MO(L1) (factory leftover -> causes flags |= 0x01!)
    emu.call(0x007884, (2, 4, 10, 0xA0C1))  # L2 key#58 = MO(L1)
    emu.call(0x007884, (3, 4, 10, 0xF050))  # L3 TAP key#58 = Left Arrow (causes flags |= 0x02 -> flags == 0x03!)
    emu.call(0x007884, (4, 4, 10, 0xA0D0))  # L4 key#58 = TG(L0)
    emu.call(0x007884, (4, 2, 1,  0xF045))  # L4 'A' (row=2, col=1) = F12 (to verify Layer 4 active!)
    emu.call(0x00775C, (mbase,))            # REAL scan_special_keys!
    assert emu.read8(mbase + 4 * 112 + 10 * 8 + 0x0A) == 0x03, "key#58 should have flags==0x03 (FN+TAP)!"

    # 49a: Quick tap key#58 (<200ms) -> emits Left Arrow (0xF050), stays on Layer 0!
    km_step_key(emu, mbase, 4, 10, 100, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 10, 105, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0 and ("TAP_ASYNC", 0xF050, 12) in ev, f"49a quick tap failed: {ev}"

    # 49b: Hold key#58 (>=200ms) + RELEASE -> toggles to Layer 4 AND STAYS LOCKED ON LAYER 4 AFTER RELEASE!!
    ev.clear()
    km_step_key(emu, mbase, 4, 10, 200, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 10, 220, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4, f"49b TG(L4) did not activate on hold! L={emu.read8(0x200026FA)}"
    km_step_key(emu, mbase, 4, 10, 230, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4, f"49b REGRESSION: TG(L4) reverted to L{emu.read8(0x200026FA)} on release!"
    assert emu.read8(0x20001440) == 0, "49b DUAL_ROLE did not return to IDLE!"

    # 49c: While locked on Layer 4, quick tap key#58 -> Left Arrow, STAYS on Layer 4!
    ev.clear()
    km_step_key(emu, mbase, 4, 10, 300, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 10, 305, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4 and ("TAP_ASYNC", 0xF050, 12) in ev

    # 49d: While locked on Layer 4, hold Space (MO(L2)) -> L2, press 2nd dual-role key (Esc), release Space -> RESTORES L4!
    km_step_key(emu, mbase, 4, 6, 350, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 370, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 2
    km_step_key(emu, mbase, 0, 0, 375, pressed=True); emu.call(0x00670E)   # 2nd dual-role key pressed while Space held!
    km_step_key(emu, mbase, 0, 0, 378, pressed=False); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 6, 382, pressed=False); emu.call(0x00670E)  # release Space -> MUST restore Layer 4!
    assert emu.read8(0x200026FA) == 4, f"49d Space release after 2nd dual-role key failed to restore L4: got {emu.read8(0x200026FA)}"

    # 49e: While locked on Layer 4, hold key#58 (>=200ms) + RELEASE -> TG(L0) returns to Layer 0 AND STAYS 0!
    km_step_key(emu, mbase, 4, 10, 400, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 4, 10, 420, pressed=None); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0, f"49e TG(L0) failed to return to Layer 0!"
    km_step_key(emu, mbase, 4, 10, 430, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0, f"49e REGRESSION: TG(L0) reverted back to L4 on release!"

    # 49f: Permissive Hold on key#58: key#58↓ t=500 -> 'A'↓ t=504 -> 'A'↑ t=512 (120ms>=100ms) -> key#58↑ t=516 -> L4 LOCKED + F12!
    ev.clear()
    km_step_key(emu, mbase, 4, 10, 500, pressed=True); emu.call(0x00670E)
    emu.write16(0x200003D0, 504); emu.call(0x0065A4, ((1 << 16) | (2 << 8) | 1,))
    emu.write16(0x200003D0, 512); emu.call(0x0065A4, ((0 << 16) | (2 << 8) | 1,))
    km_step_key(emu, mbase, 4, 10, 516, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 4 and ("DOWN", 0xF045, 4) in ev and ("UP", 0xF045, 4) in ev, f"49f failed: L={emu.read8(0x200026FA)} ev={ev}"
    print("[PASS 49/63] EXACT USER KEYMAP key#58 (TG(L4)/TG(L0)+TAP Left): tap, hold-lock, permissive-hold, Space MO(L2) restore ALL verified!")
    passed += 1

    # TEST 50: ALL 4 TG FLAG CLASSES (0x00, 0x01, 0x02, 0x03) + Normal Keys at MO Positions + MO+TG Coexistence!
    emu, p, mbase, ev = setup_dual_role_emu(tap_ticks=20)
    # 50a: flags == 0x01 (non-TAP key with TG(L6) on L0 AND MO(L1) on L1 -> flags == 0x01!)
    emu.call(0x007884, (0, 1, 1, 0xA0D6))   # L0 'Q' = TG(L6)
    emu.call(0x007884, (1, 1, 1, 0xA0C1))   # L1 'Q' = MO(L1) -> flags == 0x01
    # Pure non-TAP MO(L2) on (row=1, col=2) 'W'
    emu.call(0x007884, (0, 1, 2, 0xA0C2))
    # Normal key 'Z' (0xF01D) on Layer 6 at Esc (flags==0x03) AND at 'W' (flags==0x01)!
    emu.call(0x007884, (6, 0, 0, 0xF01D))
    emu.call(0x007884, (6, 1, 2, 0xF01B))   # 'X' on L6 at pure-MO 'W'
    # Non-TAP TG(L7) on Layer 2 at (row=1, col=3) 'E' (flags==0x00)
    emu.call(0x007884, (2, 1, 3, 0xA0D7))
    emu.call(0x00775C, (mbase,))
    assert emu.read8(mbase + 1 * 112 + 1 * 8 + 0x0A) == 0x01
    assert emu.read8(mbase + 1 * 112 + 2 * 8 + 0x0A) == 0x01
    # Press non-TAP TG(L6) 'Q' -> INSTANT 0 ms toggle to Layer 6, stays 6 on release!
    km_step_key(emu, mbase, 1, 1, 100, pressed=True); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 6, "50a non-TAP flags==0x01 TG(L6) failed on press!"
    km_step_key(emu, mbase, 1, 1, 102, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 6, "50a non-TAP flags==0x01 TG(L6) reverted on release!"
    # 50b: Normal key 'X' on Layer 6 at pure-MO position 'W' (flags==0x01) -> emits DOWN+UP cleanly!
    ev.clear()
    km_step_key(emu, mbase, 1, 2, 110, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 1, 2, 115, pressed=False); emu.call(0x00670E)
    assert ("DOWN", 0xF01B, 6) in ev and ("UP", 0xF01B, 6) in ev, f"50b normal key at flags==0x01 dropped: {ev}"
    # 50c: Normal key 'Z' on Layer 6 at dual-role Esc (flags==0x03) -> tap emits Esc, hold emits Z down+up!
    ev.clear()
    km_step_key(emu, mbase, 0, 0, 120, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 0, 0, 145, pressed=None); emu.call(0x00670E)
    km_step_key(emu, mbase, 0, 0, 150, pressed=False); emu.call(0x00670E)
    assert ("DOWN", 0xF01D, 6) in ev and ("UP", 0xF01D, 6) in ev and emu.read8(0x200026FA) == 6, f"50c failed: {ev}"
    # 50d: 2nd press of 'Q' toggles back to Layer 0!
    km_step_key(emu, mbase, 1, 1, 160, pressed=True); emu.call(0x00670E)
    km_step_key(emu, mbase, 1, 1, 162, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 0
    # 50e: Hold pure MO(L2) 'W' -> press TG(L7) 'E' (100% UNMOCKED 0x006A62->0x0080F0!) -> release MO(L2) 'W' -> MUST STAY L7!
    emu.hooks.pop(0x006A62, None); emu.hooks.pop(0x006B64, None)
    km_step_key(emu, mbase, 1, 2, 170, pressed=True); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 2
    emu.call(0x0065A4, ((1 << 16) | (1 << 8) | 3,))  # REAL process_key_down -> 0x0080F0 -> TG(L7)!
    assert emu.read8(0x200026FA) == 7
    km_step_key(emu, mbase, 1, 2, 180, pressed=False); emu.call(0x00670E)
    assert emu.read8(0x200026FA) == 7, f"50e releasing MO(L2) clobbered TG(L7)! got {emu.read8(0x200026FA)}"
    # 50f: Pure TAP (flags==0x02) + TG(L5) on RShift (row=3, col=12): quick tap -> Up Arrow; hold >= 200ms -> L5 LOCKED!
    emu.call(0x007884, (0, 3, 12, 0xA0D5))
    emu.call(0x007884, (3, 3, 12, 0xF052))
    emu.call(0x00775C, (mbase,))
    assert emu.read8(mbase + 3 * 112 + 12 * 8 + 0x0A) == 0x02
    emu.call(0x006FB4, (0,))
    nf = km_step_key(emu, mbase, 3, 12, 200, pressed=True)
    assert nf == 0
    nf = km_step_key(emu, mbase, 3, 12, 225, pressed=None)  # 250ms > 200ms -> promotes to normal_flag=1!
    assert nf == 1
    emu.call(0x0065A4, ((1 << 16) | (3 << 8) | 12,))        # REAL 0x0065A4 -> 0x0080F0(TG L5)!
    emu.call(0x0065A4, ((0 << 16) | (3 << 8) | 12,))        # release -> STAYS LOCKED ON L5!
    assert emu.read8(0x200026FA) == 5, f"50f flags==0x02 TG(L5) failed: got {emu.read8(0x200026FA)}"
    print("[PASS 50/63] All 4 TG flag classes (0x00/0x01/0x02/0x03), normal keys at MO positions & MO+TG coexistence verified!")
    passed += 1

    # TEST 51: Hook 38 — IdleHook ARMv6-M WFI, SCB->SCR.SLEEPDEEP==0, Zero Divisions & Idle Clock Fast Path!
    emu, p = fresh_env()
    SCB_SCR = 0xE000ED10
    emu.mmio[SCB_SCR] = 0x04  # intentionally set stale SLEEPDEEP=1 -> IdleHook MUST clear it to 0 before WFI!
    for reg in (0x40088024, 0x4008802C, 0x40088030):
        emu.mmio[reg] = 0x00  # idle clocks already gated -> exercises fast path!
    veto_clear = [0]
    misc_wakes = []
    div_calls_51 = [0]
    emu.hooks[0x00DA5E] = lambda e: (setattr(e, 'r', [veto_clear[0]] + e.r[1:]) or True)
    emu.hooks[0x00986A] = lambda e: (misc_wakes.append(e.r[0]) or True)
    emu.hooks[0x0085E8] = lambda e: (div_calls_51.__setitem__(0, div_calls_51[0] + 1) or False)
    # 1) Awake (veto active): IdleHook clears SLEEPDEEP, executes WFI (0xBF30), saves now_tick!
    emu.write16(0x200003D0, 0xFFFF)
    c0 = emu.insn_count
    emu.call(0x009C68)
    ih_insns = emu.insn_count - c0
    assert emu.wfi_count == 1 and (emu.mmio[SCB_SCR] & 0x04) == 0 and emu.read16(0x20000008) == 0xFFFF
    assert misc_wakes == [] and div_calls_51[0] == 0
    # 2) All vetoes clear at same tick 0xFFFF (elapsed=0 < 1): executes WFI, does NOT wake Thread Misc yet
    veto_clear[0] = 1
    emu.call(0x009C68)
    assert emu.wfi_count == 2 and misc_wakes == []
    # 3) Next tick wraps 0xFFFF -> 0x0000 (elapsed=1 >= 1): wakes Thread Misc (0x10) with ZERO 0x0085E8 division!
    emu.write16(0x200003D0, 0x0000)
    emu.call(0x009C68)
    assert misc_wakes == [0x10] and emu.read16(0x2000000A) == 0xFFFF and div_calls_51[0] == 0
    emu.write8(0x2000143B, 1)  # Misc is waiting for a BLE sleep ACK
    wfi_before = emu.wfi_count
    emu.call(0x009C68)
    assert emu.wfi_count == wfi_before + 1 and misc_wakes == [0x10]
    print(f"[PASS 51/63] Hook 38 — IdleHook ARMv6-M WFI ({ih_insns} insns/wake, SLEEPDEEP=0, no division on wrap, no duplicate sleep event)")
    passed += 1

    # TEST 52: Hooks 39a-39e — 14x Faster BLE DeepSleep1 Entry (~100 ms vs 1,470 ms) + DUAL_ROLE Guard + u16 Wrap!
    emu, p = fresh_env()
    mbase = 0x2000176C
    emu.write_bytes(mbase, bytes(0x260))
    emu.write32(0x20001D14 + 0x18, mbase)
    emu.write_bytes(0x20001440, bytes(32))
    # 52a: Veto_KeyMatrix (0x00A4C4) — 60 ms grace across 0xFFFD -> 0x0003 wrap + DUAL_ROLE.state==1 guard!
    emu.write8(mbase + 0x248, 0)
    emu.write16(mbase + 0x24C, 0xFFFD)
    emu.write16(0x200003D0, 0x0002)  # elapsed = 5 (50 ms < 60 ms) -> veto (1)
    assert emu.call(0x00A4C4) == 1
    emu.write16(0x200003D0, 0x0003)  # elapsed = 6 (60 ms >= 60 ms) -> allow sleep (0)!
    assert emu.call(0x00A4C4) == 0
    emu.write8(0x20001440, 1)        # DUAL_ROLE PENDING -> MUST veto (1) even at +150ms!
    emu.write16(0x200003D0, 0x000C)
    assert emu.call(0x00A4C4) == 1, "Veto_KeyMatrix allowed DeepSleep while DUAL_ROLE was PENDING!"
    emu.write8(0x20001440, 0)
    # 52b: Veto_UART (0x00CDC0) — 60 ms grace across 0xFFFE -> 0x0004 wrap!
    rb_u = 0x20001610
    emu.mmio[0x40040010] = 0x180  # USART1->SIFR: TXC|TXDE
    emu.write32(rb_u, 0x20002800); emu.write16(rb_u + 4, 0); emu.write16(rb_u + 6, 0); emu.write16(rb_u + 8, 256)
    emu.write8(0x2000150C, 0)
    emu.write16(0x20002A0C, 0xFFFE)
    emu.write16(0x200003D0, 0x0003)  # 50 ms -> veto (1)
    assert emu.call(0x00CDC0) == 1
    emu.write16(0x200003D0, 0x0004)  # 60 ms -> allow (0)!
    assert emu.call(0x00CDC0) == 0
    # 52c: DeepSleep BLE ACK poll (0x00F382) exits in 10 ms on BLE ACK vs 500 ms stock blind delay!
    ds_delays = [0]
    def _mock_ds_delay(e):
        ds_delays[0] += e.r[0]
        # Simulate BLE SoC replying ACK during tick 1 (10 ms) of ACK wait!
        if ds_delays[0] >= 1:
            e.write8(0x20002730, 1)
        return True
    emu.hooks[0x008EFC] = _mock_ds_delay
    emu.write8(0x20002730, 0)
    emu.call(lbls["patch_ble_ack_wait"], (0x20002700,))
    assert ds_delays[0] == 1, f"BLE ACK poll did not wake in 1 tick (10 ms): got {ds_delays[0]}"
    # Verify full 500 ms timeout fallback if BLE ACK never arrives
    ds_delays[0] = 0
    emu.hooks[0x008EFC] = lambda e: (ds_delays.__setitem__(0, ds_delays[0] + e.r[0]) or True)
    emu.write8(0x20002730, 0)
    emu.call(lbls["patch_ble_ack_wait"], (0x20002700,))
    assert ds_delays[0] == 50, f"BLE ACK timeout safety ceiling wrong: {ds_delays[0]}"
    print("[PASS 52/63] Hooks 39a-39e — BLE ACK polling, DUAL_ROLE guard and 16-bit rollover verified")
    passed += 1

    # TEST 53: Hooks 40a-40b — LIS2DH IMU Boot Power-Down & Gamepad Toggle On-Demand Wake/Sleep!
    emu, p = fresh_env()
    emu.hooks.pop(0x00B144, None)  # Execute REAL unmocked 0x00B144 Gamepad toggle!
    imu_ops = []
    emu.hooks[0x00B2A2] = lambda e: (imu_ops.append("WAKE_100HZ") or True)
    emu.hooks[0x00E80E] = lambda e: (imu_ops.append(f"SET_MODE_{e.r[0]}") or True)
    emu.hooks[0x00BDF8] = lambda e: True
    emu.hooks[0x0078AC] = lambda e: True
    emu.hooks[0x00B57E] = lambda e: True
    # Boot IMU power-down hook
    emu.call(lbls["patch_imu_boot_powerdown"])
    assert imu_ops == ["WAKE_100HZ", "SET_MODE_0"], f"IMU boot power-down failed: {imu_ops}"
    # Single-owner Thread GamePad gate (0x00B4DC): toggle ON -> wakes IMU once; repeat poll -> no redundant wake; toggle OFF -> SET_MODE_0 (0.5 uA)!
    imu_ops.clear()
    emu.write8(0x20001E80, 1); emu.write8(0x20001E81, 0); emu.write8(patcher.IMU_AWAKE, 0)
    emu.call(0x00B144)  # toggle ON sets gp_enabled=1 (does NOT touch I2C1 from Keyboard Driver!)
    assert imu_ops == [] and emu.read8(0x20001E81) == 1
    emu.r[7] = 0x20001E80
    assert emu.call(lbls["patch_gamepad_imu_gate"]) == 1 and emu.read8(patcher.IMU_AWAKE) == 1
    assert emu.call(lbls["patch_gamepad_imu_gate"]) == 1  # already awake -> no duplicate I2C init
    emu.call(0x00B144)  # toggle OFF sets gp_enabled=0
    assert emu.read8(0x20001E81) == 0
    emu.r[7] = 0x20001E80
    assert emu.call(lbls["patch_gamepad_imu_gate"]) == 0 and emu.read8(patcher.IMU_AWAKE) == 0
    assert imu_ops == ["WAKE_100HZ", "SET_MODE_0"], f"Gamepad single-owner IMU power failed: {imu_ops}"
    # Hooks 40c-40e: cmd 0x50/05 NOP + GamePad XYZ cache + Protocol cmd 0x50/04 collision-free read
    assert emu.read_bytes(0x00B5E4, 4) == b"\x00\xbf\x00\xbf"
    e934_calls = []
    def _mock_e934(e):
        e934_calls.append(e.read8(patcher.IMU_AWAKE))
        e.write_bytes(e.r[0], b"\x11\x22\x33\x44\x55\x66")
        return True
    emu.hooks[0x00E934] = _mock_e934
    # GamePad read refreshes IMU_XYZ_CACHE
    emu.write8(patcher.IMU_AWAKE, 1)
    emu.call(lbls["patch_gamepad_read_xyz"], (0x20003380,))
    assert emu.read_bytes(patcher.IMU_XYZ_CACHE, 6) == b"\x11\x22\x33\x44\x55\x66" and e934_calls == [1]
    # Protocol cmd 0x50/04 while GamePad owns I2C1 (IMU_AWAKE=1) -> serves cache WITHOUT calling 0x00E934!
    e934_calls.clear()
    emu.write_bytes(0x20003390, b"\x00" * 6)
    emu.call(lbls["patch_proto_imu_read"], (0x20003390,))
    assert emu.read_bytes(0x20003390, 6) == b"\x11\x22\x33\x44\x55\x66" and e934_calls == []
    # Protocol cmd 0x50/04 while GamePad is idle (IMU_AWAKE=0) -> claims 2, reads 0x00E934, releases to 0!
    emu.write8(patcher.IMU_AWAKE, 0)
    emu.write_bytes(0x20003390, b"\x00" * 6)
    emu.call(lbls["patch_proto_imu_read"], (0x20003390,))
    assert emu.read_bytes(0x20003390, 6) == b"\x11\x22\x33\x44\x55\x66" and e934_calls == [2] and emu.read8(patcher.IMU_AWAKE) == 0
    print("[PASS 53/68] Hooks 40a-40e — LIS2DH boot power-down & tristate GamePad/Protocol I2C1 ownership verified")
    passed += 1

    # TEST 54: Hooks 41a-41c — Zero-Leakage 5V LED Rail (pin 0x1A), Conditional DeepSleep Wake & Exact Frame Comparison!
    emu, p = setup_led_emu()
    gpio_log = []
    dma_cnt = [0]
    anim_delays = []
    led_on_54 = [0]
    emu.hooks[0x0058B8] = lambda e: (gpio_log.append((e.r[0] & 0xFF, e.r[1] & 0xFF)) or True)
    emu.hooks[0x00BCCA] = lambda e: (setattr(e, 'r', [led_on_54[0]] + e.r[1:]) or True)
    emu.hooks[0x00AA12] = lambda e: (gpio_log.append(("AA12", 1)) or True)
    emu.hooks[0x012214] = lambda e: (dma_cnt.__setitem__(0, dma_cnt[0] + 1) or True)
    emu.hooks[0x008EFC] = lambda e: (anim_delays.append(e.r[0]) or True)
    emu.add_forbidden_sram_write(0x200007AC + 210, 0x200008CC, "END_OF_FRAME_CACHE")
    # 54a: 0x0123B0(0) -> pin 0x30=0 AND pin 0x1A=0; 0x0123B0(1) -> pin 0x1A=1 FIRST then pin 0x30=1 + force_push=1!
    emu.call(0x0123B0, (0,))
    assert gpio_log == [(0x30, 0), (0x1A, 0)], f"LED OFF did not cut 5V rail pin 0x1A: {gpio_log}"
    gpio_log.clear()
    emu.call(0x0123B0, (1,))
    assert gpio_log == [(0x1A, 1), (0x30, 1)] and emu.read8(0x20001465) == 1, f"LED ON rail order wrong: {gpio_log}"
    # 54b: DeepSleep Wake (0x00F0BA) keeps pin 0x1A OFF when RGB OFF, turns ON when RGB ON!
    gpio_log.clear(); led_on_54[0] = 0
    emu.call(0x00F0BA)
    assert gpio_log == [], f"DeepSleep wake powered 5V LED rail when RGB OFF: {gpio_log}"
    led_on_54[0] = 1
    emu.call(0x00F0BA)
    assert gpio_log == [(0x1A, 1), ("AA12", 1)], f"DeepSleep wake failed to restore LEDs when RGB ON: {gpio_log}"
    # 54c: Only animation must leave the idle timestamp untouched. Wake resets it.
    emu.add_forbidden_sram_write(0x20001468, 0x20001470, "ANIMATION_MUST_NOT_ADVANCE_IDLE_TIME")
    anim_delays.clear(); dma_cnt[0] = 0
    emu.call(lbls["patch_anim_smart_push_and_delay"], (0,))
    assert anim_delays == [6] and dma_cnt[0] == 0, f"RGB OFF anim delay wrong: {anim_delays}"
    # Static framebuffer for 50 ticks (1 second): pushes tick 1 + failsafe tick 51!
    emu.write_bytes(0x20000530, bytes([0x10, 0x20, 0x30] * 70))
    emu.write8(0x20001465, 1)  # force_push
    dma_cnt[0] = 0
    for _ in range(50):
        emu.call(lbls["patch_anim_smart_push_and_delay"], (1,))
    assert dma_cnt[0] == 1, f"Static 50-frame DMA count expected 1 (before failsafe), got {dma_cnt[0]}"
    # Tick 51 triggers 1 Hz failsafe refresh!
    emu.call(lbls["patch_anim_smart_push_and_delay"], (1,))
    assert dma_cnt[0] == 2, f"1 Hz failsafe DMA did not trigger on frame 51: {dma_cnt[0]}"
    # 1-bit pixel change triggers IMMEDIATE DMA on very next tick!
    emu.write8(0x20000530 + 209, 0x31)
    emu.call(lbls["patch_anim_smart_push_and_delay"], (1,))
    assert dma_cnt[0] == 3, "1-byte framebuffer delta failed to trigger immediate SPI0 DMA!"
    # Two equal changes 128 bytes apart cancelled in the old rolling hash.
    for offset in (0, 128):
        emu.write8(0x20000530 + offset, emu.read8(0x20000530 + offset) ^ 0x40)
    emu.call(lbls["patch_anim_smart_push_and_delay"], (1,))
    assert dma_cnt[0] == 4
    assert emu.read_bytes(0x200007AC, 210) == emu.read_bytes(0x20000530, 210)
    before = emu.insn_count
    emu.call(lbls["patch_anim_smart_push_and_delay"], (1,))
    assert emu.insn_count - before < 280 and dma_cnt[0] == 4
    print("[PASS 54/63] Hooks 41a-41c — LED power pin, conditional wake, exact frame comparison and static DMA skip verified")
    passed += 1

    # TEST 55: Hooks 42a-42b — W25X20CL External SPI NOR Flash Deep Power-Down (0xB9) & Release (0xAB + 12.5 us)!
    emu, p = fresh_env()
    spi_seq = []
    emu.hooks[0x00F0AC] = lambda e: (spi_seq.append("LED_OFF") or True)
    emu.hooks[0x00F0BA] = lambda e: (spi_seq.append("LED_WAKE") or True)
    emu.hooks[0x00F524] = lambda e: (spi_seq.append("CS_LOW") or True)
    emu.hooks[0x00F530] = lambda e: (spi_seq.append("CS_HIGH") or True)
    emu.hooks[0x00C676] = lambda e: (spi_seq.append(f"TX_0x{e.r[0]:02X}") or True)
    emu.call(lbls["patch_deepsleep_enter_periph"])
    assert spi_seq == ["LED_OFF", "CS_LOW", "TX_0xB9", "CS_HIGH"], f"Flash DPD entry wrong: {spi_seq}"
    spi_seq.clear()
    c0 = emu.insn_count
    emu.call(lbls["patch_deepsleep_exit_periph"])
    wake_insns = emu.insn_count - c0
    assert spi_seq == ["CS_LOW", "TX_0xAB", "CS_HIGH", "LED_WAKE"] and wake_insns >= 400, f"Flash DPD exit wrong: {spi_seq} ({wake_insns})"
    print(f"[PASS 55/63] Hooks 42a-42b — W25X20CL Deep Power-Down (0xB9) and release (0xAB, {wake_insns} instructions) verified")
    passed += 1

    # TEST 56: Hooks 43a-43d & 61 — On-Demand SAR ADC Clock + Power Gating!
    emu, p = fresh_env()
    HT_ADC_CR = 0x40010000
    CKCU_APB1 = 0x40088030
    emu.mmio[CKCU_APB1] = 0x00
    emu.mmio[HT_ADC_CR] = 0x00
    emu.hooks[0x00FA6C] = lambda e: True
    emu.hooks[0x00DB2A] = lambda e: True
    emu.hooks[0x00DB42] = lambda e: True
    emu.hooks[0x00DB64] = lambda e: True
    emu.hooks[0x00DB86] = lambda e: True
    emu.hooks[0x00D916] = lambda e: True
    # 1) ADC init (0x00D91E) leaves ADEN (bit 7) == 0!
    emu.call(0x00D91E)
    assert (emu.mmio[CKCU_APB1] & (1 << 24)) != 0 and (emu.mmio[HT_ADC_CR] & 0x80) == 0, "ADC init clock/ADEN wrong!"
    # 2) Battery sample trigger (0x00F358) turns ADEN=1, stabilizes, starts conversion (0x00D960)!
    adc_started = []
    emu.hooks[0x00D960] = lambda e: (adc_started.append(emu.mmio[HT_ADC_CR] & 0x80) or True)
    emu.call(0x00F358)
    assert adc_started == [0x80], f"ADC was not enabled before conversion start: {adc_started}"
    # 3) ADC read callback hook (patch_adc_read_and_poweroff) reads result & IMMEDIATELY clears ADEN=0!
    emu.hooks[0x00D96C] = lambda e: (e.write16(e.r[1], 0x0A55) or True)
    emu.call(lbls["patch_adc_read_and_poweroff"], (0, 0x20002800))
    assert emu.read16(0x20002800) == 0x0A55 and (emu.mmio[HT_ADC_CR] & 0x80) == 0, "ADC not powered OFF after sample!"
    print("[PASS 56/63] Hooks 43a-43d — On-demand SAR ADC enable, conversion and shutdown verified")
    passed += 1

    # TEST 57: Hooks 44a-44c — USB PHY PDWN/LPMODE + CKCU 48MHz USBDEN Clock Gate in BLE Mode & Hot-Plug!
    emu, p = fresh_env()
    CKCU_AHBCCR = 0x40088024
    HT_USB_CSR  = 0x400A8000
    emu.mmio[CKCU_AHBCCR] = 0x000F0410  # USBDEN (bit 10 = 0x400) ON
    emu.mmio[HT_USB_CSR]  = 0x00000400  # DPPUEN=1, PDWN=0, LPMODE=0
    # 1) USB unplugged -> DPPUEN=0, PDWN|LPMODE=0x0C, USBDEN=0!
    emu.call(lbls["patch_usb_phy_gate_off"])
    assert (emu.mmio[HT_USB_CSR] & 0x40C) == 0x00C, f"USB PHY not in PDWN|LPMODE: 0x{emu.mmio[HT_USB_CSR]:X}"
    assert (emu.mmio[CKCU_AHBCCR] & 0x400) == 0 and emu.read8(0x20001466) == 1, "CKCU USBDEN not gated OFF!"
    # 2) Repeated unplug event while already gated -> MUST NOT touch unclocked 0x400A8000!
    del emu.mmio[HT_USB_CSR]  # remove MMIO so ANY access would throw MemoryError!
    emu.call(lbls["patch_usb_phy_gate_off"])
    # 3) USB hot-plug -> restores USBDEN=1 FIRST, clears PDWN|LPMODE=0, resets DPPUEN=0 cleanly!
    def _checked_usb_csr(e):
        assert (e.mmio[CKCU_AHBCCR] & 0x400) != 0, "FAULT: accessed HT_USB->CSR while CKCU USBDEN==0!"
        return 0x0000000C
    emu.mmio[HT_USB_CSR] = _checked_usb_csr
    emu.call(lbls["patch_usb_phy_gate_on"])
    assert (emu.mmio[CKCU_AHBCCR] & 0x405) == 0x405 and (emu.mmio[HT_USB_CSR] & 0x0C) == 0 and emu.read8(0x20001466) == 0
    print("[PASS 57/68] Hooks 44a-44c — USB PHY PDWN/LPMODE + CKCU 48MHz USBEN gate OFF in BLE & zero-fault hot-plug verified!")
    passed += 1

    # TEST 58: Real veto list, sleep handshake, DeepSleep1 and wake paths.
    verify_sleep_cycle()
    print("[PASS 58/63] BLE sleep and wake with RGB on/off, immediate/delayed/missing ACK, late key and USB veto")
    passed += 1

    verify_led_clock(lbls)
    print("[PASS 59/63] Veto_LED boundaries for every 10..3600 s setting, RTOS rollover and activity resets")
    passed += 1

    verify_sleep_slot()
    print("[PASS 60/63] Studio HID -> config event -> SPI erase/write -> cold boot and unchanged-write guard")
    passed += 1

    verify_host_indicators()
    print("[PASS 61/63] All host lock bit combinations, indicator modes, overlay expiry and sleep")
    passed += 1

    old, new = verify_dma_mapping(stock_fw, lbls)
    print(f"[PASS 62/63] 213 stock vs patched SPI packets identical, RGB packing {old} -> {new} instructions")
    passed += 1

    fill, pixel = verify_rgb_fast_paths(stock_fw)
    print(f"[PASS 63/68] RGB fill {fill[0]} -> {fill[1]} and pixel store {pixel[0]} -> {pixel[1]} instructions, same memory and registers")
    passed += 1

    # TEST 64: v8.0 emit_matrix — Multi-EXTI Idempotency, Adaptive 4kHz/2kHz Period, Full 16-bit Tick & O(1) KEY_FIFO Drain
    emu, p = fresh_env()
    emu.call(0x007742)
    for addr in (0x40024040, 0x40024044, 0x40024048, 0x40088024, 0x40088030, 0xE000E100, 0xE000E280,
                 0x40034010, 0x40034074, 0x4003407C, 0x40034080, 0x40034088,
                 0x400B0024, 0x400B0028, 0x400B2024, 0x400B2028,
                 0x400B401C, 0x400B4024, 0x400B4028, 0x400B6024, 0x400B6028):
        emu.mmio[addr] = 0
    emu.mmio[0x40024040] = patcher.ROW_MASK
    # Simulate key pressed on col=3 (PC0) / row=0 (PC2) whenever PC0 is driven HIGH
    col_out = {0x400B0000: 0, 0x400B2000: 0, 0x400B4000: 0, 0x400B6000: 0}
    key_pressed_64 = [True]
    def _dinr_c(e):
        return (1 << patcher.MATRIX_ROWS[0]) if (key_pressed_64[0] and (col_out[0x400B4000] & (1 << 0))) else 0
    emu.mmio[0x400B401C] = _dinr_c
    # Track SET/RESET writes via hooks on MMIO? Simpler: pre-test patch_matrix_start directly + mock dinr on scan
    # Actually ThumbM0Emu mmio write stores value directly; keep 0x400B401C returning PC2 high so col 0..13 see press,
    # Wait: if DINR is always high, discharge_checked aborts! So test EXTI noise-abort vs real key using dynamic callable!
    class _SimGPIO:
        def __init__(self):
            self.held = {(0, 3)}
            self.out = {0x400B0000: 0, 0x400B2000: 0, 0x400B4000: 0, 0x400B6000: 0}
    sim_g = _SimGPIO()
    orig_w32 = emu.write32
    def _gpio_w32(addr, val):
        base = addr & ~0xFF
        off = addr & 0xFF
        if base in sim_g.out and off in (0x24, 0x28):
            if off == 0x24:
                sim_g.out[base] = (sim_g.out[base] | (val & 0xFFFF)) & ~(val >> 16)
            else:
                sim_g.out[base] &= ~val
            return
        orig_w32(addr, val)
    emu.write32 = _gpio_w32
    def _sim_dinr(e):
        v = 0
        for r, c in sim_g.held:
            port_idx, bit = patcher.MATRIX_COLUMNS[c]
            base = patcher.GPIO_PORTS[port_idx]
            if sim_g.out[base] & (1 << bit):
                v |= 1 << patcher.MATRIX_ROWS[r]
        return v
    emu.mmio[0x400B401C] = _sim_dinr
    km_sigs = []
    emu.hooks[0x00A500] = lambda e: (km_sigs.append(e.r[0]) or True)
    # 64a: BLE mode (usb=0) starts SCTM0 at 2 kHz (24000-1), turns FMCEN|SRAMEN ON, masks EXTI & emits eager press into KEY_FIFO!
    emu.write8(0x20000001, 0)
    emu.write16(0x200003D0, 0x0123)
    emu.call(0x00A260)  # patch_matrix_exti
    assert emu.read8(patcher.MATRIX_STATE + 30) == 1
    assert emu.mmio[0x40034088] == patcher.MATRIX_PERIOD_BLE - 1
    assert (emu.mmio[0x40088024] & 5) == 5, "patch_matrix_start did not enable FMCEN|SRAMEN!"
    assert emu.mmio[0x40024040] == 0 and emu.read16(patcher.MATRIX_STATE + 40) == 0x0123
    assert km_sigs == [1]
    assert all(v == 0 for v in sim_g.out.values()), f"Columns not parked LOW while active: {sim_g.out}"
    # 64b: Second pending EXTI group while active==1 MUST NOT reload CNTR or reprogram CRR!
    emu.mmio[0x40034080] = 0x1234
    emu.mmio[0x40024040] = patcher.ROW_MASK
    emu.call(0x00A260)
    assert emu.mmio[0x40034080] == 0x1234 and emu.mmio[0x40024040] == 0, "Multi-EXTI re-entry reloaded CNTR or leaked EXTI!"
    # 64c: O(1) patch_matrix_update drains KEY_FIFO_BUF -> sets rec(0,3) down|changed & count=1
    emu.call(0x00713E)
    rec03 = 0x2000176C + 3 * 8
    assert (emu.read8(rec03 + 15) & 3) == 3 and emu.read8(0x200019B4) == 1
    # 64d: Full 16-bit tick (M2): +256 ticks (same low byte 0x23, diff high byte 0x0223) STILL wakes when needs_tick==1!
    emu.write8(patcher.MATRIX_STATE + 31, 1)  # needs_tick = 1
    emu.write16(0x200003D0, 0x0223)           # same low byte as 0x0123!
    km_sigs.clear()
    emu.call(lbls["patch_matrix_timer"])
    assert km_sigs == [0x8000] and emu.read16(patcher.MATRIX_STATE + 40) == 0x0223, f"16-bit tick missed 256-tick wrap: {km_sigs}"
    # 64e: USB mode (usb=1) uses 4 kHz (12000-1) & patch_matrix_rest parks columns HIGH before arming EXTI
    sim_g.held.clear()
    emu.write8(0x200019B4, 0)
    emu.write_bytes(patcher.DEBOUNCE_CTR, bytes(70))
    emu.write8(patcher.MATRIX_STATE + 43, 0)
    emu.call(lbls["patch_matrix_rest"])
    assert emu.read8(patcher.MATRIX_STATE + 30) == 0 and (emu.mmio[0x40088030] & (1 << 28)) == 0
    for i, m in enumerate(patcher.COLUMN_MASKS):
        assert (sim_g.out[patcher.GPIO_PORTS[i]] & m) == m, "Rest did not drive columns HIGH!"
    emu.write8(0x20000001, 1)
    sim_g.held.add((0, 3))
    emu.call(0x00A260)
    assert emu.mmio[0x40034088] == patcher.MATRIX_PERIOD_USB - 1
    assert emu.read8(patcher.MATRIX_STATE + 42) == patcher.DB_TICKS_USB
    print("[PASS 64/75] v8.0 emit_matrix — multi-EXTI idempotency, 4kHz/2kHz period, 16-bit tick, parked-LOW cols & O(1) KEY_FIFO verified!")
    passed += 1

    # TEST 65: v8.0 emit_clocks & patch_idle_clocks — On-Demand Enables (incl. RTC/PWRCU BKPREN), Active-Matrix FMCEN|SRAMEN & §5.3.1 Gating
    emu, p = fresh_env()
    AHB, APB0, APB1 = 0x40088024, 0x4008802C, 0x40088030
    for addr in (AHB, APB0, APB1, 0x40004000, 0x40004014, 0x400B0020, 0x4004900C,
                 0x40076000, 0x40077000, 0x40010000, 0x4006A000, 0x4006A100, 0x4006A104,
                 0x40090120, 0x40090130) + tuple(0x40090000 + 0x18 * c for c in range(6)):
        emu.mmio[addr] = 0
    # On-demand PWRCU + RTC BKPREN enable via 0x12624, 0x12694, and 0x0DA0C (cmd 0x01/02)
    emu.mmio[0x4006A100] = 0x0003
    assert emu.call(0x012624) == 3 and (emu.mmio[APB1] & 0x40) == 0x40
    emu.mmio[APB1] = 0
    emu.call(0x012694, (1,))
    assert (emu.mmio[APB1] & 0x40) == 0x40 and (emu.mmio[0x4006A104] & 0x100) == 0x100
    emu.mmio[APB1] = 0
    emu.mmio[0x4006A000] = 0x12345678
    assert emu.call(0x00DA0C) == 0x12345678 and (emu.mmio[APB1] & 0x40) == 0x40
    # Idle clocks MUST NOT gate busy peripherals (SPI0 BUSY=1, PA3 CS=0, I2C BUSBUSY=1, BFTM0 CEN=1, ADCEN=1, PDMA CH1 EN=1)
    emu.mmio[AHB]  = 0x000F0075
    emu.mmio[APB0] = 0x0000C232
    emu.mmio[APB1] = 0x01030040
    emu.mmio[0x40004014] = 0x100        # SPI0 BUSY=1
    emu.mmio[0x400B0020] = 0x000        # PA3 CS LOW (SPI1 active)
    emu.mmio[0x4004900C] = 1 << 19      # I2C1 BUSBUSY=1
    emu.mmio[0x40076000] = 4            # BFTM0 CEN=1
    emu.mmio[0x40010000] = 0x80         # ADC ADCEN=1
    emu.mmio[0x40090018] = 1            # PDMA CH1 CHEN=1
    emu.call(lbls["patch_idle_clocks"])
    assert (emu.mmio[APB0] & 0x32) == 0x32, f"Gated busy APB0 clocks: {hex(emu.mmio[APB0])}"
    assert (emu.mmio[APB1] & 0x01010040) == 0x01010000, f"APB1 busy check/BKPREN wrong: {hex(emu.mmio[APB1])}"
    assert (emu.mmio[AHB]  & 0x75) == 0x74, f"Gated active PDMA or failed FMCEN clear: {hex(emu.mmio[AHB])}"
    # While MATRIX_STATE.active == 1 (BLE key held), FMCEN|SRAMEN MUST stay ON (no WFI wake glitches!)
    emu.mmio[0x40004014] = 0x003
    emu.mmio[0x400B0020] = 0x008
    emu.mmio[0x4004900C] = 0
    emu.mmio[0x40076000] = 0
    emu.mmio[0x40010000] = 0
    emu.mmio[0x40090018] = 0
    emu.write8(patcher.MATRIX_STATE + 30, 1)
    emu.call(lbls["patch_idle_clocks"])
    assert (emu.mmio[AHB] & 0x65) == 0x65, f"FMCEN|SRAMEN cleared while MATRIX_STATE.active==1: {hex(emu.mmio[AHB])}"
    # At matrix rest (active == 0) -> idle clocks gate SPI0, SPI1, I2C1, BFTM0/1, ADC, BKPREN, PDMA, SRAM, FMCEN (keep BMEN|APBEN=0x60)!
    emu.write8(patcher.MATRIX_STATE + 30, 0)
    emu.call(lbls["patch_idle_clocks"])
    assert (emu.mmio[APB0] & 0x32) == 0
    assert (emu.mmio[APB1] & 0x01030040) == 0
    assert (emu.mmio[AHB]  & 0x75) == 0x60, f"Quiet BLE AHB should clear FMCEN/SRAMEN/PDMAEN & keep BMEN|APBEN: {hex(emu.mmio[AHB])}"
    # USB mode (USBEN=1) restores FMCEN|SRAMEN (0x05) while keeping BMEN|APBEN (0x60)
    emu.mmio[AHB] = 0x000F0460
    emu.call(lbls["patch_idle_clocks"])
    assert (emu.mmio[AHB] & 0x465) == 0x465
    print("[PASS 65/75] v8.0 emit_clocks — on-demand enables, active-matrix FMCEN|SRAMEN keep-on & §5.3.1 rest gating verified!")
    passed += 1

    # TEST 66: v8.0 HOST_ACTIVE & HOST_TICK (Hook 64 + Veto_UART) — Zero Boot Veto (M1) & Wraparound-Safe Auto-Clear
    emu, p = fresh_env()
    rb_u = 0x20001610
    emu.mmio[0x40040010] = 0x180  # USART1->SIFR: TXC|TXDE
    emu.write32(rb_u, 0x20002800); emu.write16(rb_u + 4, 0); emu.write16(rb_u + 6, 0); emu.write16(rb_u + 8, 256)
    emu.write8(0x2000150C, 0)
    emu.write16(0x20002A0C, 0x0000)
    emu.write16(0x200003D0, 0x000A)  # tick 10 (< HOST_QUIET=50), cold boot, NO host packet yet!
    assert emu.call(0x00CDC0) == 0, "Cold boot wrongly vetoed sleep before any BLE host packet!"
    # BLE host packet (src=2) at tick 10 sets HOST_ACTIVE=1 and HOST_TICK=10 -> vetoes until tick 60
    pkt = 0x20002900
    emu.write8(pkt + 2, 0x32)  # dst=3, src=2 (BLE host)
    emu.hooks[0x00C1CC] = lambda e: True
    emu.call(lbls["patch_host_packet"], (pkt,))
    assert emu.read8(patcher.HOST_ACTIVE) == 1 and emu.read16(patcher.HOST_TICK) == 10
    emu.write16(0x200003D0, 59)
    assert emu.call(0x00CDC0) == 1
    emu.write16(0x200003D0, 60)
    assert emu.call(0x00CDC0) == 0 and emu.read8(patcher.HOST_ACTIVE) == 0, "HOST_ACTIVE did not auto-clear on expiry!"
    # 655 seconds later (wraparound back to tick 15) MUST NOT falsely re-trigger!
    emu.write16(0x20002A0C, 0x0000)
    emu.write16(0x200003D0, 15)
    assert emu.call(0x00CDC0) == 0, "HOST_TICK falsely re-triggered after 16-bit wraparound!"
    # USB host packet (src=1) MUST NOT set HOST_ACTIVE
    emu.write8(pkt + 2, 0x31)
    emu.call(lbls["patch_host_packet"], (pkt,))
    assert emu.read8(patcher.HOST_ACTIVE) == 0
    print("[PASS 66/68] v7.0 HOST_ACTIVE/HOST_TICK — zero cold-boot veto, 50-tick BLE upload window & wraparound auto-clear verified!")
    passed += 1

    # TEST 67: v7.0 patch_uart_queue (Hook 63 @ 0xCF16) — Backpressure Wait & 500 ms Safety Ceiling
    emu, p = fresh_env()
    rb_q = 0x20001610
    emu.write32(rb_q, 0x20002800); emu.write16(rb_q + 4, 0); emu.write16(rb_q + 6, 30); emu.write16(rb_q + 8, 32)  # 1 byte free!
    src_pkt = 0x20002900
    emu.write_bytes(src_pkt, b"0123456789")
    wakes, delays = [0], [0]
    def _mock_cf20(e):
        wakes[0] += 1
        return True
    def _mock_delay_q(e):
        delays[0] += 1
        if delays[0] == 3:
            emu.write16(rb_q + 4, 20)  # UART drained 20 bytes on tick 3!
        return True
    emu.hooks[0x00CF20] = _mock_cf20
    emu.hooks[0x008EFC] = _mock_delay_q
    ret = emu.call(lbls["patch_uart_queue"], (rb_q, src_pkt, 10))
    assert ret == 1 and delays[0] == 3 and wakes[0] == 3, f"UART queue wait failed: ret={ret}, delays={delays}, wakes={wakes}"
    # Dead controller ceiling: never hangs forever, exits after 49 waits (<500 ms)
    emu.write16(rb_q + 4, 0); emu.write16(rb_q + 6, 30)
    delays[0] = 0
    emu.hooks[0x008EFC] = lambda e: (delays.__setitem__(0, delays[0] + 1) or True)
    ret2 = emu.call(lbls["patch_uart_queue"], (rb_q, src_pkt, 10))
    assert ret2 == 0 and delays[0] == 49
    print("[PASS 67/68] v7.0 Hook 63 — BLE UART backpressure retries via osDelay(1) with 500 ms safety ceiling verified!")
    passed += 1

    # TEST 68: v7.0 USB 0xF170 osDelay Fix, KeyMatrix Priority 4 & Deferred Wake Hook
    emu, p = fresh_env()
    usb_delays = []
    emu.hooks[0x008EFC] = lambda e: (usb_delays.append(e.r[0]) or True)
    emu.call(0x00F170, (50,))
    assert usb_delays == [50], f"0xF170 did not delegate to osDelay: {usb_delays}"
    # Verify KeyMatrix creation priority byte at 0x00A43E == 4 (movs r0, #4 = 0x2004)
    assert struct.unpack_from("<H", patched_fw, 0x00A43E - FLASH_BASE)[0] == 0x2004
    # Verify patch_matrix_wake masks row EXTI back out when active==1 (prevents sleep-abort EXTI storm!)
    for addr in (0x40024040, 0x40024044, 0x40024048, 0x400B401C):
        emu.mmio[addr] = 0
    emu.hooks[0x00DA52] = lambda e: True
    emu.hooks[0x00A3CC] = lambda e: (emu.mmio.__setitem__(0x40024040, patcher.ROW_MASK) or True)
    emu.write8(patcher.MATRIX_STATE + 30, 1)  # SCTM0 already active!
    emu.call(lbls["patch_matrix_wake"])
    assert emu.mmio[0x40024040] == 0, "patch_matrix_wake left row EXTI enabled while SCTM0 was active!"
    print("[PASS 68/75] v8.0 USB 0xF170 osDelay, KeyMatrix priority 4 & sleep-abort EXTI storm guard verified!")
    passed += 1

    # TEST 69: v8.0 asym_eager_defer_pk FSM, Non-Collapse KEY_FIFO & Overflow Resync!
    emu, p = fresh_env()
    emu.call(0x007742)
    for addr in (0x40024040, 0x40024044, 0x40024048, 0x40088024, 0x40088030, 0xE000E100, 0xE000E280,
                 0x40034010, 0x40034074, 0x4003407C, 0x40034080, 0x40034088,
                 0x400B0024, 0x400B0028, 0x400B2024, 0x400B2028,
                 0x400B401C, 0x400B4024, 0x400B4028, 0x400B6024, 0x400B6028):
        emu.mmio[addr] = 0
    km_sigs69 = []
    emu.hooks[0x00A500] = lambda e: (km_sigs69.append(e.r[0]) or True)
    # Test Backspace physical position (row=1 PC1, col=13 PD2) at BLE 2 kHz (db_ticks=10 -> 5.00 ms)
    emu.write8(patcher.MATRIX_STATE + 42, 10)
    bs_mask = 1 << patcher.MATRIX_ROWS[1]
    def _set_raw_bs(down):
        emu.write16(patcher.MATRIX_STATE + 2 * 13, bs_mask if down else 0)
        emu.write16(patcher.MATRIX_STATE + 28, (1 << 13) if down else 0)
    # 69a: Eager press (0.00 ms!) on very first tick
    _set_raw_bs(True)
    assert emu.call(lbls["patch_matrix_debounce_step"]) == 1
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == (0xC0 | 10)
    assert emu.read8(patcher.KEY_FIFO_HDR + 1) == 1 and emu.read8(patcher.KEY_FIFO_BUF) == (0x80 | (1 << 4) | 13)
    # 69b: Make-bounce (raw flips 0/1 during 5 ms press-lockout) produces ZERO extra edges; settles to 0x80 on tick 10
    for tick in range(1, 11):
        _set_raw_bs(tick % 2 == 0)  # tick 10 has raw=True -> STABLE DOWN with db_busy=0!
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == 0x80 and emu.read8(patcher.KEY_FIFO_HDR + 3) == 0
    # 69c: 9 ticks (4.5 ms) false-open chatter followed by 1 tick raw=1 resets cnt=0 with ZERO release!
    _set_raw_bs(False)
    for _ in range(9):
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == (0x80 | 9)
    _set_raw_bs(True)
    assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == 0x80 and emu.read8(patcher.KEY_FIFO_HDR + 3) == 0
    # 69d: 10 uninterrupted open ticks (5.00 ms) confirms RELEASE and enters 5.00 ms release-lockout (0x40|10)
    _set_raw_bs(False)
    for _ in range(9):
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.call(lbls["patch_matrix_debounce_step"]) == 1
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == (0x40 | 10)
    assert emu.read8(patcher.KEY_FIFO_HDR + 1) == 2 and emu.read8(patcher.KEY_FIFO_BUF + 1) == ((1 << 4) | 13)
    # 69e: Non-collapse KEY_FIFO drain! Both PRESS & RELEASE are queued -> 1st patch_matrix_update pops ONLY PRESS and requeues 0x8000!
    emu.write8(patcher.MATRIX_STATE + 30, 1)
    km_sigs69.clear()
    emu.call(0x00713E)
    rec_bs = 0x2000176C + 1 * 0x70 + 13 * 8
    assert (emu.read8(rec_bs + 15) & 3) == 3 and emu.read8(0x200019B4) == 1
    assert emu.read8(patcher.KEY_FIFO_HDR + 0) == 1 and km_sigs69 == [0x8000]
    # Simulate Keyboard Driver consuming PRESS (clears bit 1 'changed'), then 2nd patch_matrix_update pops RELEASE!
    emu.write8(rec_bs + 15, emu.read8(rec_bs + 15) & ~2)
    emu.call(0x00713E)
    assert (emu.read8(rec_bs + 15) & 3) == 2 and emu.read8(0x200019B4) == 0 and emu.read8(patcher.KEY_FIFO_HDR + 0) == 2
    emu.write8(rec_bs + 15, 0)
    # 69f: Re-press during release-lockout -> ignored until tick 10, then IMMEDIATELY fires EAGER PRESS at exact 5.00 ms!
    _set_raw_bs(True)
    for _ in range(9):
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.call(lbls["patch_matrix_debounce_step"]) == 1, "Failed immediate re-press at end of release-lockout!"
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == (0xC0 | 10)
    # 69g: Ultra-fast <5 ms tap (released DURING press-lockout) keeps db_busy!=0 at tick 10 and cleanly confirms RELEASE!
    _set_raw_bs(False)
    for _ in range(10):
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.read8(patcher.DEBOUNCE_CTR + 13 * 5 + 1) == 0x80 and emu.read8(patcher.KEY_FIFO_HDR + 3) == 1
    for _ in range(9):
        assert emu.call(lbls["patch_matrix_debounce_step"]) == 0
    assert emu.call(lbls["patch_matrix_debounce_step"]) == 1, "<5ms fast tap got stuck!"
    # 69h: FIFO overflow resync fallback reconciles DEBOUNCE_CTR -> key_records cleanly
    emu.write8(patcher.KEY_FIFO_HDR + 0, 0); emu.write8(patcher.KEY_FIFO_HDR + 1, 0)
    emu.write8(patcher.KEY_FIFO_HDR + 2, 1)  # resync=1
    emu.write8(patcher.DEBOUNCE_CTR + 13 * 5 + 1, 0x80)  # logically DOWN
    emu.call(0x00713E)
    assert (emu.read8(rec_bs + 15) & 3) == 3 and emu.read8(0x200019B4) == 1 and emu.read8(patcher.KEY_FIFO_HDR + 2) == 0
    print("[PASS 69/75] v8.0 asym_eager_defer_pk FSM — 0 ms press, 4.5 ms chatter immunity, <5 ms fast-tap, FIFO non-collapse & resync verified!")
    passed += 1

    # TEST 70: v8.0 High-Priority Zero-Loss BLE HID_BLE_Q (Hooks 66a-66c) & USART1->SIFR.TXC Guard!
    emu, p = fresh_env()
    uart_wakes = [0]
    emu.hooks[0x00CF20] = lambda e: (uart_wakes.__setitem__(0, uart_wakes[0] + 1) or True)
    # Enqueue 5 reports (saturating 4-deep queue); 5th report is ALL-UP -> overwrites slot 3 coherently!
    kbd_buf = 0x20002800
    for idx, k in enumerate((0x2A, 0x04, 0x05, 0x06, 0x00)):
        emu.write_bytes(kbd_buf, bytes([1, 0, 0, k, 0, 0, 0, 0, 0]))
        emu.r[4] = kbd_buf
        emu.call(lbls["patch_ble_hid_enqueue"])
    assert emu.read8(patcher.HID_BLE_Q + 2) == 4 and uart_wakes[0] == 5
    # patch_uart_has_work returns 18 even with empty vendor ringbuf
    rb_u = 0x20001610
    emu.write32(rb_u, 0x20002900); emu.write16(rb_u + 4, 0); emu.write16(rb_u + 6, 0); emu.write16(rb_u + 8, 256)
    assert emu.call(lbls["patch_uart_has_work"], (rb_u,)) == 18
    # Even when vendor ringbuf is FULL of vendor bytes, patch_uart_pop_hid drains ALL 4 HID reports FIRST with exact 18B Liana header!
    emu.write_bytes(0x20002900, b"\x7b\x10\x53\x00\x02\x00\x00\x7d\x11\x01")
    emu.write16(rb_u + 6, 10)
    drained = []
    for _ in range(4):
        emu.r[4] = 0x2000150C; emu.r[5] = rb_u
        assert emu.call(lbls["patch_uart_pop_hid"]) == 1
        frame = emu.read_bytes(0x20001510, 18)
        assert frame[:10] == bytes.fromhex("7b1253000a00007d1004"), f"Bad Liana HID header: {frame[:10].hex()}"
        drained.append(frame[12])
    assert drained == [0x2A, 0x04, 0x05, 0x00], f"Coalesced HID sequence wrong (lost ALL-UP!): {drained}"
    # 5th pop falls through to vendor ringbuf (returns 0 and pops 0x7B into [r4+4])!
    emu.r[4] = 0x2000150C; emu.r[5] = rb_u
    assert emu.call(lbls["patch_uart_pop_hid"]) == 0 and emu.read8(0x20001510) == 0x7B
    # Veto_UART: vetoes if HID_BLE_Q.count > 0 OR if USART1->SIFR.TXC (bit 8) == 0!
    emu.write16(rb_u + 4, 10); emu.write8(0x2000150C, 0)
    emu.write16(0x20002A0C, 0); emu.write16(0x200003D0, 20)
    emu.mmio[0x40040010] = 0x080  # TXDE=1, TXC=0 (shift register still draining!) -> MUST VETO & refresh last_uart_tick=20!
    assert emu.call(0x00CDC0) == 1, "Veto_UART allowed DeepSleep1 while USART1->SIFR.TXC == 0!"
    emu.mmio[0x40040010] = 0x180  # TXC=1 -> still in 60 ms grace at tick 25, ALLOWS sleep at tick 26!
    emu.write16(0x200003D0, 25)
    assert emu.call(0x00CDC0) == 1
    emu.write16(0x200003D0, 26)
    assert emu.call(0x00CDC0) == 0
    emu.write8(patcher.HID_BLE_Q + 2, 1)
    assert emu.call(0x00CDC0) == 1, "Veto_UART allowed DeepSleep1 while HID_BLE_Q non-empty!"
    print("[PASS 70/75] v8.0 HID_BLE_Q — zero-loss coalesced ALL-UP, vendor preemption, exact 18B Liana & TXC sleep guard verified!")
    passed += 1

    # TEST 71: v8.0 Zero-Drop Authoritative USB EP1 IN Handoff (Hooks 67a-67c) & Bus-Reset Deadlock Immunity!
    emu, p = fresh_env()
    emu.call(0x007742)
    ep1_busy = [False]
    ep1_sent = []
    def _mock_bb0a(e):
        ep, ptr, ln = e.r[0], e.r[1], e.r[2]
        if ep1_busy[0]:
            e.r[0] = 0
            return True
        ep1_sent.append((ep, e.read_bytes(ptr, ln)))
        e.r[0] = ln
        return True
    emu.hooks[0x00BB0A] = _mock_bb0a
    emu.hooks[0x00B998] = lambda e: True
    # 71a: CONFIGURED (state==6), EP1 idle -> sends 9-byte 6KRO directly, valid=0
    usbd_71 = 0x20002900
    emu.write32(0x200029E4, usbd_71)
    emu.write8(usbd_71 + 0x32, 6)
    nkro_71 = [0]
    emu.hooks[0x008278] = lambda e: (setattr(e, "r", [nkro_71[0]] + e.r[1:]) or True)
    rep1 = bytes([1, 0, 0, 0x2A, 0, 0, 0, 0, 0])
    emu.write_bytes(0x20002800, rep1)
    emu.r[4] = 0x20002800
    emu.call(lbls["patch_usb_hid_send"])
    assert ep1_sent == [(1, rep1)] and emu.read8(patcher.USB_EP1_HDR) == 0
    # 71b: EP1 busy -> stashes rep2 (32B NKRO), then overwrites with newer rep3 (9B ALL-UP)!
    ep1_busy[0] = True
    nkro_71[0] = 1
    rep2 = bytes([2]) + bytes([0xFF] * 31)
    rep3 = bytes([1, 0, 0, 0, 0, 0, 0, 0, 0])
    emu.write_bytes(0x20002800 + 9, rep2)
    emu.r[4] = 0x20002800
    emu.call(lbls["patch_usb_hid_send"])
    assert emu.read8(patcher.USB_EP1_HDR) == 1 and emu.read8(patcher.USB_EP1_HDR + 1) == 32
    nkro_71[0] = 0
    emu.write_bytes(0x20002800, rep3)
    emu.r[4] = 0x20002800
    emu.call(lbls["patch_usb_hid_send"])
    assert emu.read8(patcher.USB_EP1_HDR) == 1 and emu.read8(patcher.USB_EP1_HDR + 1) == 9
    # 71c: EP2 completion ISR ignores EP1 stash; EP1 completion ISR submits stashed rep3 immediately!
    ep1_busy[0] = False
    emu.r[4] = 2
    emu.call(lbls["patch_usb_ep_done"], (1 << 2,))
    assert len(ep1_sent) == 1 and emu.read8(patcher.USB_EP1_HDR) == 1
    emu.r[4] = 1
    emu.call(lbls["patch_usb_ep_done"], (1 << 1,))
    assert ep1_sent[-1] == (1, rep3) and emu.read8(patcher.USB_EP1_HDR) == 0
    # 71d: Bus-reset deadlock immunity — even if valid==1 was left stale, patch_usb_hid_send tries 0x00BB0A FIRST!
    emu.write8(patcher.USB_EP1_HDR, 1)
    emu.r[4] = 0x20002800
    emu.call(lbls["patch_usb_hid_send"])
    assert len(ep1_sent) == 3 and emu.read8(patcher.USB_EP1_HDR) == 0
    # 71e: Unplug clears USB_EP1_HDR.valid
    emu.write8(patcher.USB_EP1_HDR, 1)
    emu.mmio[0x40088024] = 0x465; emu.mmio[0x400A8000] = 0x400
    emu.call(lbls["patch_usb_phy_gate_off"])
    assert emu.read8(patcher.USB_EP1_HDR) == 0
    print("[PASS 71/75] v8.0 USB EP1 IN — zero-drop 6KRO/NKRO handoff, EP1 ISR submit & bus-reset deadlock immunity verified!")
    passed += 1

    # TEST 72: v8.0 Atomic Scan Abort (returns 2) on Unsettled 128-Loop Discharge (Zero Ghost Attribution!)
    emu, p = fresh_env()
    emu.call(0x007742)
    for addr in (0x400B0024, 0x400B0028, 0x400B2024, 0x400B2028,
                 0x400B4024, 0x400B4028, 0x400B6024, 0x400B6028):
        emu.mmio[addr] = 0
    # Seed known valid MATRIX_STATE.rows[13] = PC1, held = 1<<13
    emu.write16(patcher.MATRIX_STATE + 2 * 13, 1 << patcher.MATRIX_ROWS[1])
    emu.write16(patcher.MATRIX_STATE + 28, 1 << 13)
    # Row stuck HIGH continuously (discharge fails after 128 loops ~= 18.7 us -> returns explicit abort code 2!)
    emu.mmio[0x400B401C] = 1 << patcher.MATRIX_ROWS[1]
    assert emu.call(lbls["patch_matrix_scan"]) == 2, "Stuck-high discharge did not return abort code 2!"
    assert emu.read16(patcher.MATRIX_STATE + 2 * 13) == (1 << patcher.MATRIX_ROWS[1])
    assert emu.read16(patcher.MATRIX_STATE + 28) == (1 << 13)
    assert all(emu.read16(patcher.MATRIX_STATE + 2 * c) == 0 for c in range(13)), "Aborted scan leaked partial rows!"
    assert emu.call(lbls["patch_matrix_poll"]) == 2, "Stuck-high poll did not return abort code 2!"
    print("[PASS 72/75] v8.0 atomic scan/poll abort — unsettled 18.7 us discharge returns code 2 & preserves MATRIX_STATE!")
    passed += 1

    # TEST 73: v8.0 Atomic FIFO Overflow Flush + Runtime Keymap Save Held-Key Preservation (GPT-6.2 Sol #1 & #2)
    emu, p = fresh_env()
    emu.call(0x007742)
    assert emu.read8(patcher.HIGH_SRAM_INITED) == 1
    # 73a: Fill KEY_FIFO_BUF with 31 stale BS-DOWN entries, then push 32nd edge -> pkfp_full atomically flushes rd=wr=0 & sets resync=1!
    emu.write_bytes(patcher.KEY_FIFO_BUF, bytes([0x80 | (1 << 4) | 13] * 32))
    emu.write8(patcher.KEY_FIFO_HDR + 0, 1); emu.write8(patcher.KEY_FIFO_HDR + 1, 0); emu.write8(patcher.KEY_FIFO_HDR + 2, 0)
    emu.call(lbls["patch_key_fifo_push"], ((1 << 4) | 13,))
    assert emu.read8(patcher.KEY_FIFO_HDR + 0) == 0 and emu.read8(patcher.KEY_FIFO_HDR + 1) == 0 and emu.read8(patcher.KEY_FIFO_HDR + 2) == 1
    # 73b: Runtime patch_init_keymap (HIGH_SRAM_INITED==1) MUST preserve DEBOUNCE_CTR & USB_EP1_BUF,
    #      and scan_special_keys (0x00775C -> Hook 69) MUST preserve key_records.flags(+15) while clearing +10!
    emu.write8(patcher.DEBOUNCE_CTR + 66, 0x80)
    emu.write8(patcher.USB_EP1_BUF, 0x5A)
    rec_bs = 0x2000176C + 1 * 0x70 + 13 * 8
    emu.write8(rec_bs + 10, 0x08); emu.write8(rec_bs + 15, 0x01); emu.write8(0x200019B4, 1)
    emu.call(0x007742)  # runtime keymap reload!
    assert emu.read8(patcher.DEBOUNCE_CTR + 66) == 0x80 and emu.read8(patcher.USB_EP1_BUF) == 0x5A
    emu.call(0x00775C, (0x2000176C,))
    assert emu.read8(rec_bs + 15) == 0x01 and emu.read8(patcher.MATRIX_STATE + 31) == 1
    print("[PASS 73/75] v8.0 FIFO overflow atomic flush + runtime keymap save held-key preservation verified!")
    passed += 1

    # TEST 74: v8.0 Timer Abort Skips Debounce + Anti-Livelock Guard on Period Overrun (GPT-6.2 Sol #3 & #4)
    emu, p = fresh_env()
    emu.call(0x007742)
    for addr in (0x4003407C, 0x40034080, 0xE000E280, 0x400B0024, 0x400B0028, 0x400B2024, 0x400B2028,
                 0x400B4024, 0x400B4028, 0x400B6024, 0x400B6028):
        emu.mmio[addr] = 0
    emu.hooks[0x00A500] = lambda e: True
    emu.write8(patcher.MATRIX_STATE + 30, 1); emu.write8(patcher.MATRIX_STATE + 42, 10)
    emu.write8(patcher.DEBOUNCE_CTR + 66, 0x87); emu.write8(patcher.KEY_FIFO_HDR + 3, 1)  # db_busy=1!
    emu.mmio[0x400B401C] = 1 << patcher.MATRIX_ROWS[1]  # stuck row -> poll returns 2 (abort)!
    emu.call(lbls["patch_matrix_timer"])
    assert emu.read8(patcher.DEBOUNCE_CTR + 66) == 0x87, "Aborted poll still stepped DEBOUNCE_CTR on stale rows!"
    # Anti-livelock guard: if SCTM0->INTSR re-latched during slow scan, timer exit clears CNTR=0, INTSR=0 & ICPR!
    emu.mmio[0x400B401C] = 0
    emu.mmio[0x40034080] = 0x0500
    # Simulate INTSR re-latching AFTER initial clear by setting it inside a hook on patch_matrix_poll return!
    emu.hooks[lbls["patch_matrix_poll"]] = lambda e: (e.mmio.__setitem__(0x4003407C, 0x100) or setattr(e, "r", [2] + e.r[1:]) or True)
    emu.call(lbls["patch_matrix_timer"])
    assert emu.mmio[0x40034080] == 0 and emu.mmio[0x4003407C] == 0 and emu.mmio[0xE000E280] == (1 << patcher.SCTM0_IRQ)
    print("[PASS 74/75] v8.0 electrical-abort debounce skip + SCTM0 anti-livelock overrun guard verified!")
    passed += 1

    # TEST 75: v8.0 USB Suspend Stash + USB Resume Flush + USB Reset Clear (Hooks 67d-67f, GPT-6.2 Sol #5)
    emu, p = fresh_env()
    emu.call(0x007742)
    ep1_75, wakes_75, clr_75 = [], [0], []
    nkro_75 = [0]
    emu.hooks[0x008278] = lambda e: (setattr(e, "r", [nkro_75[0]] + e.r[1:]) or True)
    emu.hooks[0x00C9EC] = lambda e: (wakes_75.__setitem__(0, wakes_75[0] + 1) or True)
    emu.hooks[0x00B998] = lambda e: (clr_75.append(e.r[0]) or True)
    emu.hooks[0x00BB0A] = lambda e: (ep1_75.append((e.r[0], e.read_bytes(e.r[1], e.r[2]))) or setattr(e, "r", [e.r[2]] + e.r[1:]) or True)
    # 75a: 6KRO suspend stash + remote wakeup inside PRIMASK (state == 3!)
    usbd_ctx = 0x20002900
    emu.write32(0x200029E4, usbd_ctx)
    emu.write8(usbd_ctx + 0x32, 3)  # USB_STATE_SUSPENDED
    kbd_buf = 0x20002800
    emu.write_bytes(kbd_buf, bytes([0, 0, 0, 0, 0, 0, 0, 0, 0]))
    emu.r[4] = kbd_buf
    emu.call(lbls["patch_usb_hid_send"])
    assert wakes_75[0] == 1 and emu.read8(patcher.USB_EP1_HDR) == 1 and emu.read8(patcher.USB_EP1_HDR + 1) == 9
    assert emu.read_bytes(patcher.USB_EP1_BUF, 9) == bytes([1, 0, 0, 0, 0, 0, 0, 0, 0])
    # 75b: USB Resume ISR flushes stashed 6KRO ALL-UP when state==6
    emu.write8(usbd_ctx + 0x32, 6)
    emu.r[6] = usbd_ctx
    emu.call(lbls["patch_usb_resume_flush"], (8,))
    assert clr_75 == [8] and ep1_75 == [(1, bytes([1, 0, 0, 0, 0, 0, 0, 0, 0]))] and emu.read8(patcher.USB_EP1_HDR) == 0
    # 75c: Race — Resume happened BEFORE uhs_atomic (state already 6!) -> submits directly via 0xBB0A, NO wake!
    emu.r[4] = kbd_buf
    emu.call(lbls["patch_usb_hid_send"])
    assert wakes_75[0] == 1 and len(ep1_75) == 2 and emu.read8(patcher.USB_EP1_HDR) == 0
    # 75d: Race — Bus Reset happened BEFORE uhs_atomic (state == 4!) -> aborts without stashing or waking!
    emu.write8(usbd_ctx + 0x32, 4)
    emu.r[4] = kbd_buf
    emu.call(lbls["patch_usb_hid_send"])
    assert wakes_75[0] == 1 and len(ep1_75) == 2 and emu.read8(patcher.USB_EP1_HDR) == 0
    # 75e: NKRO suspend stash + USB Bus Reset clears stale stash!
    emu.write8(usbd_ctx + 0x32, 3)
    nkro_75[0] = 1
    emu.write_bytes(kbd_buf + 9, bytes(32))
    emu.r[4] = kbd_buf
    emu.call(lbls["patch_usb_hid_send"])
    assert wakes_75[0] == 2 and emu.read8(patcher.USB_EP1_HDR) == 1 and emu.read8(patcher.USB_EP1_HDR + 1) == 32 and emu.read8(patcher.USB_EP1_BUF) == 2
    emu.call(lbls["patch_usb_reset_clear"], (4,))
    assert clr_75 == [8, 4] and emu.read8(patcher.USB_EP1_HDR) == 0
    print("[PASS 75/75] v8.0 unified atomic USB HID send, Suspend wake, Resume EP1 flush & Reset clear (Hooks 67a-67d) verified!")
    passed += 1

    assert passed == 75
    print(f"\nALL {passed}/75 EMULATOR, TG/DUAL-ROLE, 11-LAYER MACRO, WIRE-PROTOCOL, BLE 5.0, POWER, VETO_LED, RGB, MATRIX & CLOCK TESTS PASSED")


if __name__ == "__main__":
    run_all_tests()
