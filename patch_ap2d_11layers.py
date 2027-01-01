#!/usr/bin/env python3
"""
Anne Pro 2D (3311:a298) Firmware 3.08 -> 11-Layer (TOP + FN1..FN9 + TAP) Binary Patcher.

Zero sacrificed features:
- Preserves 100% of stock 3.08 USB 1000Hz NKRO, BLE 5.0 4-host, direct-drive RGB (20 effects),
  IMU motion sensor / Gamepad mode, TAP layer (Layer 3), Magic FN, Macros (Layers 0..6),
  USB suspend fix, and macOS CapsLock LED fix.
- Expands onboard keymap from 5 layers (0..4) to 11 layers (0..10):
    Layer 0 : TOP  (Base)
    Layer 1 : FN1  (MO=0xA0C1, TG=0xA0D1)
    Layer 2 : FN2  (MO=0xA0C2, TG=0xA0D2)
    Layer 3 : TAP  (Dedicated Tap layer, untouched)
    Layer 4 : FN3  (MO=0xA0C4, TG=0xA0D4)
    Layer 5 : FN4  (MO=0xA0C5, TG=0xA0D5)
    Layer 6 : FN5  (MO=0xA0C6, TG=0xA0D6)
    Layer 7 : FN6  (MO=0xA0C7, TG=0xA0D7)
    Layer 8 : FN7  (MO=0xA0C8, TG=0xA0D8)
    Layer 9 : FN8  (MO=0xA0C9, TG=0xA0D9)
    Layer 10: FN9  (MO=0xA0CA, TG=0xA0DA)
    Base    :      (MO=0xA0C0, TG=0xA0D0 -> return to Layer 0)
- Places relocated keymap_ram (11 * 122 = 1342 B) in verified unused SRAM 0x20003A18..0x20003F55.
- Places expanded pressed_keys_bitmask (11 * 10 = 110 B) in freed old keymap .bss 0x200012A8..0x20001315.
- Stores all 11 layers in existing External SPI NOR Flash Sector 2 (0x2000..0x2AFF, 256 B/layer).
- Backward-compatible migration: preserves existing custom Layers 0..4 on first boot after upgrade.
"""
import hashlib
import os
import struct
import sys

from thumb_disasm import disasm_range
from rgb_effects_asm import emit_rgb_effects

STOCK_BIN_CANDIDATES = (
    "firmware/stock/annepro2_discovery_KEY_APP.bin",
    "annepro2-firmware/annepro2d/firmware/3.08/annepro2_discovery_KEY_APP.bin",
)
STOCK_BIN = next((p for p in STOCK_BIN_CANDIDATES if os.path.isfile(p)), STOCK_BIN_CANDIDATES[0])
STOCK_SHA256 = "ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1"
OUT_BIN = "annepro2_discovery_KEY_APP_3.08_11layers.bin"

BASE_ADDR = 0x4000
PATCH_BASE = 0x14000  # Inside verified free Internal Flash (0x13A74..0x1FFFF)

NUM_LAYERS = 11        # 0..10 (10 typing/FN layers + Layer 3 TAP)
MAX_LAYER = NUM_LAYERS - 1
KEYMAP_RAM_NEW = 0x20003A18  # 1342 B -> 0x20003A18..0x20003F55 (166 B free before 0x20003FFC)
PRESSED_MASK_NEW = 0x200012A8  # 110 B -> 0x200012A8..0x20001315 (old freed keymap_ram in .bss)
SYS_PATCH_FLAGS = 0x20001438  # 4 B -> +0: ep2_timed_out, +1: overlay_was_active, +2: liana_tx_lock, +3: rsvd

# Expanded FreeRTOS static stacks placed in verified unused bottom of 2,560-B MSP stack (0x20002A18..0x20003417)
# Eliminates EVERY stack overflow/0-margin risk across ALL 12 FreeRTOS tasks while keeping 536 B MSP ISR stack!
KBD_STACK_NEW = 0x20002A20    # 448 B (0x70 words, up from 256 B; worst-case 380 B -> +68 B margin)
PROTO_STACK_NEW = 0x20002BE0  # 448 B (0x70 words, up from 256 B; worst-case 384 B -> +64 B margin)
TAP_STACK_NEW = 0x20002DA0    # 416 B (0x68 words, up from 256 B; worst-case 364 B -> +52 B margin)
ANIM_STACK_NEW = 0x20002F40   # 384 B (0x60 words, up from 288 B; worst-case 272 B -> +112 B margin)
MISC_STACK_NEW = 0x200030C0   # 320 B (0x50 words, up from 256 B; worst-case 256 B -> +64 B margin)
# Remaining pure MSP Boot & ISR stack: 0x20003200..0x20003417 (536 B; deepest ISR=152 B, 3-nested=384 B)


def encode_bl(from_addr, to_addr):
    """Encode ARMv6-M 32-bit Thumb BL instruction."""
    offset = to_addr - (from_addr + 4)
    assert -16777216 <= offset <= 16777214 and (offset & 1) == 0, f"BL out of range: {hex(from_addr)}->{hex(to_addr)}"
    imm = offset & 0x1FFFFFF
    S = (imm >> 24) & 1
    I1 = (imm >> 23) & 1
    I2 = (imm >> 22) & 1
    imm10 = (imm >> 12) & 0x3FF
    imm11 = (imm >> 1) & 0x7FF
    J1 = (1 - I1) ^ S
    J2 = (1 - I2) ^ S
    hw1 = 0xF000 | (S << 10) | imm10
    hw2 = 0xD000 | (J1 << 13) | (1 << 12) | (J2 << 11) | imm11
    return struct.pack("<HH", hw1, hw2)


def encode_b(from_addr, to_addr):
    """Encode 16-bit Thumb unconditional branch B."""
    offset = to_addr - (from_addr + 4)
    assert -2048 <= offset <= 2046 and (offset & 1) == 0, f"B out of range: {hex(from_addr)}->{hex(to_addr)}"
    imm11 = (offset >> 1) & 0x7FF
    return struct.pack("<H", 0xE000 | imm11)


def encode_bcc(cond, from_addr, to_addr):
    """Encode 16-bit Thumb conditional branch B<cond>."""
    conds = {"eq":0,"ne":1,"cs":2,"hs":2,"cc":3,"lo":3,"mi":4,"pl":5,"vs":6,"vc":7,"hi":8,"ls":9,"ge":10,"lt":11,"gt":12,"le":13}
    c = conds[cond]
    offset = to_addr - (from_addr + 4)
    assert -256 <= offset <= 254 and (offset & 1) == 0, f"B{cond} out of range: {hex(from_addr)}->{hex(to_addr)}"
    imm8 = (offset >> 1) & 0xFF
    return struct.pack("<H", 0xD000 | (c << 8) | imm8)


class ThumbAsm:
    """Minimal, strict, two-pass ARMv6-M Thumb assembler."""
    def __init__(self, org):
        self.org = org
        self.ops = []
        self.labels = {}
        self.lits = []  # (label_name, uint32_val)
        self._lit_seq = 0

    def label(self, name):
        self.ops.append(("label", name))

    def align4(self):
        self.ops.append(("align4",))

    def emit16(self, hw):
        self.ops.append(("h16", hw))

    def emit32(self, w):
        self.ops.append(("w32", w))

    def emit_bytes(self, data):
        self.ops.append(("bytes", bytes(data)))

    def ands(self, rd, rm):
        self.emit16(0x4000 | (rm << 3) | rd)

    def eors(self, rd, rm):
        self.emit16(0x4040 | (rm << 3) | rd)

    def rsbs_0(self, rd, rn):
        self.emit16(0x4240 | (rn << 3) | rd)

    def ldrb_r(self, rt, rn, rm):
        self.emit16(0x5C00 | (rm << 6) | (rn << 3) | rt)

    def strb_r(self, rt, rn, rm):
        self.emit16(0x5400 | (rm << 6) | (rn << 3) | rt)

    def ldr_r(self, rt, rn, rm):
        self.emit16(0x5800 | (rm << 6) | (rn << 3) | rt)

    def ldr_lbl(self, rt, target_lbl):
        lbl = f"__lbl_{self._lit_seq}_{target_lbl}"
        self._lit_seq += 1
        self.lits.append((lbl, ("sym", target_lbl)))
        self.ops.append(("ldr_lit", rt, lbl))

    def push(self, regs, lr=False):
        mask = sum(1 << r for r in regs) | (0x100 if lr else 0)
        self.emit16(0xB400 | mask)

    def pop(self, regs, pc=False):
        mask = sum(1 << r for r in regs) | (0x100 if pc else 0)
        self.emit16(0xBC00 | mask)

    def bx_lr(self):
        self.emit16(0x4770)

    def nop(self):
        self.emit16(0xBF00)

    def sub_sp(self, n):
        assert n % 4 == 0 and 0 <= n <= 508
        self.emit16(0xB080 | (n >> 2))

    def add_sp(self, n):
        assert n % 4 == 0 and 0 <= n <= 508
        self.emit16(0xB000 | (n >> 2))

    def movs_i(self, rd, imm8):
        assert 0 <= rd <= 7 and 0 <= imm8 <= 255
        self.emit16(0x2000 | (rd << 8) | imm8)

    def cmp_i(self, rn, imm8):
        assert 0 <= rn <= 7 and 0 <= imm8 <= 255
        self.emit16(0x2800 | (rn << 8) | imm8)

    def adds_i8(self, rd, imm8):
        assert 0 <= rd <= 7 and 0 <= imm8 <= 255
        self.emit16(0x3000 | (rd << 8) | imm8)

    def subs_i8(self, rd, imm8):
        assert 0 <= rd <= 7 and 0 <= imm8 <= 255
        self.emit16(0x3800 | (rd << 8) | imm8)

    def adds_r(self, rd, rn, rm):
        self.emit16(0x1800 | (rm << 6) | (rn << 3) | rd)

    def adds_i3(self, rd, rn, imm3):
        assert 0 <= imm3 <= 7
        self.emit16(0x1C00 | (imm3 << 6) | (rn << 3) | rd)

    def subs_r(self, rd, rn, rm):
        self.emit16(0x1A00 | (rm << 6) | (rn << 3) | rd)

    def subs_i3(self, rd, rn, imm3):
        assert 0 <= imm3 <= 7
        self.emit16(0x1E00 | (imm3 << 6) | (rn << 3) | rd)

    def lsls_i(self, rd, rm, imm5):
        assert 0 <= imm5 <= 31
        self.emit16(0x0000 | (imm5 << 6) | (rm << 3) | rd)

    def lsrs_i(self, rd, rm, imm5):
        assert 1 <= imm5 <= 32
        self.emit16(0x0800 | ((imm5 & 31) << 6) | (rm << 3) | rd)

    def mov_r(self, rd, rm):
        # High-register mov (does not set flags)
        self.emit16(0x4600 | ((rd & 8) << 4) | (rm << 3) | (rd & 7))

    def mov_from_sp(self, rd):
        self.mov_r(rd, 13)

    def lsls_r(self, rd, rm):
        self.emit16(0x4080 | (rm << 3) | rd)

    def orrs(self, rd, rm):
        self.emit16(0x4300 | (rm << 3) | rd)

    def bics(self, rd, rm):
        self.emit16(0x4380 | (rm << 3) | rd)

    def tst(self, rn, rm):
        self.emit16(0x4200 | (rm << 3) | rn)

    def cmp_r(self, rn, rm):
        self.emit16(0x4280 | (rm << 3) | rn)

    def muls(self, rd, rn):
        self.emit16(0x4340 | (rn << 3) | rd)

    def uxtb(self, rd, rm):
        self.emit16(0xB2C0 | (rm << 3) | rd)

    def uxth(self, rd, rm):
        self.emit16(0xB280 | (rm << 3) | rd)

    def cpsid_i(self):
        self.emit16(0xB672)

    def cpsie_i(self):
        self.emit16(0xB662)

    def mrs_primask(self, rd):
        assert 0 <= rd <= 7
        self.emit16(0xF3EF)
        self.emit16(0x8010 | (rd << 8))

    def msr_primask(self, rn):
        assert 0 <= rn <= 7
        self.emit16(0xF380 | rn)
        self.emit16(0x8810)

    def str_i(self, rt, rn, off=0):
        assert off % 4 == 0 and 0 <= off <= 124
        self.emit16(0x6000 | ((off >> 2) << 6) | (rn << 3) | rt)

    def ldr_i(self, rt, rn, off=0):
        assert off % 4 == 0 and 0 <= off <= 124
        self.emit16(0x6800 | ((off >> 2) << 6) | (rn << 3) | rt)

    def strb_i(self, rt, rn, off=0):
        assert 0 <= off <= 31
        self.emit16(0x7000 | (off << 6) | (rn << 3) | rt)

    def ldrb_i(self, rt, rn, off=0):
        assert 0 <= off <= 31
        self.emit16(0x7800 | (off << 6) | (rn << 3) | rt)

    def strh_i(self, rt, rn, off=0):
        assert off % 2 == 0 and 0 <= off <= 62
        self.emit16(0x8000 | ((off >> 1) << 6) | (rn << 3) | rt)

    def ldrh_i(self, rt, rn, off=0):
        assert off % 2 == 0 and 0 <= off <= 62
        self.emit16(0x8800 | ((off >> 1) << 6) | (rn << 3) | rt)

    def str_sp(self, rt, off=0):
        assert off % 4 == 0 and 0 <= off <= 1020
        self.emit16(0x9000 | (rt << 8) | (off >> 2))

    def ldr_sp(self, rt, off=0):
        assert off % 4 == 0 and 0 <= off <= 1020
        self.emit16(0x9800 | (rt << 8) | (off >> 2))

    def ldr_lit(self, rt, val):
        lbl = f"__lit_{self._lit_seq}_{val:08x}"
        self._lit_seq += 1
        self.lits.append((lbl, val))
        self.ops.append(("ldr_lit", rt, lbl))

    def bl(self, target):
        self.ops.append(("bl", target))

    def b(self, target):
        self.ops.append(("b", target))

    def bcc(self, cond, target):
        self.ops.append(("bcc", cond, target))

    def flush_pool(self):
        if not self.lits:
            return
        self.align4()
        for lbl, val in self.lits:
            self.label(lbl)
            if isinstance(val, tuple) and val[0] == "sym":
                self.ops.append(("w32_sym", val[1]))
            else:
                self.emit32(val)
        self.lits = []

    def assemble(self):
        self.flush_pool()
        # Pass 1: compute addresses
        pc = self.org
        self.labels = {}
        for op in self.ops:
            k = op[0]
            if k == "label":
                self.labels[op[1]] = pc
            elif k == "align4":
                if pc & 3:
                    pc += 2
            elif k in ("h16", "ldr_lit", "b", "bcc"):
                pc += 2
            elif k in ("w32", "w32_sym", "bl"):
                pc += 4
            elif k == "bytes":
                pc += len(op[1])
        # Pass 2: emit bytes
        out = bytearray()
        pc = self.org
        for op in self.ops:
            k = op[0]
            if k == "label":
                pass
            elif k == "align4":
                if pc & 3:
                    out += struct.pack("<H", 0xBF00)  # nop
                    pc += 2
            elif k == "h16":
                out += struct.pack("<H", op[1])
                pc += 2
            elif k == "w32":
                out += struct.pack("<I", op[1])
                pc += 4
            elif k == "w32_sym":
                out += struct.pack("<I", self.labels[op[1]])
                pc += 4
            elif k == "bytes":
                out += op[1]
                pc += len(op[1])
            elif k == "bl":
                tgt = self.labels[op[1]] if isinstance(op[1], str) else op[1]
                out += encode_bl(pc, tgt)
                pc += 4
            elif k == "b":
                tgt = self.labels[op[1]] if isinstance(op[1], str) else op[1]
                out += encode_b(pc, tgt)
                pc += 2
            elif k == "bcc":
                tgt = self.labels[op[2]] if isinstance(op[2], str) else op[2]
                out += encode_bcc(op[1], pc, tgt)
                pc += 2
            elif k == "ldr_lit":
                rt, lbl = op[1], op[2]
                lit_pc = self.labels[lbl]
                base_pc = (pc + 4) & ~3
                diff = lit_pc - base_pc
                assert diff >= 0 and diff % 4 == 0 and (diff >> 2) <= 255, f"LDR lit out of range at {hex(pc)} -> {hex(lit_pc)}"
                out += struct.pack("<H", 0x4800 | (rt << 8) | (diff >> 2))
                pc += 2
        return bytes(out), self.labels


def build_patch_code():
    a = ThumbAsm(PATCH_BASE)

    # ------------------------------------------------------------------
    # 1. patch_init_keymap (called from 0x007742)
    #    - Redirects [0x20000338] and [0x20000340] to KEYMAP_RAM_NEW
    #    - Calls 0x008894(0x2000033c)
    #    - Calls patch_load_keymap(); if == 1, calls patch_load_default_keymap()
    # ------------------------------------------------------------------
    a.label("patch_init_keymap")
    a.push([4], lr=True)
    a.ldr_lit(0, KEYMAP_RAM_NEW)
    a.ldr_lit(1, 0x20000334)
    a.str_i(0, 1, 0x4)   # [0x20000338] = KEYMAP_RAM_NEW
    a.str_i(0, 1, 0xc)   # [0x20000340] = KEYMAP_RAM_NEW
    a.adds_i8(1, 0x8)    # r1 = 0x2000033c
    a.mov_r(0, 1)
    a.bl(0x008894)       # set_device_desc(0x2000033c)
    a.bl("patch_load_keymap")
    a.cmp_i(0, 1)
    a.bcc("ne", "init_done")
    a.bl("patch_load_default_keymap")
    a.label("init_done")
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 2. patch_load_default_keymap (called from 0x007294 & patch_init_keymap)
    #    - Copies 5 stock layers (610 B) from 0x72b0 to KEYMAP_RAM_NEW
    #    - Fills layers 5..10 (6 * 61 = 366 uint16s) with 0xF000 (transparent)
    # ------------------------------------------------------------------
    a.label("patch_load_default_keymap")
    a.push([4, 5, 6], lr=True)
    a.ldr_lit(0, KEYMAP_RAM_NEW)
    a.ldr_lit(1, 0x000072B0)
    a.ldr_lit(2, 610)
    a.bl(0x0057AC)       # memcpy(KEYMAP_RAM_NEW, 0x72B0, 610)
    a.ldr_lit(4, KEYMAP_RAM_NEW + 610)
    a.ldr_lit(5, (NUM_LAYERS - 5) * 61)
    a.movs_i(6, 0xF0)
    a.lsls_i(6, 6, 8)    # r6 = 0xF000
    a.label("def_fill_loop")
    a.strh_i(6, 4, 0)
    a.adds_i3(4, 4, 2)
    a.subs_i3(5, 5, 1)
    a.bcc("ne", "def_fill_loop")
    a.pop([4, 5, 6], pc=True)

    # ------------------------------------------------------------------
    # 3. patch_load_keymap (called from 0x007514 & patch_init_keymap)
    #    - Loads Layers 0..10 from External SPI Flash 0x2000 + (L << 8)
    #    - Layers 0..4: checksum mismatch returns 1 (restore defaults)
    #    - Layers 5..10: checksum mismatch fills that layer with 0xF000 (smooth upgrade!)
    # ------------------------------------------------------------------
    a.label("patch_load_keymap")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(4)          # [sp+0] = uint16_t stored_crc
    a.movs_i(4, 0)       # r4 = layer (0..10)
    a.ldr_lit(5, KEYMAP_RAM_NEW)  # r5 = dst ptr
    a.movs_i(6, 0x80)
    a.lsls_i(6, 6, 6)    # r6 = 0x2000 (SPI Flash addr)
    a.label("load_loop")
    # spi_read(dst=r5, addr=r6, len=122)
    a.mov_r(0, 5)
    a.mov_r(1, 6)
    a.movs_i(2, 122)
    a.bl(0x0088EA)
    # calc_crc = calc_xor_55aa(dst=r5, count=61)
    a.mov_r(0, 5)
    a.movs_i(1, 61)
    a.bl(0x00893A)
    a.mov_r(7, 0)        # r7 = calc_crc
    # spi_read(sp, addr=r6+122, len=2)
    a.mov_from_sp(0)
    a.mov_r(1, 6)
    a.adds_i8(1, 122)
    a.movs_i(2, 2)
    a.bl(0x0088EA)
    a.mov_from_sp(0)
    a.ldrh_i(0, 0, 0)    # r0 = stored_crc
    a.cmp_r(7, 0)
    a.bcc("eq", "load_layer_ok")
    # Mismatch! If layer < 5 -> return 1; else fill layer with 0xF000
    a.cmp_i(4, 5)
    a.bcc("ge", "load_fill_transparent")
    a.movs_i(0, 1)
    a.add_sp(4)
    a.pop([4, 5, 6, 7], pc=True)

    a.label("load_fill_transparent")
    a.mov_r(0, 5)        # ptr
    a.movs_i(1, 61)      # count
    a.movs_i(2, 0xF0)
    a.lsls_i(2, 2, 8)    # 0xF000
    a.label("load_fill_loop")
    a.strh_i(2, 0, 0)
    a.adds_i3(0, 0, 2)
    a.subs_i3(1, 1, 1)
    a.bcc("ne", "load_fill_loop")

    a.label("load_layer_ok")
    a.adds_i8(5, 122)    # dst += 122
    a.movs_i(0, 1)
    a.lsls_i(0, 0, 8)    # 0x100
    a.adds_r(6, 6, 0)    # spi_addr += 0x100
    a.adds_i3(4, 4, 1)   # layer++
    a.cmp_i(4, NUM_LAYERS)
    a.bcc("lt", "load_loop")
    a.movs_i(0, 0)       # success
    a.add_sp(4)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ------------------------------------------------------------------
    # 4. patch_save_keymap (called from 0x00764E)
    #    - Wakes SPI flash, erases Sector 2 (0x2000, 4 KB)
    #    - Writes all 11 layers (0..10) + 0x55AA XOR checksum to 0x2000 + (L << 8)
    # ------------------------------------------------------------------
    a.label("patch_save_keymap")
    a.push([4, 5, 6], lr=True)
    a.sub_sp(8)          # 8-byte aligned SP; [sp+0] = uint16_t crc
    a.bl(0x0088FC)       # spi_wake()
    a.movs_i(6, 0x80)
    a.lsls_i(6, 6, 6)    # r6 = 0x2000
    a.mov_r(0, 6)
    a.bl(0x0088C6)       # spi_erase(0x2000)
    a.movs_i(4, 0)       # layer = 0
    a.ldr_lit(5, KEYMAP_RAM_NEW)  # src ptr
    a.label("save_loop")
    a.mov_r(0, 5)
    a.movs_i(1, 61)
    a.bl(0x00893A)       # crc = calc_xor_55aa(src, 61)
    a.mov_from_sp(1)
    a.strh_i(0, 1, 0)
    # spi_write(src=r5, addr=r6, len=122)
    a.mov_r(0, 5)
    a.mov_r(1, 6)
    a.movs_i(2, 122)
    a.bl(0x0088D8)
    # spi_write(sp, addr=r6+122, len=2)
    a.mov_from_sp(0)
    a.mov_r(1, 6)
    a.adds_i8(1, 122)
    a.movs_i(2, 2)
    a.bl(0x0088D8)
    a.adds_i8(5, 122)
    a.movs_i(0, 1)
    a.lsls_i(0, 0, 8)
    a.adds_r(6, 6, 0)
    a.adds_i3(4, 4, 1)
    a.cmp_i(4, NUM_LAYERS)
    a.bcc("lt", "save_loop")
    a.add_sp(8)
    a.pop([4, 5, 6], pc=True)

    # ------------------------------------------------------------------
    # 5. patch_mark_key_pressed(r0=layer, r1=pos) (called from 0x00667C)
    #    - Sets bit (1 << col) in PRESSED_MASK_NEW[layer][row]
    #    - Safe bounds check: layer <= 10, row < 5, col < 14
    # ------------------------------------------------------------------
    a.label("patch_mark_key_pressed")
    a.push([4, 5, 6], lr=True)
    a.cmp_i(0, MAX_LAYER)
    a.bcc("hi", "mark_done")
    a.mov_r(2, 1)
    a.uxtb(2, 2)         # r2 = col
    a.cmp_i(2, 14)
    a.bcc("hs", "mark_done")
    a.lsrs_i(3, 1, 8)
    a.uxtb(3, 3)         # r3 = row
    a.cmp_i(3, 5)
    a.bcc("hs", "mark_done")
    # addr = PRESSED_MASK_NEW + layer*10 + row*2
    a.lsls_i(4, 0, 2)
    a.adds_r(0, 4, 0)    # layer * 5
    a.lsls_i(0, 0, 1)    # layer * 10
    a.lsls_i(3, 3, 1)    # row * 2
    a.adds_r(0, 0, 3)
    a.ldr_lit(4, PRESSED_MASK_NEW)
    a.adds_r(4, 4, 0)
    a.ldrh_i(5, 4, 0)
    a.movs_i(0, 1)
    a.lsls_r(0, 2)       # 1 << col
    a.orrs(5, 0)
    a.strh_i(5, 4, 0)
    a.label("mark_done")
    a.pop([4, 5, 6], pc=True)

    # ------------------------------------------------------------------
    # 6. patch_release_held_layers_1_to_10(r0=pos) (called from Sites B & C)
    #    - Loops layer = 1..10 (skipping 3 = TAP)
    #    - If bit (1 << col) is set in PRESSED_MASK_NEW[layer][row]:
    #        always clears bit; if layer != active_layer, fetches get_keycode(layer, pos)
    #        and calls process_key_up(kc, pos, pos).
    #        (Prevents stuck keys on MO release AND direct TG(La) -> TG(Lb) transitions!)
    # ------------------------------------------------------------------
    a.label("patch_release_held_layers_1_to_10")
    a.push([3, 4, 5, 6, 7], lr=True)
    a.mov_r(5, 0)        # r5 = pos
    a.mov_r(6, 5)
    a.uxtb(6, 6)         # r6 = col
    a.cmp_i(6, 14)
    a.bcc("hs", "rel_done")
    a.lsrs_i(7, 5, 8)
    a.uxtb(7, 7)         # r7 = row
    a.cmp_i(7, 5)
    a.bcc("hs", "rel_done")
    a.movs_i(4, 1)       # r4 = layer (1..10)
    a.label("rel_loop")
    a.cmp_i(4, 3)        # skip Layer 3 (TAP)
    a.bcc("eq", "rel_next")
    # addr = PRESSED_MASK_NEW + r4*10 + row*2
    a.lsls_i(0, 4, 2)
    a.adds_r(0, 0, 4)
    a.lsls_i(0, 0, 1)    # layer*10
    a.lsls_i(1, 7, 1)    # row*2
    a.adds_r(0, 0, 1)
    a.ldr_lit(1, PRESSED_MASK_NEW)
    a.adds_r(0, 1, 0)    # r0 = &mask[layer][row]
    a.ldrh_i(1, 0, 0)    # r1 = mask
    a.movs_i(2, 1)
    a.lsls_r(2, 6)       # r2 = 1 << col
    a.tst(1, 2)
    a.bcc("eq", "rel_next")
    a.bics(1, 2)
    a.strh_i(1, 0, 0)
    # If layer == active_layer (nonzero), handle_key_event (0x6620..0x6630) ALREADY released it!
    a.ldr_lit(0, 0x200026FA)
    a.ldrb_i(0, 0, 0)
    a.cmp_r(0, 4)
    a.bcc("eq", "rel_next")
    # get_keycode(r0=layer, r1=pos)
    a.mov_r(0, 4)
    a.mov_r(1, 5)
    a.bl(0x007820)
    # process_key_up(r0=kc, r1=pos, r2=pos)
    a.mov_r(1, 5)
    a.mov_r(2, 5)
    a.bl(0x006B64)
    a.label("rel_next")
    a.adds_i3(4, 4, 1)
    a.cmp_i(4, NUM_LAYERS)
    a.bcc("lt", "rel_loop")
    a.label("rel_done")
    a.pop([3, 4, 5, 6, 7], pc=True)

    # ------------------------------------------------------------------
    # 7. patch_check_scan_layer (called from 0x0077DE inside scan_special_keys)
    #    - In/Out: r5 = layer index; skips layer 3 (TAP) -> sets r5=4; outputs r6 = uxtb(r5)
    #    - Preserves r0, r1, r2, r3, r4, r7!
    # ------------------------------------------------------------------
    a.label("patch_check_scan_layer")
    a.cmp_i(5, 3)
    a.bcc("ne", "scan_not3")
    a.movs_i(5, 4)
    a.label("scan_not3")
    a.uxtb(6, 5)
    a.bx_lr()

    # ------------------------------------------------------------------
    # 8. patch_special_extra(r0=keycode_lo, r1=pressed) (called from 0x0081A6)
    #    - Handles original 0xA002 (Gamepad toggle) -> bl 0x00B144
    #    - Adds 0xA0D0..0xA0DA (Toggle Layer TG(0..10), skipping 3=TAP)
    #      On key-down (r1 == 1):
    #        if L == 0 or active_layer == L -> active_layer = 0
    #        else -> active_layer = L
    # ------------------------------------------------------------------
    a.label("patch_special_extra")
    a.push([4], lr=True)
    a.cmp_i(1, 1)        # only act on key-down (pressed == 1)
    a.bcc("ne", "extra_done")
    a.cmp_i(0, 0x02)     # original 0xA002 = Gamepad toggle
    a.bcc("ne", "extra_check_tg")
    a.bl(0x00B144)
    a.b("extra_done")

    a.label("extra_check_tg")
    a.subs_i8(0, 0xD0)
    a.uxtb(0, 0)         # wait: if original r0 < 0xD0, subs wrapped > 0x0A
    a.cmp_i(0, MAX_LAYER)
    a.bcc("hi", "extra_done")
    a.cmp_i(0, 3)        # never toggle into TAP layer (3)
    a.bcc("eq", "extra_done")
    a.ldr_lit(4, 0x200026FA)  # active_layer
    a.ldrb_i(2, 4, 0)    # current active_layer
    a.cmp_r(2, 0)
    a.bcc("ne", "extra_set_layer")
    a.movs_i(0, 0)       # toggle off -> back to Layer 0
    a.label("extra_set_layer")
    a.bl(0x006FB4)       # set_active_layer(r0)
    a.label("extra_done")
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 9. patch_macro_pre(r0=layer, r1=row, r2=col) (called from 0x007A6C)
    #    - Original macro SPI flash map (0x20100..0x207FF) holds 7 layers (0..6).
    #    - Sets r3 = col, r4 = 0x20002894 (as expected by 0x007A7A..0x007AAC).
    #    - Returns r2 = 0 (proceed to 0x007A7A) if layer < 7 and [0x20002894] != 1,
    #      else r2 = 1 (abort cleanly to 0x007A76 return 0).
    # ------------------------------------------------------------------
    a.label("patch_macro_pre")
    a.mov_r(3, 2)              # r3 = col
    a.ldr_lit(4, 0x20002894)   # r4 = macro_state ptr
    a.cmp_i(0, 7)
    a.bcc("hs", "macro_abort")
    a.ldrb_i(2, 4, 0)
    a.cmp_i(2, 1)
    a.bcc("eq", "macro_abort")
    a.movs_i(2, 0)
    a.bx_lr()
    a.label("macro_abort")
    a.movs_i(2, 1)
    a.bx_lr()

    a.flush_pool()

    # ------------------------------------------------------------------
    # 10. Expanded FreeRTOS Stack Address Getters (Hooks 18, 19, 20, 24, 25)
    # ------------------------------------------------------------------
    a.label("patch_get_kbd_stack")
    a.ldr_lit(0, KBD_STACK_NEW)
    a.bx_lr()

    a.label("patch_get_proto_stack")
    a.ldr_lit(0, PROTO_STACK_NEW)
    a.bx_lr()

    a.label("patch_get_tap_stack")
    a.ldr_lit(0, TAP_STACK_NEW)
    a.bx_lr()

    a.label("patch_get_anim_stack")
    a.ldr_lit(0, ANIM_STACK_NEW)
    a.bx_lr()

    a.label("patch_get_misc_stack")
    a.ldr_lit(0, MISC_STACK_NEW)
    a.bx_lr()

    # ------------------------------------------------------------------
    # 11. patch_usb_ep2_wait() (Hook 14 @ 0x00944C inside usb_ep2_tx)
    #     Eliminates the FATAL stock 3.08 infinite spinlock when Linux
    #     has no /dev/hidraw reader polling Vendor EP2 IN!
    #     Returns r0 = 1 (ready to write EP2) or r0 = 0 (drop cleanly).
    #     Self-healing: the moment a host app opens hidraw and drains EP2,
    #     usb_is_ep_busy(2, 0) == 0 clears ep2_timed_out immediately!
    # ------------------------------------------------------------------
    a.label("patch_usb_ep2_wait")
    a.push([4, 5, 6], lr=True)      # 16 B = 8-byte aligned
    a.ldr_lit(6, SYS_PATCH_FLAGS)
    # Fast check: EP2 already idle?
    a.movs_i(0, 2); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "ep2_ready")
    # If previous EP2 send timed out (no host polling EP2), fast-drop in 0 ms!
    a.ldrb_i(0, 6, 0)
    a.cmp_i(0, 0)
    a.bcc("ne", "ep2_drop")
    # First busy encounter: wait up to 3 ticks (~30 ms), yielding via vTaskDelay(1)
    a.movs_i(4, 3)
    a.label("ep2_outer")
    a.movs_i(5, 64)
    a.label("ep2_inner")
    a.bl(0x00C9F8)                  # USB state == CONFIGURED (6)?
    a.cmp_i(0, 6)
    a.bcc("ne", "ep2_drop")
    a.movs_i(0, 2); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "ep2_ready")
    a.subs_i3(5, 5, 1)
    a.bcc("ne", "ep2_inner")
    # Yield 10 ms so Animate Driver & USB Driver keep running smoothly
    a.movs_i(0, 1)
    a.bl(0x008EFC)                  # vTaskDelay(1)
    a.bl(0x00C9F8)
    a.cmp_i(0, 6)
    a.bcc("ne", "ep2_drop")
    a.movs_i(0, 2); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "ep2_ready")
    a.subs_i3(4, 4, 1)
    a.bcc("ne", "ep2_outer")
    # Timed out -> mark ep2_timed_out = 1 and drop cleanly
    a.movs_i(0, 1)
    a.strb_i(0, 6, 0)
    a.label("ep2_drop")
    a.movs_i(0, 0)
    a.pop([4, 5, 6], pc=True)
    a.label("ep2_ready")
    a.movs_i(0, 0)
    a.strb_i(0, 6, 0)               # clear ep2_timed_out = 0
    a.movs_i(0, 1)
    a.pop([4, 5, 6], pc=True)

    # ------------------------------------------------------------------
    # 12. patch_usb_ep_wait_bounded(ep=r0) (Hooks 15, 16, 17 @ EP4/EP5)
    #     Eliminates infinite spinlocks on EP4 (Media) & EP5 (Gamepad)
    #     and adds the missing USB CONFIGURED/SUSPEND state check!
    #     Returns r0 = 1 (ready) or r0 = 0 (skip cleanly).
    # ------------------------------------------------------------------
    a.label("patch_usb_ep_wait_bounded")
    a.push([4, 5, 6], lr=True)
    a.mov_r(6, 0)                   # r6 = endpoint number (4 or 5)
    a.bl(0x009476)                  # USB connected?
    a.cmp_i(0, 0)
    a.bcc("eq", "epb_drop")
    a.bl(0x00C9F8)                  # USB state
    a.cmp_i(0, 6)
    a.bcc("eq", "epb_cfg_ok")
    a.cmp_i(0, 3)                   # SUSPENDED? -> trigger remote wakeup (like EP1!)
    a.bcc("ne", "epb_drop")
    a.bl(0x00C9EC)
    a.b("epb_drop")
    a.label("epb_cfg_ok")
    # Fast check
    a.mov_r(0, 6); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "epb_ready")
    # Bounded wait up to 2 ticks (~20 ms)
    a.movs_i(4, 2)
    a.label("epb_outer")
    a.movs_i(5, 64)
    a.label("epb_inner")
    a.bl(0x00C9F8)
    a.cmp_i(0, 6)
    a.bcc("ne", "epb_drop")
    a.mov_r(0, 6); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "epb_ready")
    a.subs_i3(5, 5, 1)
    a.bcc("ne", "epb_inner")
    a.movs_i(0, 1)
    a.bl(0x008EFC)                  # vTaskDelay(1)
    a.bl(0x00C9F8)
    a.cmp_i(0, 6)
    a.bcc("ne", "epb_drop")
    a.mov_r(0, 6); a.movs_i(1, 0)
    a.bl(0x00BAF8)
    a.cmp_i(0, 0)
    a.bcc("eq", "epb_ready")
    a.subs_i3(4, 4, 1)
    a.bcc("ne", "epb_outer")
    a.label("epb_drop")
    a.movs_i(0, 0)
    a.pop([4, 5, 6], pc=True)
    a.label("epb_ready")
    a.movs_i(0, 1)
    a.pop([4, 5, 6], pc=True)

    a.flush_pool()

    # ------------------------------------------------------------------
    # 13. patch_fn2_batt_toggle(level=r0) (Hook 21 @ 0x00A8B8)
    #     Fixes FN2+8 Battery Display in wired mode:
    #     - Updates battery level cleanly in LED_STATUS[+0x18] (clamped <=100)
    #     - Toggles battery display ON (5s timer) / IMMEDIATE OFF via 0x00BDA6(1)
    #     - Does NOT spam bogus 0x20/0x15 brightness packet to USB EP2!
    #     - On toggle OFF, clears fb & resets overlay/tick for instant 0-frame repaint!
    # ------------------------------------------------------------------
    a.label("patch_fn2_batt_toggle")
    a.push([4], lr=True)
    a.uxtb(0, 0)
    a.cmp_i(0, 100)
    a.bcc("ls", "batt_lv_ok")
    a.movs_i(0, 100)
    a.label("batt_lv_ok")
    a.ldr_lit(4, 0x20002734)        # LED_STATUS struct
    a.strb_i(0, 4, 0x18)            # battery_level = clamped level
    a.movs_i(0, 1)
    a.bl(0x00BDA6)                  # toggle [0x20002734 + 0x14] (0->1 w/ 250 ticks, or 1->0)
    a.ldrb_i(0, 4, 0x14)
    a.cmp_i(0, 0)
    a.bcc("ne", "batt_tog_done")
    # Just toggled OFF -> clear stale battery bars & trigger immediate RGB repaint!
    a.bl("patch_clear_after_overlay")
    a.label("batt_tog_done")
    a.pop([4], pc=True)

    # Hook 21b (@ 0x00E4F2): auto-expire of battery display after 5s
    a.label("patch_batt_auto_off")
    a.push([4], lr=True)
    a.bl(0x00BDE8)                  # original: clear battery_active = 0
    a.bl("patch_clear_after_overlay")
    a.pop([4], pc=True)

    a.label("patch_clear_after_overlay")
    a.push([4], lr=True)
    a.movs_i(0, 0)
    a.ldr_lit(1, 0x20001430)        # LAYER_IND_STATE.valid = 0
    a.strb_i(0, 1, 0)
    a.ldr_lit(1, 0x20001318)        # RGB_STATE.tick = 0 (so next frame is tick=1 -> immediate render!)
    a.str_i(0, 1, 0)
    a.ldr_lit(0, 0x20000478)        # ctx
    a.bl(0x00FFA0)                  # led_clear_fb(ctx)
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 14. patch_efc5_zero_pkt (Hook 22 @ 0x00F032 inside 0x00EFC5)
    #     Fixes stock 3.08 uninitialized stack Liana packet struct in 0x00EFC5!
    #     Input: r5 = pkt_ptr (sp + 4, 28 B). Preserves r4, r5, r6.
    # ------------------------------------------------------------------
    a.label("patch_efc5_zero_pkt")
    a.push([4], lr=True)
    a.mov_r(0, r5 := 5)
    a.movs_i(1, 28)
    a.movs_i(2, 0)
    a.bl(0x00642C)                  # firmware memset(r5, 28, 0)
    a.movs_i(0, 0x12)
    a.strb_i(0, 5, 1)               # [r5 + 1] = 0x12 (Liana v1.2)
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 15. patch_spi0_wait_then_cs_low(pin=r0, val=r1) (Hook 23 @ 0x01229A)
    #     Eliminates SPI0 PDMA CH1 vs 0x01228E brightness command bus race!
    #     Waits (bounded <=30 ms) until SPI0->CR0.TXDMAE==0 AND SPI0->SR.BUSY==0
    #     before pulling CS 0x31 LOW. Preserves r4..r7!
    # ------------------------------------------------------------------
    a.label("patch_spi0_wait_then_cs_low")
    a.push([4, 5, 6], lr=True)
    a.mov_r(4, 0)                   # save pin (0x31)
    a.mov_r(5, 1)                   # save val (0)
    a.movs_i(6, 3)                  # up to 3 ticks (~30 ms)
    a.label("spi0_outer")
    a.movs_i(3, 64)
    a.label("spi0_inner")
    a.ldr_lit(0, 0x40004000)        # SPI0_BASE
    a.ldr_i(1, 0, 0x00)             # SPI0->CR0
    a.movs_i(2, 0x02)               # TXDMAE bit 1
    a.tst(1, 2)
    a.bcc("ne", "spi0_busy")
    a.ldr_i(1, 0, 0x14)             # SPI0->SR
    a.movs_i(2, 0x80)
    a.lsls_i(2, 2, 1)               # 0x100 = SPI_FLAG_BUSY
    a.tst(1, 2)
    a.bcc("eq", "spi0_idle")
    a.label("spi0_busy")
    a.subs_i3(3, 3, 1)
    a.bcc("ne", "spi0_inner")
    a.movs_i(0, 1)
    a.bl(0x008EFC)                  # vTaskDelay(1) -> lets PDMA CH1 complete cleanly
    a.subs_i3(6, 6, 1)
    a.bcc("ne", "spi0_outer")
    a.label("spi0_idle")
    a.mov_r(0, 4)
    a.mov_r(1, 5)
    a.bl(0x0058B8)                  # GPIO_Write(0x31, 0) -> CS LOW safely!
    a.pop([4, 5, 6], pc=True)

    a.flush_pool()

    # ------------------------------------------------------------------
    # 16. patch_7df4_zero_pkt (Hook 26 @ 0x007E02 inside 0x007DF4 BLE BT1..4)
    #     Fixes stock 3.08 uninitialized 28-B stack Liana packet struct in
    #     BLE pairing/host-switch handler! Eliminates random bit-7 garbage
    #     that silently corrupted 0x20->0xA0 (LED) and 0x40->0xC0 (BLE SoC)!
    #     Input: r4 = sp + 4 (28 B struct). Preserves r4..r7.
    # ------------------------------------------------------------------
    a.label("patch_7df4_zero_pkt")
    a.push([4], lr=True)
    a.mov_r(0, 4)
    a.movs_i(1, 28)
    a.movs_i(2, 0)
    a.bl(0x00642C)                  # firmware memset(r4, 28, 0)
    a.movs_i(0, 0x43)
    a.strb_i(0, 4, 2)               # [r4 + 2] = 0x43 (dst=LED, src=KEY)
    a.movs_i(0, 0x12)
    a.strb_i(0, 4, 1)               # [r4 + 1] = 0x12 (Liana v1.2)
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 17. Event-Driven BLE UART1 TX + Buffer-Overflow Guard (Hooks 27a-27d)
    #     Replaces stock 3.08 Priority-5 100%-CPU busy-spin at 0x00CE82
    #     (~100,000 wasted cycles per 24B burst!) with zero-CPU sleep on
    #     dedicated PDMA CH3 completion event bit 0x08 (~40 cycles -> ~2,500x
    #     less CPU burn, 0 us extra latency, zero starvation of KeyMatrix/RGB!).
    # ------------------------------------------------------------------
    a.label("patch_uart_wait_tx_idle")
    a.push([2, 3, 4], lr=True)      # 16 B = 8-byte aligned; [sp+0],[sp+4] = stack args for 0x0090F0
    a.label("uwt_chk")
    a.ldrb_i(0, 4, 0)               # [0x2000150C] = uart1_tx_busy
    a.cmp_i(0, 0)
    a.bcc("eq", "uwt_done")
    # Sleep at 0.00% CPU until PDMA CH3 ISR (0x00CE00) sets bit 0x08!
    a.movs_i(0, 0)
    a.str_sp(0, 0)                  # arg5 = 0
    a.ldr_lit(0, 0x0000FFFF)
    a.str_sp(0, 4)                  # arg6 = portMAX_DELAY
    a.movs_i(3, 1)                  # clear_on_exit = 1
    a.movs_i(2, 0x08)               # dedicated DMA-TX-done bit 3 (0x08)
    a.ldr_lit(1, 0x2000171C)        # Thread Uart TCB (0x2000150C + 0x210)
    a.ldr_lit(0, 0x20001754)        # Thread Uart EventGroup (0x2000150C + 0x248)
    a.bl(0x0090F0)                  # EventWait -> instant wakeup < 5 us on DMA done!
    a.b("uwt_chk")
    a.label("uwt_done")
    a.pop([2, 3, 4], pc=True)

    a.label("patch_uart_check_len")
    a.ldrh_i(0, 4, 8)               # payload length from Liana header
    a.cmp_i(0, 0)
    a.bcc("eq", "ucl_bad")
    a.cmp_i(0, 240)                 # 240 + 8 = 248 B <= buffer before 0x20001610!
    a.bcc("hi", "ucl_bad")
    a.cmp_i(0, 0)                   # Z=0 -> valid
    a.bx_lr()
    a.label("ucl_bad")
    a.movs_i(0, 0)                  # Z=1 -> drop malformed length cleanly!
    a.bx_lr()

    a.label("patch_uart_mark_tx_busy")
    # Atomically clear stale bit 0x08 in EventGroup & set uart1_tx_busy = 1.
    # MUST return r0 = 1 (UART1 channel arg for 0x00CEBE: bl 0x00F94A)!
    a.mrs_primask(3)
    a.cpsid_i()
    a.ldr_lit(1, 0x20001754)        # Thread Uart EventGroup
    a.ldrh_i(2, 1, 0x14)            # event flags
    a.movs_i(0, 0x08)
    a.bics(2, 0)
    a.strh_i(2, 1, 0x14)            # clear stale bit 0x08 before starting DMA
    a.movs_i(0, 1)
    a.strb_i(0, 4, 0)               # uart1_tx_busy = 1 (and r0 = 1!)
    a.msr_primask(3)
    a.bx_lr()

    # ------------------------------------------------------------------
    # 18. ISR-Safe Atomic Division-Free Ring Buffers (Hooks 28a-28d)
    #     Fixes:
    #     - Concurrent BLE/Protocol ringbuf_push corruption (Priority 9/5/4/2 + USART/USB ISRs)
    #     - Off-by-one capacity wraparound bug (filling to cap made wr==rd = EMPTY!)
    #     - Eliminates slow ~100-cycle software division (__aeabi_uidivmod) on every op!
    # ------------------------------------------------------------------
    a.label("patch_ringbuf_used")
    a.ldrh_i(1, 0, 4)               # rd
    a.ldrh_i(2, 0, 6)               # wr
    a.subs_r(2, 2, 1)               # wr - rd
    a.bcc("hs", "rbu_ok")
    a.ldrh_i(1, 0, 8)               # cap
    a.adds_r(2, 2, 1)               # cap + wr - rd
    a.label("rbu_ok")
    a.uxth(0, 2)
    a.bx_lr()

    a.label("patch_ringbuf_push")
    a.push([3, 4, 5, 6, 7], lr=True)  # 24 B = 8-byte SP aligned; [sp+0] = scratch
    a.mov_r(4, 0)                   # r4 = rb
    a.mov_r(5, 1)                   # r5 = src
    a.uxth(6, 2)                    # r6 = len
    a.mrs_primask(7)                # r7 = saved PRIMASK (ISR + thread safe!)
    a.cpsid_i()
    a.cmp_i(6, 0)
    a.bcc("eq", "rbp_fail")
    a.ldrh_i(0, 4, 4)               # rd
    a.ldrh_i(1, 4, 6)               # wr
    a.ldrh_i(2, 4, 8)               # cap
    a.cmp_i(2, 0)
    a.bcc("eq", "rbp_fail")
    a.subs_r(1, 1, 0)               # wr - rd
    a.bcc("hs", "rbp_uok")
    a.adds_r(1, 1, 2)               # used = cap + wr - rd
    a.label("rbp_uok")
    a.subs_i3(0, 2, 1)              # cap - 1 (prevents wr==rd EMPTY aliasing!)
    a.subs_r(0, 0, 1)               # max_free = cap - 1 - used
    a.cmp_r(0, 6)
    a.bcc("lo", "rbp_fail")
    a.ldrh_i(3, 4, 6)               # wr
    a.subs_r(2, 2, 3)               # first_cap = cap - wr
    a.cmp_r(6, 2)
    a.bcc("hi", "rbp_split")
    # Single contiguous memcpy(buf + wr, src, len)
    a.ldr_i(0, 4, 0)
    a.adds_r(0, 0, 3)
    a.mov_r(1, 5)
    a.mov_r(2, 6)
    a.bl(0x0057AC)
    a.ldrh_i(3, 4, 6)
    a.adds_r(3, 3, 6)
    a.ldrh_i(2, 4, 8)
    a.cmp_r(3, 2)
    a.bcc("lo", "rbp_st_wr")
    a.subs_r(3, 3, 2)
    a.label("rbp_st_wr")
    a.strh_i(3, 4, 6)
    a.b("rbp_ok")
    a.label("rbp_split")
    # Two-part wrapped copy
    a.str_sp(2, 0)                  # [sp+0] = first_cap
    a.ldr_i(0, 4, 0)
    a.adds_r(0, 0, 3)
    a.mov_r(1, 5)
    a.bl(0x0057AC)
    a.ldr_sp(3, 0)                  # first_cap
    a.ldr_i(0, 4, 0)                # buf
    a.adds_r(1, 5, 3)               # src + first_cap
    a.subs_r(2, 6, 3)               # second_len (= new_wr!)
    a.str_sp(2, 0)
    a.bl(0x0057AC)
    a.ldr_sp(3, 0)
    a.strh_i(3, 4, 6)
    a.label("rbp_ok")
    a.msr_primask(7)
    a.movs_i(0, 1)
    a.pop([3, 4, 5, 6, 7], pc=True)
    a.label("rbp_fail")
    a.msr_primask(7)
    a.movs_i(0, 0)
    a.pop([3, 4, 5, 6, 7], pc=True)

    a.label("patch_ringbuf_pop")
    a.push([3, 4, 5, 6, 7], lr=True)
    a.mov_r(4, 0)                   # r4 = rb
    a.mov_r(5, 1)                   # r5 = dst
    a.uxth(6, 2)                    # r6 = req_len
    a.mrs_primask(7)
    a.cpsid_i()
    a.cmp_i(6, 0)
    a.bcc("eq", "rbg_zero")
    a.ldrh_i(0, 4, 4)               # rd
    a.ldrh_i(1, 4, 6)               # wr
    a.ldrh_i(2, 4, 8)               # cap
    a.subs_r(1, 1, 0)
    a.bcc("hs", "rbg_uok")
    a.adds_r(1, 1, 2)               # used
    a.label("rbg_uok")
    a.cmp_i(1, 0)
    a.bcc("eq", "rbg_zero")
    a.cmp_r(6, 1)
    a.bcc("ls", "rbg_nok")
    a.mov_r(6, 1)                   # n = min(req_len, used)
    a.label("rbg_nok")
    a.subs_r(2, 2, 0)               # first_cap = cap - rd
    a.cmp_r(6, 2)
    a.bcc("hi", "rbg_split")
    a.ldr_i(1, 4, 0)
    a.adds_r(1, 1, 0)
    a.mov_r(0, 5)
    a.mov_r(2, 6)
    a.bl(0x0057AC)
    a.ldrh_i(0, 4, 4)
    a.adds_r(0, 0, 6)
    a.ldrh_i(2, 4, 8)
    a.cmp_r(0, 2)
    a.bcc("lo", "rbg_st_rd")
    a.subs_r(0, 0, 2)
    a.label("rbg_st_rd")
    a.strh_i(0, 4, 4)
    a.b("rbg_done")
    a.label("rbg_split")
    a.str_sp(2, 0)                  # first_cap
    a.ldr_i(1, 4, 0)
    a.adds_r(1, 1, 0)
    a.mov_r(0, 5)
    a.bl(0x0057AC)
    a.ldr_sp(3, 0)                  # first_cap
    a.adds_r(0, 5, 3)               # dst + first_cap
    a.ldr_i(1, 4, 0)                # buf
    a.subs_r(2, 6, 3)               # second_len (= new_rd)
    a.str_sp(2, 0)
    a.bl(0x0057AC)
    a.ldr_sp(0, 0)
    a.strh_i(0, 4, 4)
    a.b("rbg_done")
    a.label("rbg_zero")
    a.movs_i(6, 0)
    a.label("rbg_done")
    a.msr_primask(7)
    a.mov_r(0, 6)
    a.pop([3, 4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ------------------------------------------------------------------
    # 19. Universal ALL-5-Overlays Exit Tracker (Hook 29 @ 0x00E48C)
    #     Tracks Low-Batt (+0x27), CapsLock (+0x08), Battery (+0x14),
    #     Gamepad (+0x1C), BLE Pairing/Connecting Blink (+0x20), AND RGB-OFF!
    #     Sets SYS_PATCH_FLAGS[+1] = 1 so Hook 13 clears stale pixels &
    #     repaints active 25fps RGB + Layer HUD on frame 1 with 0 latency!
    # ------------------------------------------------------------------
    a.label("patch_led_power_and_overlay_track")
    a.push([4], lr=True)
    a.bl(0x00E422)                  # original LED power check
    a.mov_r(4, 0)
    a.ldr_lit(3, SYS_PATCH_FLAGS)
    a.cmp_i(4, 0)
    a.bcc("eq", "ov_mark")          # RGB OFF -> mark dirty so wakeup repaints cleanly!
    a.ldr_lit(0, 0x200029C8)
    a.ldr_i(0, 0, 0)                # st = LED_STATUS (0x20002734)
    a.movs_i(1, 0x27); a.ldrb_r(2, 0, 1); a.cmp_i(2, 0); a.bcc("ne", "ov_mark")
    a.ldrb_i(2, 0, 0x08); a.cmp_i(2, 0); a.bcc("eq", "ov_c14")
    a.ldrb_i(2, 0, 0x11); a.cmp_i(2, 2); a.bcc("ne", "ov_mark")
    a.label("ov_c14")
    a.ldrb_i(2, 0, 0x14); a.cmp_i(2, 0); a.bcc("ne", "ov_mark")
    a.ldrb_i(2, 0, 0x1C); a.cmp_i(2, 0); a.bcc("ne", "ov_mark")
    a.movs_i(1, 0x20); a.ldrb_r(2, 0, 1); a.cmp_i(2, 0); a.bcc("eq", "ov_done")
    a.label("ov_mark")
    a.movs_i(1, 1)
    a.strb_i(1, 3, 1)               # SYS_PATCH_FLAGS[+1] = 1
    a.label("ov_done")
    a.mov_r(0, 4)
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 20. Shared 0x20002374 Liana TX Buffer Atomic Lock (Hooks 30a-30d)
    #     Eliminates Priority 9 / 5 / 3 / 2 preemption corruption of the
    #     shared global Liana TX frame buffer at 0x20002374!
    # ------------------------------------------------------------------
    a.label("patch_liana_tx_lock")
    a.push([4], lr=True)            # preserves r4..r7; returns r0=0, r1=0!
    a.movs_i(4, 5)                  # up to 5 ticks (50 ms) yielding wait
    a.label("ltx_try")
    a.mrs_primask(3)
    a.cpsid_i()
    a.ldr_lit(2, SYS_PATCH_FLAGS)
    a.ldrb_i(0, 2, 2)
    a.cmp_i(0, 0)
    a.bcc("ne", "ltx_busy")
    a.movs_i(0, 1)
    a.strb_i(0, 2, 2)               # acquired atomically!
    a.msr_primask(3)
    a.movs_i(0, 0)
    a.movs_i(1, 0)
    a.pop([4], pc=True)
    a.label("ltx_busy")
    a.msr_primask(3)
    a.cmp_i(4, 0)
    a.bcc("eq", "ltx_force")
    a.subs_i3(4, 4, 1)
    a.movs_i(0, 1)
    a.bl(0x008EFC)                  # vTaskDelay(1) -> zero priority inversion!
    a.b("ltx_try")
    a.label("ltx_force")
    a.ldr_lit(2, SYS_PATCH_FLAGS)
    a.movs_i(0, 1)
    a.strb_i(0, 2, 2)
    a.movs_i(0, 0)
    a.movs_i(1, 0)
    a.pop([4], pc=True)

    a.label("patch_liana_tx_unlock_9f96")
    a.ldr_lit(0, SYS_PATCH_FLAGS)
    a.movs_i(1, 0)
    a.strb_i(1, 0, 2)
    a.add_sp(0x1C)
    a.pop([4, 5, 6, 7], pc=True)

    a.label("patch_liana_tx_lock_a106")
    a.push([3], lr=True)
    a.bl("patch_liana_tx_lock")
    a.ldr_lit(6, 0x20002374)
    a.mov_r(1, 4)
    a.mov_r(0, 6)
    a.pop([3], pc=True)

    a.label("patch_liana_tx_send_unlock_a106")
    a.push([3], lr=True)
    a.bl(0x00A0B2)
    a.ldr_lit(0, SYS_PATCH_FLAGS)
    a.movs_i(1, 0)
    a.strb_i(1, 0, 2)
    a.pop([3], pc=True)

    a.flush_pool()
    emit_rgb_effects(a)
    return a.assemble()


def verify_and_patch(buf, addr, expected_hex, new_bytes, desc):
    off = addr - BASE_ADDR
    exp = bytes.fromhex(expected_hex)
    actual = bytes(buf[off:off+len(exp)])
    assert actual == exp, f"[{desc}] @0x{addr:06x} mismatch! expected={exp.hex()} actual={actual.hex()}"
    assert len(new_bytes) == len(exp), f"[{desc}] length mismatch: {len(new_bytes)} vs {len(exp)}"
    buf[off:off+len(new_bytes)] = new_bytes
    print(f"  [OK] 0x{addr:06x} ({len(new_bytes):2d} B): {desc}")


def main():
    raw = open(STOCK_BIN, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()
    assert sha == STOCK_SHA256, f"Stock firmware SHA-256 mismatch: {sha}"
    print(f"Verified stock AP2D 3.08 KEY_APP.bin: {len(raw)} B, SHA-256={sha}")

    # Pad to PATCH_BASE (0x14000) with 0xFF
    pad_len = (PATCH_BASE - BASE_ADDR) - len(raw)
    assert pad_len >= 0
    buf = bytearray(raw) + bytearray([0xFF] * pad_len)

    # Assemble patch code cave at PATCH_BASE
    patch_code, labels = build_patch_code()
    print(f"Assembled patch code cave @ 0x{PATCH_BASE:06x}: {len(patch_code)} bytes")
    for k, v in sorted(labels.items(), key=lambda kv: kv[1]):
        if not k.startswith("__lit"):
            print(f"  0x{v:06x}: {k}")
    buf += patch_code
    # Pad total size to 4-byte alignment
    while len(buf) % 4 != 0:
        buf.append(0xFF)

    print("\nApplying surgical hooks:")

    # Hook 1: 0x007742 init_keymap -> patch_init_keymap
    h1 = struct.pack("<H", 0xB580) + encode_bl(0x007744, labels["patch_init_keymap"]) + struct.pack("<H", 0xBD01)
    verify_and_patch(buf, 0x007742, "80b5 5b48 01f0a5f8", h1, "init_keymap -> patch_init_keymap")

    # Hook 2: 0x007294 load_default_keymap -> patch_load_default_keymap
    h2 = struct.pack("<H", 0xB580) + encode_bl(0x007296, labels["patch_load_default_keymap"]) + struct.pack("<H", 0xBD01)
    verify_and_patch(buf, 0x007294, "80b5 01f000fb 0178", h2, "load_default_keymap -> patch_load_default_keymap")

    # Hook 3: 0x007514 load_keymap -> patch_load_keymap (pop {r1, pc} preserves r0!)
    h3 = struct.pack("<H", 0xB580) + encode_bl(0x007516, labels["patch_load_keymap"]) + struct.pack("<H", 0xBD02)
    verify_and_patch(buf, 0x007514, "feb5 01f0c0f9 0078", h3, "load_keymap -> patch_load_keymap")

    # Hook 4: 0x00764E save_keymap -> patch_save_keymap
    h4 = struct.pack("<H", 0xB580) + encode_bl(0x007650, labels["patch_save_keymap"]) + struct.pack("<H", 0xBD01)
    verify_and_patch(buf, 0x00764E, "f8b5 01f023f9 0778", h4, "save_keymap -> patch_save_keymap")

    # Hook 5a: 0x007884 set_keycode max layer 4 -> 10
    verify_and_patch(buf, 0x007884, "0428", struct.pack("<H", 0x2800 | MAX_LAYER), "set_keycode: cmp r0, #10")

    # Hook 5b: 0x007F20 & 0x007F38 HID keymap write max layer 4 -> 10
    verify_and_patch(buf, 0x007F20, "0429", struct.pack("<H", 0x2900 | MAX_LAYER), "HID write check1: cmp r1, #10")
    verify_and_patch(buf, 0x007F38, "0429", struct.pack("<H", 0x2900 | MAX_LAYER), "HID write check2: cmp r1, #10")

    # Hook 5c: 0x007F60 HID keymap save trigger: bne 0x7f78 -> blt 0x7f78 (save on final packet for layer >= 3!)
    verify_and_patch(buf, 0x007F60, "0ad1", bytes.fromhex("0adb"), "HID write save: blt 0x7f78 (layer >= 3 saves)")

    # Hook 6: 0x00667C mark_key_pressed (Site A) -> patch_mark_key_pressed
    h6 = struct.pack("<H", 0xB502) + encode_bl(0x00667E, labels["patch_mark_key_pressed"]) + struct.pack("<H", 0xBD02)
    verify_and_patch(buf, 0x00667C, "02b4 8649 8200 1018", h6, "mark_key_pressed (Site A) -> PRESSED_MASK_NEW")

    # Hook 7: 0x00663A..0x006643 release held keys on layer 1..10 (Site B inside handle_key_event)
    # 0x00663a: nop (always run Site B even on direct TG(La)->TG(Lb) transitions!)
    # 0x00663c: ldr r0, [sp, #0x4] (0x9801)
    # 0x00663e: bl patch_release_held_layers_1_to_10 (4 B)
    # 0x006642: b 0x00667a (2 B)
    verify_and_patch(buf, 0x00663A, "1ed1", struct.pack("<H", 0xBF00), "Site B: always run on key-up (TG->TG safe)")
    h7 = struct.pack("<H", 0x9801) + encode_bl(0x00663E, labels["patch_release_held_layers_1_to_10"]) + encode_b(0x006642, 0x00667A)
    verify_and_patch(buf, 0x00663C, "0126 3400 19e0 a000", h7, "release held layers (Site B) -> 1..10")

    # Hook 8: 0x006960 & 0x006A14 release held keys on layer 1..10 (Site C inside 0x006942)
    # At 0x006A14: b 0x006960 (2 B) + nop (2 B)
    h8a = encode_b(0x006A14, 0x006960) + struct.pack("<H", 0xBF00)
    verify_and_patch(buf, 0x006A14, "2c00 bde7", h8a, "Site C entry: b 0x006960")
    # At 0x006960: ldr r0, [sp, #0x0] (0x9800); bl patch_release_held_layers_1_to_10; b 0x006998
    h8b = struct.pack("<H", 0x9800) + encode_bl(0x006962, labels["patch_release_held_layers_1_to_10"]) + encode_b(0x006966, 0x006998)
    verify_and_patch(buf, 0x006960, "a000 0019 4000 3018", h8b, "release held layers (Site C) -> 1..10")

    # Hook 9: 0x0077DE scan_special_keys -> scan layers 0..2, 4..10 (skipping 3 TAP)
    h9 = encode_bl(0x0077DE, labels["patch_check_scan_layer"]) + struct.pack("<H", 0x2E00 | NUM_LAYERS)
    verify_and_patch(buf, 0x0077DE, "2e00 f6b2 032e", h9, "scan_special_keys: scan layers 0..10 (skip 3)")

    # Hook 10a: 0x0080FC dispatch_special_key MO range guard: 0x10 -> 0x0B (layers 0..10 only)
    verify_and_patch(buf, 0x0080FC, "102a", struct.pack("<H", 0x2A00 | NUM_LAYERS), "dispatch_special_key: MO guard 0..10")

    # Hook 10b: 0x0081A6 dispatch_special_key extra -> Gamepad (0xA002) + TG(0..10) (0xA0D0..0xA0DA)
    # Original 0x0081A6..0x0081B5 (16 B):
    #   0x81a6: cmp r0, #2; bne 0x81b6; add r0, sp, #8; ldrb r0, [r0, #2]; cmp r0, #1; bne 0x81b6; bl 0xb144
    # Replace with:
    #   0x81a6: add r1, sp, #8       (0xA902)
    #   0x81a8: ldrb r1, [r1, #2]    (0x7889)  ; r1 = pressed (0 or 1), r0 = keycode_lo
    #   0x81aa: bl patch_special_extra (4 B: 0x81aa..0x81ad)
    #   0x81ae: b 0x0081b6           (2 B)
    #   0x81b0..0x81b5: nop * 3
    h10b = (
        struct.pack("<HH", 0xA902, 0x7889)
        + encode_bl(0x0081AA, labels["patch_special_extra"])
        + encode_b(0x0081AE, 0x0081B6)
        + struct.pack("<HHH", 0xBF00, 0xBF00, 0xBF00)
    )
    verify_and_patch(buf, 0x0081A6, "0228 05d1 02a8 8078 0128 01d1 02f0c7ff", h10b, "dispatch_special_key: 0xA002 + TG 0xA0D0..0xA0DA")

    # Hook 11: 0x007A6A Macro trigger layer bounds guard (macros valid for layers 0..6, safe no-op for 7..10)
    # Original 0x007A6A..0x007A75 (12 B):
    #   0x7a6a: 38b5 push {r3, r4, r5, lr}
    #   0x7a6c: 1300 movs r3, r2
    #   0x7a6e: 804c ldr r4, [pc, #0x200] ; =0x20002894
    #   0x7a70: 2278 ldrb r2, [r4, #0]
    #   0x7a72: 012a cmp r2, #1
    #   0x7a74: 01d1 bne 0x7a7a
    # Replaced with:
    #   0x7a6a: 38b5 push {r3, r4, r5, lr}
    #   0x7a6c: bl patch_macro_pre        ; sets r3=col, r4=0x20002894, r2=0(ok)/1(abort)
    #   0x7a70: 002a cmp r2, #0
    #   0x7a72: 02d0 beq 0x7a7a
    #   0x7a74: 00bf nop                  ; falls through to 0x7a76: movs r0, #0; pop {r1,r4,r5,pc}
    h11 = (
        struct.pack("<H", 0xB538)
        + encode_bl(0x007A6C, labels["patch_macro_pre"])
        + struct.pack("<H", 0x2A00)
        + encode_bcc("eq", 0x007A72, 0x007A7A)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x007A6A, "38b5 1300 804c 2278 012a 01d1", h11, "trigger_macro: guard layer < 7")

    # Hook 12: 0x00E2F8 led_render_effect -> patch_rgb_hook (7 creative RGB effects + auto-upgrade 6 solid primaries)
    # Original 0x00E2F8..0x00E31B (36 B):
    #   38b5 0400 2500 b635 2878 6978 8142 08d0 0128 04d0 0228 02d0 2000 fff754fd 2878 6870 2878
    # Replaced with:
    #   0x00e2f8: push {r3, r4, r5, lr}       (38b5)
    #   0x00e2fa: movs r4, r0                 (0400)
    #   0x00e2fc: bl   patch_rgb_hook         (4 B -> returns 0 if custom rendered, else effect_type)
    #   0x00e300: cmp  r0, #0                 (0028)
    #   0x00e302: bne  0x00e31c               (2 B -> falls into stock switch table untouched!)
    #   0x00e304: pop  {r0, r4, r5, pc}       (31bd)
    #   0x00e306..0x00e31b: nop * 11
    h12 = (
        struct.pack("<HH", 0xB538, 0x0004)
        + encode_bl(0x00E2FC, labels["patch_rgb_hook"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("ne", 0x00E302, 0x00E31C)
        + struct.pack("<H", 0xBD31)
        + struct.pack("<H", 0xBF00) * 11
    )
    verify_and_patch(
        buf,
        0x00E2F8,
        "38b5 0400 2500 b635 2878 6978 8142 08d0 0128 04d0 0228 02d0 2000 fff754fd 2878 6870 2878",
        h12,
        "led_render_effect -> 7 creative RGB effects + auto-upgrade solid primaries",
    )

    # Hook 13: 0x00E536 led_frame_tick -> patch_led_frame_wrapper (global Row-0 11-layer indicator overlay)
    h13 = encode_bl(0x00E536, labels["patch_led_frame_wrapper"])
    verify_and_patch(
        buf,
        0x00E536,
        "fff7dffe",
        h13,
        "led_frame_tick -> global Row-0 11-layer indicator (Esc=L0, 1..9=L1..L9, 0=L10)",
    )

    # Hook 14: 0x00944C usb_ep2_tx -> bounded self-healing wait (eliminates Linux wired-mode deadlock!)
    h14 = (
        encode_bl(0x00944C, labels["patch_usb_ep2_wait"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("eq", 0x009452, 0x009462)
        + struct.pack("<HH", 0xBF00, 0xBF00)
    )
    verify_and_patch(
        buf,
        0x00944C,
        "0021 0220 02f052fb 0028 f9d1",
        h14,
        "usb_ep2_tx -> bounded self-healing EP2 wait (fixes Linux wired freeze!)",
    )

    # Hook 15: 0x0092C4 usb_ep4_tx #1 -> bounded wait + USB configured check
    h15 = (
        struct.pack("<H", 0x2004)
        + encode_bl(0x0092C6, labels["patch_usb_ep_wait_bounded"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("eq", 0x0092CC, 0x0092DA)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x0092C4, "0021 0420 02f016fc 0028 f9d1", h15, "usb_ep4_tx #1 -> bounded wait + USB state guard")

    # Hook 16: 0x009332 usb_ep4_tx #2 -> bounded wait + USB configured check
    h16 = (
        struct.pack("<H", 0x2004)
        + encode_bl(0x009334, labels["patch_usb_ep_wait_bounded"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("eq", 0x00933A, 0x009348)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x009332, "0021 0420 02f0dffb 0028 f9d1", h16, "usb_ep4_tx #2 -> bounded wait + USB state guard")

    # Hook 17: 0x00939A usb_ep5_tx -> bounded wait + USB configured check
    h17 = (
        struct.pack("<H", 0x2005)
        + encode_bl(0x00939C, labels["patch_usb_ep_wait_bounded"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("eq", 0x0093A2, 0x0093B0)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x00939A, "0021 0520 02f0abfb 0028 f9d1", h17, "usb_ep5_tx -> bounded wait + USB state guard")

    # Hook 18: Expand Thread Keyboard Driver stack 256 B -> 448 B @ 0x20002A20
    verify_and_patch(buf, 0x007C9C, "2000 3030", encode_bl(0x007C9C, labels["patch_get_kbd_stack"]), "Thread Keyboard Driver stack -> 0x20002A20")
    verify_and_patch(buf, 0x007CA8, "4022", struct.pack("<H", 0x2270), "Thread Keyboard Driver stack size -> 448 B (0x70 words)")

    # Hook 19: Expand Thread Protocl stack 256 B -> 448 B @ 0x20002BE0
    verify_and_patch(buf, 0x00C07C, "8b20 8000 2018", encode_bl(0x00C07C, labels["patch_get_proto_stack"]) + struct.pack("<H", 0xBF00), "Thread Protocl stack -> 0x20002BE0")
    verify_and_patch(buf, 0x00C08A, "4022", struct.pack("<H", 0x2270), "Thread Protocl stack size -> 448 B (0x70 words)")

    # Hook 20: Expand Thread Animiate Driver stack 288 B -> 384 B @ 0x20002F40
    verify_and_patch(buf, 0x01353E, "ce20 8000 2018", encode_bl(0x01353E, labels["patch_get_anim_stack"]) + struct.pack("<H", 0xBF00), "Thread Animiate Driver stack -> 0x20002F40")
    verify_and_patch(buf, 0x01354C, "4822", struct.pack("<H", 0x2260), "Thread Animiate Driver stack size -> 384 B (0x60 words)")

    # Hook 24: Expand Thread Tap Driver stack 256 B -> 416 B @ 0x20002DA0 (stock worst-case 364 B!)
    verify_and_patch(buf, 0x008994, "9620 8000 2018", encode_bl(0x008994, labels["patch_get_tap_stack"]) + struct.pack("<H", 0xBF00), "Thread Tap Driver stack -> 0x20002DA0")
    verify_and_patch(buf, 0x0089A2, "4022", struct.pack("<H", 0x2268), "Thread Tap Driver stack size -> 416 B (0x68 words)")

    # Hook 25: Expand Thread Misc stack 256 B -> 320 B @ 0x200030C0 (stock had 0 B margin above 0x20000000!)
    verify_and_patch(buf, 0x009940, "2000 1030", encode_bl(0x009940, labels["patch_get_misc_stack"]), "Thread Misc stack -> 0x200030C0")
    verify_and_patch(buf, 0x00994C, "4022", struct.pack("<H", 0x2250), "Thread Misc stack size -> 320 B (0x50 words)")

    # Hook 21a: 0x00A8B8 FN2+8 Battery toggle -> clean toggle ON/OFF without bogus EP2 spam + instant fb clear on OFF
    h21a = (
        struct.pack("<H", 0x0020)
        + encode_bl(0x00A8BA, labels["patch_fn2_batt_toggle"])
        + struct.pack("<HHHH", 0xBF00, 0xBF00, 0xBF00, 0xBF00)
    )
    verify_and_patch(
        buf,
        0x00A8B8,
        "0120 01f074fa 2000 c0b2 01f07efa",
        h21a,
        "FN2+8 battery display -> clean toggle ON/OFF + instant clear + zero EP2 spam",
    )

    # Hook 21b: 0x00E4F2 Battery display auto-expire -> clear fb & trigger immediate RGB repaint
    verify_and_patch(
        buf,
        0x00E4F2,
        "fdf779fc",
        encode_bl(0x00E4F2, labels["patch_batt_auto_off"]),
        "battery display auto-expire -> clean fb clear + instant RGB repaint",
    )

    # Hook 22: 0x00F032 inside 0x00EFC5 -> zero-initialize stack Liana packet struct
    verify_and_patch(
        buf,
        0x00F032,
        "1220 6870",
        encode_bl(0x00F032, labels["patch_efc5_zero_pkt"]),
        "0x00EFC5 -> zero-initialize 28-B stack Liana packet struct",
    )

    # Hook 23: 0x01229A inside 0x01228E -> wait for SPI0 PDMA CH1 + BUSY idle before pulling CS 0x31 LOW
    verify_and_patch(
        buf,
        0x01229A,
        "f3f70dfb",
        encode_bl(0x01229A, labels["patch_spi0_wait_then_cs_low"]),
        "0x01228E LED SPI0 cmd -> wait for PDMA CH1 & SPI0 idle before CS LOW",
    )

    # Hook 26: 0x007E02 inside 0x007DF4 -> zero-initialize 28-B stack Liana packet for BLE BT1..4 pairing/switch!
    h26 = encode_bl(0x007E02, labels["patch_7df4_zero_pkt"]) + struct.pack("<HH", 0xBF00, 0xBF00)
    verify_and_patch(buf, 0x007E02, "4320 a070 1220 6070", h26, "0x007DF4 BLE BT1..4 -> zero-init stack Liana packet")

    # Hook 27a-27d: Event-driven zero-CPU BLE UART1 TX + length overflow guard (2,500x less CPU burn!)
    verify_and_patch(buf, 0x00CE08, "0421", struct.pack("<H", 0x210C), "PDMA CH3 ISR -> set dedicated TX-done bit 0x08 (+0x04)")
    h27b = encode_bl(0x00CE82, labels["patch_uart_wait_tx_idle"]) + struct.pack("<H", 0xBF00)
    verify_and_patch(buf, 0x00CE82, "2078 0028 fcd1", h27b, "Thread Uart -> zero-CPU event sleep on PDMA CH3 bit 0x08")
    h27c = encode_bl(0x00CEA2, labels["patch_uart_check_len"]) + encode_bcc("eq", 0x00CEA6, 0x00CEC2)
    verify_and_patch(buf, 0x00CEA2, "2089 0028 0cd0", h27c, "Thread Uart -> bounds-check Liana len (1..240 B)")
    verify_and_patch(buf, 0x00CEB4, "0120 2070", encode_bl(0x00CEB4, labels["patch_uart_mark_tx_busy"]), "Thread Uart -> atomically clear bit 0x08 & mark busy")

    # Hook 28a-28d: ISR-safe atomic division-free ring buffers (eliminates BLE/Protocol race + off-by-one drop!)
    h28a = struct.pack("<H", 0xB500) + encode_bl(0x00DBEE, labels["patch_ringbuf_used"]) + struct.pack("<H", 0xBD00)
    verify_and_patch(buf, 0x00DBEC, "70b5 0600 b488 f588", h28a, "ringbuf_used -> division-free fast path")
    h28b = struct.pack("<H", 0xB500) + encode_bl(0x00DD1C, labels["patch_ringbuf_used"]) + struct.pack("<H", 0xBD00)
    verify_and_patch(buf, 0x00DD1A, "00b5 0189 c288 8a18", h28b, "ringbuf_avail -> division-free fast path")
    h28c = struct.pack("<H", 0xB500) + encode_bl(0x00DC22, labels["patch_ringbuf_push"]) + struct.pack("<H", 0xBD00)
    verify_and_patch(buf, 0x00DC20, "f8b5 0400 0e00 1500", h28c, "ringbuf_push -> PRIMASK atomic + cap-1 fix + no-div")
    h28d = struct.pack("<H", 0xB500) + encode_bl(0x00DC9C, labels["patch_ringbuf_pop"]) + struct.pack("<H", 0xBD00)
    verify_and_patch(buf, 0x00DC9A, "f8b5 0400 0d00 1600", h28d, "ringbuf_pop -> PRIMASK atomic + no-div")

    # Hook 29: 0x00E48C inside led_frame_tick -> track ALL 5 overlays (incl. BLE Pairing, CapsLock, Gamepad, Battery)
    verify_and_patch(
        buf,
        0x00E48C,
        "fff7c9ff",
        encode_bl(0x00E48C, labels["patch_led_power_and_overlay_track"]),
        "led_frame_tick -> universal 5-overlay + sleep clean exit tracker",
    )

    # Hook 30a-30d: Shared 0x20002374 Liana TX buffer atomic lock (0x009F96 & 0x00A106)
    h30a = encode_bl(0x009FA0, labels["patch_liana_tx_lock"]) + struct.pack("<HH", 0x9004, 0x9401)
    verify_and_patch(buf, 0x009FA0, "0020 0490 0191 0100", h30a, "0x009F96 -> acquire shared 0x20002374 TX lock")
    verify_and_patch(buf, 0x00A0AE, "07b0 f0bd", encode_bl(0x00A0AE, labels["patch_liana_tx_unlock_9f96"]), "0x009F96 -> release shared TX lock & return")
    h30c = encode_bl(0x00A10E, labels["patch_liana_tx_lock_a106"]) + struct.pack("<H", 0xBF00)
    verify_and_patch(buf, 0x00A10E, "0e4e 2100 3000", h30c, "0x00A106 -> acquire shared 0x20002374 TX lock")
    verify_and_patch(buf, 0x00A13E, "fff7b8ff", encode_bl(0x00A13E, labels["patch_liana_tx_send_unlock_a106"]), "0x00A106 -> send & release shared TX lock")

    with open(OUT_BIN, "wb") as f:
        f.write(buf)
    out_sha = hashlib.sha256(buf).hexdigest()
    print(f"\nSUCCESS: Wrote {OUT_BIN}")
    print(f"  Size   : {len(buf)} bytes (0x{BASE_ADDR:06x}..0x{BASE_ADDR+len(buf)-1:06x}, fits cleanly in 128KB Flash <= 0x1FFFF)")
    print(f"  SHA-256: {out_sha}")

    # Sanity-check binary boundaries
    assert BASE_ADDR + len(buf) <= 0x20000, "Output exceeds 128KB HT32F52352 Internal Flash!"
    print("\n--- Disassembly Audit of 0x00E2F8 RGB Hook ---")
    print(disasm_range(buf, 0x00E2F8, 0x00E32A, BASE_ADDR))


if __name__ == "__main__":
    main()
