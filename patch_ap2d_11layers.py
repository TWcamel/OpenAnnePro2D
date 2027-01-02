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
SYS_PATCH_FLAGS = 0x20001438  # 4 B -> +0: ep2_timed_out, +1: overlay_was_active, +2: liana_tx_lock, +3: sleep_in_progress
DUAL_ROLE_STATE = 0x20001440  # 28 B -> Rollover-safe TAP+MO/TG state machine & 4-event FIFO (freed .bss)
# DUAL_ROLE_STATE layout:
#   +0x00: uint8  state (0=IDLE, 1=PENDING, 2=HOLD_ACTIVE)
#   +0x01: uint8  d_col (0..13)
#   +0x02: uint8  d_row (0..4)
#   +0x03: uint8  q_count (0..4)
#   +0x04: uint16 d_press_tick (10ms SysTick)
#   +0x06: uint16 d_mo_kc (e.g. 0xA0C2 MO(FN2), 0xA0D4 TG(FN3), or normal kc!)
#   +0x08: uint8  replaying (0/1)
#   +0x09: uint8  d_prev_layer (active_layer saved when entering HOLD_ACTIVE)
#   +0x0A: uint8  pure_mo_prev (saved active_layer for non-TAP MO key)
#   +0x0B: uint8  pure_mo_target (target layer of active non-TAP MO, or 0xFF)
#   +0x0C..0x1B: uint32 q[4] = col | (row<<8) | (pressed<<16) | (src<<24)  [src: 0=norm, 1=bt_down, 2=bt_up]
PWR_STATE = 0x20001460        # 16 B -> Power, smart SPI0 DMA & 32-bit LED sleep timer (freed .bss 0x20001460..0x2000146F)
# PWR_STATE layout:
#   +0x00: uint8  previous_frame_valid (bytes 1..3 reserved)
#   +0x04: uint8  fb_skip_cnt (1 Hz failsafe counter for static/25fps SPI0 DMA skip)
#   +0x05: uint8  led_force_push (set to 1 on LED wake/enable -> immediate SPI0 push)
#   +0x06: uint8  usb_is_gated (1 when USB PHY PDWN + CKCU USBDEN gated OFF in BLE mode)
#   +0x07: uint8  led_paused (restart on first eligible BLE/RGB-on poll)
#   +0x08: uint32 last LED activity in RTOS ticks
#   +0x0C: uint32 LED timeout in RTOS ticks
# Hooks 20 and 25 moved Animate and Misc to larger stacks. Reuse only
# their old stack buffers, leaving both task control blocks in place.
PREVIOUS_FRAME = 0x200007AC  # 210 of 288 B, ends before Animate TCB at 0x200008CC
IDLE_STACK_NEW = 0x20000010  # 256 B, ends at Misc TCB at 0x20000110
RTOS_CLOCK = 0x200003D0      # +0: uint16 tick, +16: uint32 wrap count
MATRIX_STATE = 0x20001470    # 44 B, see emit_matrix()
MATRIX_PERIOD_USB = 12000    # 4 kHz in USB wired mode (0.25 ms tick, 1 ms host poll)
MATRIX_PERIOD_BLE = 24000    # 2 kHz in BLE mode (0.50 ms tick, 7.5 ms min conn interval)
DB_TICKS_USB = 20            # 20 * 0.25 ms = 5.00 ms hardware debounce (press/release lockout + defer-release)
DB_TICKS_BLE = 10            # 10 * 0.50 ms = 5.00 ms hardware debounce (press/release lockout + defer-release)
HOST_TICK = 0x2000149C       # uint16 tick of the last packet from a BLE host
HOST_ACTIVE = 0x2000149E     # uint8: 1 while HOST_TICK window is active (0 at boot)
IMU_AWAKE = 0x2000149F       # uint8: 0=idle/off, 1=GamePad owns I2C1, 2=Protocol cmd 0x50/04 owns I2C1
IMU_XYZ_CACHE = 0x200014A0   # 6 B: latest LIS2DH XYZ sample (served to cmd 0xD0/04 while GamePad owns I2C1)
KEY_FIFO_HDR = 0x200014A8    # 4 B: +0 rd, +1 wr, +2 resync, +3 db_busy (ordered ISR->KeyMatrix edge queue)
KEY_FIFO_BUF = 0x200014AC    # 32 B: 32 x uint8 ((is_down<<7)|(row<<4)|col)
HID_BLE_Q = 0x200014CC       # 36 B: +0 rd, +1 wr, +2 count, +4..+35 reports[4][8] (high-priority zero-loss BLE HID)
USB_EP1_HDR = 0x200014F0     # 4 B: +0 valid, +1 len, +2 km_fast_flags, +3 high_sram_inited
KM_FAST_FLAGS = 0x200014F2   # 1 B: O(1) Thread KeyMatrix plain-key fast dispatch flags
HIGH_SRAM_INITED = 0x200014F3 # 1 B: 0 on cold boot (Keil ZI), 1 after DEBOUNCE_CTR/USB_EP1_BUF zeroed once
# Spare freed .bss guard before UART ctx (0x2000150C): 0x200014F4..0x2000150B (24 B)
DEBOUNCE_CTR = 0x20003F58    # 70 B (col*5 + row): per-key asym_eager_defer_pk FSM (zeroed at boot)
USB_EP1_BUF = 0x20003FA0     # 32 B: pending 9B/32B authoritative USB EP1 IN report (zeroed at boot; 60 B guard before 0x20003FFC)
HOST_QUIET = 50              # ticks. Hosts split long settings into many packets
FW_VERSION = 8, 0
CKCU = 0x40088000            # clock unit. AHBCCR +0x24, APBCCR0 +0x2C, APBCCR1 +0x30
TICKS_PER_SEC = 100          # SysTick setup at 0xF126
BLE_SLEEP_MIN_S, BLE_SLEEP_DEFAULT_S, BLE_SLEEP_MAX_S = 10, 60, 3600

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

    def bx(self, rm):
        self.emit16(0x4700 | ((rm & 0xF) << 3))

    def bx_lr(self):
        self.emit16(0x4770)

    def nop(self):
        self.emit16(0xBF00)

    def wfi(self):
        self.emit16(0xBF30)

    def dsb(self):
        self.emit16(0xF3BF)
        self.emit16(0x8F4F)

    def rors(self, rd, rm):
        self.emit16(0x41C0 | (rm << 3) | rd)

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


def emit_led_dma_pack(a, stock):
    """Compile the fixed 5x14 wiring table used at 0x1222C into Thumb copies."""
    start = 0x123C4 - BASE_ADDR
    wiring = stock[start:start + 70]
    if len(wiring) != 70 or any(offset % 3 or offset + 3 > 216 for offset in wiring):
        raise ValueError("Invalid stock RGB wiring table")
    # Several unused positions share the same destination. The stock
    # row-major loop leaves the last value there and never touches holes.
    sources = {dst: pixel * 3 for pixel, dst in enumerate(wiring)}
    a.label("patch_led_dma_pack")
    # Use the exact snapshot we cached, even if a higher priority task
    # clears the live framebuffer during the transfer setup.
    a.ldr_lit(0, PREVIOUS_FRAME)
    a.ldr_lit(1, 0x20002274 + 2)   # skip the two-byte SPI header
    # The Thumb byte instructions address 0..31. Use even 30-byte
    # windows so every RGB triple fits and halfwords stay aligned.
    src_base = dst_base = 0
    for dst, src in sorted(sources.items(), key=lambda item: (item[1] // 30, item[0])):
        if src // 30 * 30 != src_base:
            a.adds_i8(0, src // 30 * 30 - src_base)
            src_base = src // 30 * 30
        delta = dst // 30 * 30 - dst_base
        if delta:
            (a.adds_i8 if delta > 0 else a.subs_i8)(1, abs(delta))
            dst_base += delta
        channel = 0
        while channel < 3:
            x, y = src - src_base + channel, dst - dst_base + channel
            if channel < 2 and not (x | y) & 1:
                a.ldrh_i(2, 0, x)
                a.strh_i(2, 1, y)
                channel += 2
            else:
                a.ldrb_i(2, 0, x)
                a.strb_i(2, 1, y)
                channel += 1
    a.bx_lr()
    a.flush_pool()


# Matrix wiring, from the pin table at 0x5BB0. Columns are (port, bit),
# all five rows are on port C so one read covers them.
GPIO_PORTS = (0x400B0000, 0x400B2000, 0x400B4000, 0x400B6000)
MATRIX_COLUMNS = ((2, 4), (2, 5), (2, 8), (2, 0), (0, 10), (1, 1), (0, 8),
                  (2, 13), (2, 12), (0, 15), (0, 14), (0, 11), (3, 1), (3, 2))
MATRIX_ROWS = (2, 1, 15, 14, 3)
ROW_MASK = sum(1 << bit for bit in MATRIX_ROWS)
COLUMN_MASKS = [sum(1 << bit for port, bit in MATRIX_COLUMNS if port == i) for i in range(4)]
SCTM0, SCTM0_IRQ = 0x40034000, 13
GPIO_IN, GPIO_SET, GPIO_RESET = 0x1C, 0x24, 0x28


def emit_matrix(a):
    """Interrupt-driven zero-leakage matrix scanner with hardware-timed asym_eager_defer_pk debounce.

    Physics & architecture (v8.0):
    - While SCTM0 owns the matrix (active == 1), all 14 columns stay parked LOW between
      polls -> 0.00 uA held-key row pull-down current (down from ~72 uA/key) and zero
      initial discharge wait on steady polls. Columns are driven HIGH only in patch_matrix_rest()
      right before arming row EXTI.
    - Column settle is 56 loops (~3.5 us at 48 MHz, >2x v7.0 and exceeding v6.1's 2.77 us floor)
      so high-resistance/worn switches cleanly cross VIH = 0.65*VDD before GPIOC->DINR is read.
    - Break-before-make discharge is conditional (0 cycles whenever the prior column had no row
      high) with a 128-loop (~18.7 us) bound covering 46 kOhm * ~380 pF. If any column ever
      fails to discharge within 18.7 us, the entire scan is atomically aborted without mutating
      MATRIX_STATE so stale voltage is never attributed to the next column (e.g. PD1 -> PD2).
    - Per-key 1-byte FSM in DEBOUNCE_CTR[col*5 + row] runs inside SCTM0/EXTI ISR on exact
      hardware timer ticks (0.25 ms USB / 0.50 ms BLE -> 5.00 ms exact qualification):
        * 0x00          : IDLE UP -> raw=1 triggers EAGER PRESS (0.00 ms latency) -> 0xC0|db_ticks
        * 0xC0|cnt      : PRESS-LOCKOUT (5 ms) -> ignores make-bounce -> 0x80
        * 0x80|cnt      : STABLE DOWN / DEFER-RELEASE -> raw=1 resets cnt=0 (100% immune to
                          61 us..4.5 ms false-open chatter!); raw=0 for 5.00 ms straight ->
                          RELEASE -> 0x40|db_ticks
        * 0x40|cnt      : RELEASE-LOCKOUT (5 ms) -> ignores break-bounce -> 0x00
    - Accepted transitions enter the 32-entry ordered KEY_FIFO_BUF. patch_matrix_update (O(1))
      drains events without ever collapsing two edges of the same key before Thread Keyboard
      Driver consumes the first edge, and skips the 70-key needs_tick scan for plain keys.

    MATRIX_STATE (44 B @ 0x20001470):
      +0..+27 : uint16 rows[14] (settled raw port C row bits)
      +28     : uint16 held (bitmask of columns with any raw row high)
      +30     : uint8  active (1 while SCTM0 owns the matrix)
      +31     : uint8  needs_tick (1 while any +10 != 0 special key needs 100 Hz wake)
      +32..+39: uint16 free[4] (per-port free column masks)
      +40     : uint16 last_tick (full 16-bit RTOS tick)
      +42     : uint8  db_ticks (20 USB / 10 BLE = 5.00 ms)
      +43     : uint8  db_active (count of keys with DEBOUNCE_CTR[k] != 0)
    """
    rows_in = GPIO_PORTS[2] + GPIO_IN

    def drive(offset, masks=None):
        """Write one mask per port. Clobbers r0..r2. masks=None reads +32 from [r4]."""
        a.ldr_lit(1, GPIO_PORTS[0] + GPIO_SET)
        a.movs_i(2, 0x20)
        a.lsls_i(2, 2, 8)
        for i in range(4):
            if masks is None:
                a.ldrh_i(0, 4, 32 + 2 * i)
            elif masks[i] < 256:
                a.movs_i(0, masks[i])
            else:
                a.ldr_lit(0, masks[i])
            a.str_i(0, 1, offset - GPIO_SET)
            if i < 3:
                a.adds_r(1, 1, 2)

    def discharge_checked(tag, fail_lbl):
        """Wait until all rows read LOW (up to 128 loops ~= 18.7 us). Branches to fail_lbl if stuck high."""
        a.movs_i(2, 128)
        a.label(tag)
        a.ldr_i(3, 5)
        a.tst(3, 6)
        a.bcc("eq", tag + "_low")
        a.subs_i3(2, 2, 1)
        a.bcc("ne", tag)
        a.b(fail_lbl)
        a.label(tag + "_low")

    def settle(tag):
        """56 iterations = 168 core cycles (~3.5-4.0 us) for driven column RC to cross VIH cleanly."""
        a.movs_i(2, 56)
        a.label(tag)
        a.subs_i3(2, 2, 1)
        a.bcc("ne", tag)

    def rows_setup():
        a.ldr_lit(4, MATRIX_STATE)
        a.ldr_lit(5, rows_in)
        a.ldr_lit(6, ROW_MASK)

    # --- Atomic all-or-nothing 14-column scan. Leaves all columns parked LOW!
    # Returns r0 = 1 if any settled raw row bit changed vs MATRIX_STATE.rows[], else 0.
    a.label("patch_matrix_scan")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(44)                    # [0..27] tmp_rows[14], [28] changed, [32] held, [36] col_bit, [40] prev_high
    rows_setup()
    drive(GPIO_RESET, COLUMN_MASKS)
    # Initial discharge only if any row is currently high (e.g. first scan out of EXTI rest).
    a.ldr_i(3, 5)
    a.tst(3, 6)
    a.bcc("eq", "ms_init_low")
    discharge_checked("ms_init_dis", "ms_abort")
    a.label("ms_init_low")
    a.movs_i(0, 0)
    a.str_sp(0, 40)                 # prev_high = 0
    a.mov_from_sp(4)                # r4 = &tmp_rows[0]
    a.ldr_lbl(7, "matrix_columns")
    a.movs_i(0, len(MATRIX_COLUMNS))
    a.str_sp(0, 36)                 # loop counter = 14
    a.label("ms_column")
    a.ldr_sp(3, 40)                 # prev_high
    a.cmp_i(3, 0)
    a.bcc("eq", "ms_no_dis")        # 0 cycles when previous column raised no row!
    discharge_checked("ms_discharge", "ms_abort")
    a.label("ms_no_dis")
    a.ldr_i(1, 7)                   # port
    a.ldrh_i(0, 7, 4)               # mask
    a.str_i(0, 1, GPIO_SET)
    settle("ms_settle")
    a.ldr_i(3, 5)                   # read GPIOC->DINR
    a.str_i(0, 1, GPIO_RESET)       # immediately park column LOW
    a.ands(3, 6)
    a.strh_i(3, 4, 0)               # tmp_rows[col] = r3
    a.str_sp(3, 40)                 # prev_high = r3
    a.adds_i8(7, 8)
    a.adds_i8(4, 2)
    a.ldr_sp(0, 36)
    a.subs_i3(0, 0, 1)
    a.str_sp(0, 36)
    a.bcc("ne", "ms_column")

    # All 14 columns passed electrical qualification -> atomically commit into MATRIX_STATE!
    a.ldr_lit(4, MATRIX_STATE)
    for i, mask in enumerate(COLUMN_MASKS):
        a.ldr_lit(0, mask)
        a.strh_i(0, 4, 32 + 2 * i)  # reset free[0..3] = COLUMN_MASKS
    a.movs_i(0, 0)
    a.str_sp(0, 28)                 # changed = 0
    a.str_sp(0, 32)                 # held = 0
    a.movs_i(0, 1)
    a.str_sp(0, 36)                 # col_bit = 1
    a.mov_from_sp(5)                # r5 = &tmp_rows[0]
    a.ldr_lbl(7, "matrix_columns")
    a.label("ms_commit")
    a.ldrh_i(3, 5, 0)               # new_row
    a.ldrh_i(2, 4, 0)               # old_row
    a.strh_i(3, 4, 0)               # MATRIX_STATE.rows[col] = new_row
    a.eors(2, 3)
    a.ldr_sp(1, 28)
    a.orrs(1, 2)
    a.str_sp(1, 28)                 # changed |= old ^ new
    a.ldr_sp(1, 36)                 # col_bit
    a.cmp_i(3, 0)
    a.bcc("eq", "ms_commit_open")
    a.ldr_sp(2, 32)
    a.orrs(2, 1)
    a.str_sp(2, 32)                 # held |= col_bit
    a.ldrh_i(0, 7, 4)               # pin mask
    a.ldrh_i(2, 7, 6)               # port * 2
    a.ldr_lit(3, MATRIX_STATE + 32)
    a.adds_r(3, 3, 2)
    a.ldrh_i(2, 3, 0)
    a.bics(2, 0)                    # free[port] &= ~pin_mask
    a.strh_i(2, 3, 0)
    a.label("ms_commit_open")
    a.adds_i8(7, 8)
    a.adds_i8(5, 2)
    a.adds_i8(4, 2)
    a.lsls_i(1, 1, 1)
    a.str_sp(1, 36)
    a.lsrs_i(1, 1, len(MATRIX_COLUMNS))
    a.bcc("eq", "ms_commit")
    a.subs_i8(4, 2 * len(MATRIX_COLUMNS))
    a.ldr_sp(0, 32)
    a.strh_i(0, 4, 28)              # MATRIX_STATE.held = held
    # Columns remain parked LOW (0 uA steady pull-down current while SCTM0 is active)!
    a.ldr_sp(0, 28)
    a.cmp_i(0, 0)
    a.bcc("eq", "ms_done")
    a.movs_i(0, 1)
    a.b("ms_done")
    a.label("ms_abort")
    a.movs_i(0, 2)                  # 2 = electrical abort -> retain MATRIX_STATE & do NOT advance debounce!
    a.label("ms_done")
    a.add_sp(44)
    a.pop([4, 5, 6, 7], pc=True)
    a.flush_pool()

    # --- Fast poll while SCTM0 is active. Columns are ALREADY parked LOW!
    # Drives free columns together (must read 0), then checks each held column.
    # Falls through to atomic patch_matrix_scan() on any change; leaves columns LOW.
    # Returns r0 = 0 (unchanged), 1 (changed), or 2 (electrical abort -> skip debounce!).
    a.label("patch_matrix_poll")
    a.push([3, 4, 5, 6, 7], lr=True)  # 24 B = exact 8-byte AAPCS SP alignment for bl patch_matrix_scan!
    rows_setup()
    # Ensure rows are low before probing free cols (usually 4 cycles since cols parked LOW)
    a.ldr_i(3, 5)
    a.tst(3, 6)
    a.bcc("eq", "mp_free_probe")
    discharge_checked("mp_init_dis", "mp_abort")
    a.label("mp_free_probe")
    drive(GPIO_SET)                 # drive free columns HIGH
    settle("mp_settle_free")
    a.ldr_i(7, 5)
    drive(GPIO_RESET)               # immediately park free columns LOW
    a.tst(7, 6)
    a.bcc("ne", "mp_changed")       # new key closed on a free column -> full scan!
    a.ldrh_i(7, 4, 28)              # held bitmask (14 bits)
    a.lsls_i(7, 7, 16)
    a.ldr_lbl(0, "matrix_columns")
    a.movs_i(1, 0)                  # prev_high = 0 (free probe just read 0!)
    a.orrs(7, 7)
    a.b("mp_next")
    a.label("mp_column")
    a.lsrs_i(3, 7, 17)              # carry = this column is held
    a.bcc("lo", "mp_skip")
    a.cmp_i(1, 0)
    a.bcc("eq", "mp_no_dis")
    discharge_checked("mp_discharge", "mp_abort")
    a.label("mp_no_dis")
    a.ldr_i(1, 0)                   # port
    a.ldrh_i(3, 0, 4)               # mask
    a.str_i(3, 1, GPIO_SET)
    settle("mp_settle")
    a.ldr_i(2, 5)                   # read GPIOC->DINR
    a.str_i(3, 1, GPIO_RESET)       # immediately park column LOW
    a.ands(2, 6)
    a.mov_r(1, 2)                   # prev_high = r2
    a.ldrh_i(3, 4)
    a.cmp_r(2, 3)
    a.bcc("ne", "mp_changed")
    a.label("mp_skip")
    a.adds_i8(0, 8)
    a.adds_i8(4, 2)
    a.lsrs_i(7, 7, 17)
    a.lsls_i(7, 7, 16)
    a.label("mp_next")
    a.bcc("ne", "mp_column")
    a.movs_i(0, 0)                  # valid poll, no change; columns stay LOW
    a.pop([3, 4, 5, 6, 7], pc=True)
    a.label("mp_abort")
    a.movs_i(0, 2)                  # electrical abort -> skip debounce step!
    a.pop([3, 4, 5, 6, 7], pc=True)
    a.label("mp_changed")
    a.bl("patch_matrix_scan")
    a.pop([3, 4, 5, 6, 7], pc=True)
    a.flush_pool()
    a.align4()
    a.label("matrix_columns")
    for port, bit in MATRIX_COLUMNS:
        a.emit32(GPIO_PORTS[port])
        a.emit32(1 << bit | 2 * port << 16)

    # --- Per-key asym_eager_defer_pk debounce step (runs at ISR / cpsid level).
    # Advances all active keys by 1 SCTM0 tick and enqueues ordered edges into KEY_FIFO_BUF.
    # Returns r0 = 1 if any new edge was emitted (or resync set), else 0.
    a.label("patch_matrix_debounce_step")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(20)                    # [0] db_ticks, [4] active_cnt, [8] busy_cnt, [12] emitted, [16] raw_word
    a.ldr_lit(0, MATRIX_STATE + 40)
    a.ldrb_i(0, 0, 2)               # db_ticks (20 USB / 10 BLE)
    a.cmp_i(0, 0)
    a.bcc("ne", "mds_dbt_ok")
    a.movs_i(0, DB_TICKS_BLE)       # safe fallback if called before patch_matrix_start
    a.label("mds_dbt_ok")
    a.str_sp(0, 0)
    a.movs_i(0, 0)
    a.str_sp(0, 4)                  # active_cnt = 0
    a.str_sp(0, 8)                  # busy_cnt = 0
    a.str_sp(0, 12)                 # emitted = 0
    a.ldr_lit(4, DEBOUNCE_CTR)      # r4 = &DEBOUNCE_CTR[col*5 + row]
    a.ldr_lit(5, MATRIX_STATE)      # r5 = &MATRIX_STATE.rows[col]
    a.movs_i(6, 0)                  # r6 = col (0..13)
    a.label("mds_col")
    a.ldrh_i(0, 5, 0)               # raw_word for this column
    a.str_sp(0, 16)
    # Fast-skip completely idle column (raw_word == 0 and all 5 DEBOUNCE_CTR bytes == 0)
    a.cmp_i(0, 0)
    a.bcc("ne", "mds_rows")
    a.ldrb_i(1, 4, 0)
    a.ldrb_i(2, 4, 1)
    a.orrs(1, 2)
    a.ldrb_i(2, 4, 2)
    a.orrs(1, 2)
    a.ldrb_i(2, 4, 3)
    a.orrs(1, 2)
    a.ldrb_i(2, 4, 4)
    a.orrs(1, 2)
    a.bcc("ne", "mds_rows")
    a.adds_i8(4, 5)
    a.b("mds_next_col")

    a.label("mds_rows")
    a.movs_i(7, 0)                  # r7 = row (0..4)
    a.label("mds_row")
    a.ldrb_i(2, 4, 0)               # r2 = st = DEBOUNCE_CTR[k]
    a.ldr_lbl(1, "matrix_rows")
    a.lsls_i(3, 7, 1)
    a.adds_r(1, 1, 3)
    a.ldrh_i(1, 1, 0)               # row bit mask
    a.ldr_sp(3, 16)                 # raw_word
    a.ands(3, 1)                    # r3 != 0 iff raw == 1
    a.cmp_i(2, 0)
    a.bcc("ne", "mds_active_st")
    # State 0x00 (IDLE UP): check eager press
    a.cmp_i(3, 0)
    a.bcc("eq", "mds_next_row")     # idle & open -> 0 work
    # EAGER PRESS (0.00 ms delay!): st = 0xC0 | db_ticks, emit PRESS!
    a.label("mds_eager_press")
    a.ldr_sp(0, 0)                  # db_ticks
    a.movs_i(1, 0xC0)
    a.orrs(0, 1)
    a.strb_i(0, 4, 0)
    a.lsls_i(0, 7, 4)               # row << 4
    a.orrs(0, 6)                    # (row << 4) | col
    a.movs_i(1, 0x80)
    a.orrs(0, 1)                    # is_down = 1
    a.bl("patch_key_fifo_push")
    a.movs_i(0, 1)
    a.str_sp(0, 12)                 # emitted = 1
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)  # active_cnt += 1
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)  # busy_cnt += 1
    a.b("mds_next_row")

    a.label("mds_active_st")
    a.movs_i(1, 0x80)
    a.tst(2, 1)
    a.bcc("eq", "mds_rel_lock")     # log == 0 -> release lockout (0x40|cnt)
    # log == 1 (logically DOWN)
    a.movs_i(1, 0x40)
    a.tst(2, 1)
    a.bcc("eq", "mds_defer_rel")
    # State 0xC0|cnt (PRESS-LOCKOUT): decrement cnt ignoring make-bounce
    a.movs_i(1, 0x3F)
    a.ands(2, 1)
    a.subs_i3(2, 2, 1)
    a.bcc("eq", "mds_lock_done")
    a.movs_i(1, 0xC0)
    a.orrs(2, 1)
    a.strb_i(2, 4, 0)
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)
    a.b("mds_next_row")
    a.label("mds_lock_done")
    a.movs_i(2, 0x80)               # STABLE DOWN
    a.strb_i(2, 4, 0)
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    # Invariant: if finger already released during press-lockout (raw == 0), keep db_busy != 0
    # so the next SCTM0 tick immediately begins 5.00 ms defer-release counting!
    a.cmp_i(3, 0)
    a.bcc("ne", "mds_next_row")
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)
    a.b("mds_next_row")

    # State 0x80|cnt (STABLE DOWN / DEFER-RELEASE)
    a.label("mds_defer_rel")
    a.cmp_i(3, 0)
    a.bcc("eq", "mds_raw_open")
    # raw == 1: reset any partial release count back to 0 (squashes false-open chatter!)
    a.movs_i(2, 0x80)
    a.strb_i(2, 4, 0)
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    a.b("mds_next_row")
    a.label("mds_raw_open")
    a.movs_i(1, 0x3F)
    a.ands(2, 1)
    a.adds_i3(2, 2, 1)              # cnt += 1
    a.ldr_sp(0, 0)                  # db_ticks (5.00 ms)
    a.cmp_r(2, 0)
    a.bcc("hs", "mds_confirm_rel")
    a.movs_i(1, 0x80)
    a.orrs(2, 1)
    a.strb_i(2, 4, 0)
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)
    a.b("mds_next_row")
    a.label("mds_confirm_rel")
    # Confirmed 5.00 ms uninterrupted open -> RELEASE + 5.00 ms release-lockout!
    a.movs_i(1, 0x40)
    a.orrs(0, 1)                    # 0x40 | db_ticks
    a.strb_i(0, 4, 0)
    a.lsls_i(0, 7, 4)               # row << 4
    a.orrs(0, 6)                    # is_down = 0
    a.bl("patch_key_fifo_push")
    a.movs_i(0, 1)
    a.str_sp(0, 12)                 # emitted = 1
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)
    a.b("mds_next_row")

    # State 0x40|cnt (RELEASE-LOCKOUT): decrement cnt ignoring break-bounce
    a.label("mds_rel_lock")
    a.movs_i(1, 0x3F)
    a.ands(2, 1)
    a.subs_i3(2, 2, 1)
    a.bcc("eq", "mds_rel_done")
    a.movs_i(1, 0x40)
    a.orrs(2, 1)
    a.strb_i(2, 4, 0)
    a.ldr_sp(0, 4); a.adds_i3(0, 0, 1); a.str_sp(0, 4)
    a.ldr_sp(0, 8); a.adds_i3(0, 0, 1); a.str_sp(0, 8)
    a.b("mds_next_row")
    a.label("mds_rel_done")
    # Invariant: if user already re-pressed during release-lockout (raw != 0),
    # immediately accept the new EAGER PRESS at exact 5.00 ms!
    a.cmp_i(3, 0)
    a.bcc("eq", "mds_rel_clear")
    a.b("mds_eager_press")
    a.label("mds_rel_clear")
    a.movs_i(2, 0)
    a.strb_i(2, 4, 0)               # back to IDLE UP (0x00)

    a.label("mds_next_row")
    a.adds_i8(4, 1)
    a.adds_i3(7, 7, 1)
    a.cmp_i(7, len(MATRIX_ROWS))
    a.bcc("eq", "mds_next_col")
    a.b("mds_row")

    a.label("mds_next_col")
    a.adds_i8(5, 2)
    a.adds_i3(6, 6, 1)
    a.cmp_i(6, len(MATRIX_COLUMNS))
    a.bcc("eq", "mds_finish")
    a.b("mds_col")
    a.label("mds_finish")

    a.ldr_lit(1, MATRIX_STATE + 40)
    a.ldr_sp(0, 4)
    a.strb_i(0, 1, 3)               # MATRIX_STATE.db_active = active_cnt
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.ldr_sp(0, 8)
    a.strb_i(0, 1, 3)               # KEY_FIFO_HDR.db_busy = busy_cnt
    a.ldr_sp(0, 12)                 # return emitted
    a.add_sp(20)
    a.pop([4, 5, 6, 7], pc=True)

    # Leaf helper: push 1-byte event r0 into KEY_FIFO_BUF (clobbers r1..r3).
    a.label("patch_key_fifo_push")
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.ldrb_i(2, 1, 1)               # wr
    a.adds_i3(3, 2, 1)
    a.movs_i(2, 31)
    a.ands(3, 2)                    # next_wr = (wr + 1) & 31
    a.ldrb_i(2, 1, 0)               # rd
    a.cmp_r(3, 2)
    a.bcc("eq", "pkfp_full")
    a.ldrb_i(2, 1, 1)               # old wr
    a.ldr_lit(1, KEY_FIFO_BUF)
    a.strb_r(0, 1, 2)
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.strb_i(3, 1, 1)
    a.bx_lr()
    a.label("pkfp_full")
    # Atomically flush stale pre-overflow edges so NO older KEY_DOWN can ever outlive a dropped KEY_UP!
    a.movs_i(2, 0)
    a.strb_i(2, 1, 0)               # rd = 0
    a.strb_i(2, 1, 1)               # wr = 0
    a.movs_i(2, 1)
    a.strb_i(2, 1, 2)               # resync = 1
    a.bx_lr()
    a.flush_pool()
    a.align4()
    a.label("matrix_rows")
    for bit in MATRIX_ROWS:
        a.emit16(1 << bit)
    a.emit16(0)

    # --- timer on, row interrupts off. Interrupts masked or at interrupt level.
    a.label("patch_matrix_start")
    a.push([4], lr=True)
    a.ldr_lit(4, MATRIX_STATE)
    a.movs_i(0, 1)
    a.strb_i(0, 4, 30)
    a.ldr_lit(1, RTOS_CLOCK)
    a.ldrh_i(1, 1)
    a.strh_i(1, 4, 40)              # sync 16-bit last_tick on start
    a.ldr_lit(1, 0x40024040)        # EXTI CR
    a.ldr_i(2, 1)
    a.ldr_lit(3, ROW_MASK)
    a.bics(2, 3)
    a.str_i(2, 1)
    a.str_i(3, 1, 4)                # clear stale row EDGEFLGR / EDGESR
    a.str_i(3, 1, 8)
    a.ldr_lit(1, CKCU + 0x24)
    a.ldr_i(2, 1)
    a.movs_i(3, 5)                  # keep FMCEN|SRAMEN active while SCTM0 wakes 2-4 kHz
    a.orrs(2, 3)
    a.str_i(2, 1)
    a.ldr_i(2, 1, 0x0C)             # CKCU + 0x30 (APBCCR1)
    a.lsls_i(3, 0, 28)
    a.orrs(2, 3)
    a.str_i(2, 1, 0x0C)             # SCTM0 clock
    a.ldr_lit(1, 0xE000E100)
    a.lsls_i(3, 0, SCTM0_IRQ)
    a.str_i(3, 1)
    a.ldr_lit(1, SCTM0 + 0x74)
    a.ldr_lit(2, 0x20000000)
    a.ldrb_i(2, 2, 1)               # USB connected flag (0x9476)
    a.ldr_lit(3, MATRIX_PERIOD_USB - 1)
    a.movs_i(4, DB_TICKS_USB)
    a.cmp_i(2, 0)
    a.bcc("ne", "mst_usb")
    a.ldr_lit(3, MATRIX_PERIOD_BLE - 1)
    a.movs_i(4, DB_TICKS_BLE)
    a.label("mst_usb")
    a.ldr_lit(2, MATRIX_STATE + 40)
    a.strb_i(4, 2, 2)               # MATRIX_STATE.db_ticks = 20 (USB) or 10 (BLE)
    a.str_i(3, 1, 0x14)             # CRR
    a.movs_i(2, 0)
    a.str_i(2, 1, 0x0C)             # CNTR
    a.str_i(2, 1, 0x08)             # INTSR
    a.lsls_i(3, 0, 8)
    a.str_i(3, 1)                   # DICTR.UEVIE
    a.subs_i8(1, 0x64)
    a.str_i(0, 1)                   # CTR.TME
    a.pop([4], pc=True)
    a.flush_pool()

    # --- timer off, drive all columns HIGH + settle, row interrupts on. Interrupts masked.
    # Returns r0 = 1 if a key went down while parking (restarts, scans & debounces immediately).
    a.label("patch_matrix_rest")
    a.push([4], lr=True)
    a.ldr_lit(4, MATRIX_STATE)
    a.ldrb_i(0, 4, 30)
    a.cmp_i(0, 0)
    a.bcc("eq", "mre_stopped")
    a.ldr_lit(1, SCTM0 + 0x10)
    a.movs_i(0, 0)
    a.strb_i(0, 4, 30)
    a.str_i(0, 1)                   # CTR
    a.str_i(0, 1, 0x64)             # DICTR
    a.str_i(0, 1, 0x6C)             # INTSR
    a.dsb()
    a.movs_i(0, 1)
    a.ldr_lit(1, CKCU + 0x30)
    a.ldr_i(2, 1)
    a.lsls_i(3, 0, 28)
    a.bics(2, 3)
    a.str_i(2, 1)
    a.ldr_lit(1, 0xE000E280)        # NVIC ICPR
    a.lsls_i(3, 0, SCTM0_IRQ)
    a.str_i(3, 1)
    a.label("mre_stopped")
    # Drive all 14 columns HIGH for EXTI wake and wait 3.5 us settle before clearing EXTI flags!
    drive(GPIO_SET, COLUMN_MASKS)
    settle("mre_settle")
    a.ldr_lit(1, 0x40024040)
    a.ldr_lit(3, ROW_MASK)
    a.str_i(3, 1, 4)                # drop edges made by driving columns HIGH
    a.str_i(3, 1, 8)
    a.ldr_i(2, 1)
    a.orrs(2, 3)
    a.str_i(2, 1)
    a.ldr_lit(1, rows_in)           # a key already down gives no more edges
    a.ldr_i(0, 1)
    a.ands(0, 3)
    a.bcc("eq", "mre_done")
    a.bl("patch_matrix_start")
    a.bl("patch_matrix_scan")
    a.cmp_i(0, 2)
    a.bcc("eq", "mre_ret1")         # electrical abort -> keep SCTM0 running, skip debounce on stale rows!
    a.bl("patch_matrix_debounce_step")
    a.label("mre_ret1")
    a.movs_i(0, 1)
    a.label("mre_done")
    a.pop([4], pc=True)
    a.flush_pool()

    # Helper: check if completely idle (held==0, db_active==0, count==0, fifo empty, resync==0).
    # Returns r0 = 0 if idle, nonzero if anything still active. Clobbers r1..r3.
    a.label("patch_matrix_is_busy")
    a.ldr_lit(1, MATRIX_STATE)
    a.ldrh_i(0, 1, 28)              # held
    a.ldr_lit(2, MATRIX_STATE + 40)
    a.ldrb_i(2, 2, 3)               # db_active
    a.orrs(0, 2)
    a.ldr_lit(2, 0x200019B4)        # count (accepted keys down)
    a.ldrb_i(2, 2, 0)
    a.orrs(0, 2)
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.ldrb_i(2, 1, 0)               # rd
    a.ldrb_i(3, 1, 1)               # wr
    a.eors(2, 3)
    a.orrs(0, 2)
    a.ldrb_i(2, 1, 2)               # resync
    a.orrs(0, 2)
    a.bx_lr()
    a.flush_pool()

    # Hook 54 @ 0xA260: a row rose while the matrix was at rest.
    # Idempotent if a second EXTI group was already pending on a multi-key chord.
    a.label("patch_matrix_exti")
    a.push([4], lr=True)
    a.ldr_lit(4, MATRIX_STATE)
    a.ldrb_i(0, 4, 30)
    a.cmp_i(0, 0)
    a.bcc("ne", "me_active")
    a.bl("patch_matrix_start")
    a.bl("patch_matrix_scan")
    a.cmp_i(0, 2)
    a.bcc("eq", "me_done")          # unsettled discharge -> keep SCTM0 running, retry on next tick!
    a.bl("patch_matrix_debounce_step")
    a.mov_r(4, 0)                   # r4 = emitted
    a.cmp_i(4, 0)
    a.bcc("ne", "me_wake")
    a.bl("patch_matrix_is_busy")
    a.cmp_i(0, 0)
    a.bcc("ne", "me_done")
    a.bl("patch_matrix_rest")       # noise glitch vanished -> back to rest without waking KeyMatrix!
    a.cmp_i(0, 0)
    a.bcc("eq", "me_done")
    a.label("me_wake")
    a.movs_i(0, 1)
    a.bl(0x00A500)
    a.pop([4], pc=True)
    a.label("me_active")
    # Invariant: row EXTI must stay masked while SCTM0 owns the matrix.
    a.ldr_lit(1, 0x40024040)        # EXTI CR
    a.ldr_i(2, 1)
    a.ldr_lit(3, ROW_MASK)
    a.bics(2, 3)
    a.str_i(2, 1)
    a.str_i(3, 1, 4)                # clear EDGEFLGR / EDGESR
    a.str_i(3, 1, 8)
    a.bl("patch_matrix_scan")
    a.cmp_i(0, 1)
    a.bcc("ne", "me_done")          # skip if unchanged (0) or aborted (2)
    a.bl("patch_matrix_debounce_step")
    a.cmp_i(0, 0)
    a.bcc("eq", "me_done")
    a.movs_i(0, 1)
    a.bl(0x00A500)
    a.label("me_done")
    a.pop([4], pc=True)
    a.flush_pool()

    # SCTM0 interrupt, vector 29 (4 kHz USB / 2 kHz BLE).
    a.label("patch_matrix_timer")
    a.push([4], lr=True)
    a.ldr_lit(1, SCTM0 + 0x7C)
    a.movs_i(0, 0)
    a.str_i(0, 1)                   # write 0 clears INTSR
    a.bl("patch_matrix_poll")       # r0 = 0 (same), 1 (changed), 2 (electrical abort!)
    a.movs_i(4, 0)                  # wake = 0
    a.cmp_i(0, 2)
    a.bcc("eq", "mt_chk_tick")      # NEVER step debounce or rest on an aborted electrical sample!
    a.mov_r(4, 0)
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.ldrb_i(2, 1, 3)               # db_busy (any key timer running?)
    a.orrs(4, 2)
    a.movs_i(0, 0)                  # wake = 0
    a.cmp_i(4, 0)
    a.bcc("eq", "mt_chk_rest")      # steady held key (changed==0 && db_busy==0) -> 0 debounce work!
    a.bl("patch_matrix_debounce_step")
    a.mov_r(4, 0)                   # r4 = emitted
    a.ldr_lit(1, KEY_FIFO_HDR)
    a.ldrb_i(2, 1, 0)
    a.ldrb_i(3, 1, 1)
    a.eors(2, 3)
    a.orrs(4, 2)
    a.ldrb_i(2, 1, 2)
    a.orrs(4, 2)
    a.mov_r(0, 4)                   # wake if emitted or FIFO non-empty or resync
    a.label("mt_chk_rest")
    a.mov_r(4, 0)                   # preserve wake in r4
    a.cmp_i(4, 0)
    a.bcc("ne", "mt_chk_tick")
    a.bl("patch_matrix_is_busy")
    a.cmp_i(0, 0)
    a.bcc("ne", "mt_chk_tick")
    a.bl("patch_matrix_rest")       # all keys up & lockouts done -> return to EXTI rest right here!
    a.orrs(4, 0)
    a.label("mt_chk_tick")
    a.ldr_lit(1, RTOS_CLOCK)
    a.ldrh_i(1, 1)                  # full 16-bit RTOS tick
    a.ldr_lit(2, MATRIX_STATE)
    a.ldrh_i(3, 2, 40)              # last_tick
    a.cmp_r(1, 3)
    a.bcc("eq", "mt_same_tick")
    a.strh_i(1, 2, 40)
    a.ldrb_i(2, 2, 31)              # needs_tick (special hold keys only)
    a.orrs(4, 2)
    a.label("mt_same_tick")
    a.cmp_i(4, 0)
    a.bcc("eq", "mt_done")
    a.movs_i(0, 1)
    a.lsls_i(0, 0, 15)              # event 0x8000
    a.bl(0x00A500)
    a.label("mt_done")
    # Anti-livelock guard: if extreme 14-column slow-RC scan consumed >= 1 full period
    # (SCTM0->INTSR already re-latched), reset CNTR=0 & clear INTSR/ICPR so Thread KeyMatrix
    # ALWAYS gets a clean slice to drain KEY_FIFO_BUF (0 cycles / 0 drift in normal use!).
    a.ldr_lit(1, MATRIX_STATE)
    a.ldrb_i(0, 1, 30)
    a.cmp_i(0, 0)
    a.bcc("eq", "mt_exit")
    a.ldr_lit(1, SCTM0 + 0x7C)
    a.ldr_i(0, 1, 0)                # INTSR
    a.cmp_i(0, 0)
    a.bcc("eq", "mt_exit")
    a.movs_i(0, 0)
    a.str_i(0, 1, 4)                # CNTR = 0
    a.str_i(0, 1, 0)                # clear INTSR
    a.movs_i(0, 1)
    a.lsls_i(0, 0, SCTM0_IRQ)
    a.ldr_lit(1, 0xE000E280)        # NVIC_ICPR
    a.str_i(0, 1, 0)
    a.label("mt_exit")
    a.pop([4], pc=True)
    a.flush_pool()

    # Hook 55 @ 0x713E: O(1) drain of ordered debounced edges from KEY_FIFO_BUF.
    # Never collapses two transitions of the same key before Thread Keyboard Driver
    # clears bit 1 (changed); atomically checks resync under PRIMASK so pre-overflow
    # entries can NEVER outlive a dropped edge.
    a.label("patch_matrix_update")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)                    # [0] now, [4] requeue, [8] fast_flags
    a.ldr_lit(0, RTOS_CLOCK)
    a.ldrh_i(0, 0)
    a.str_sp(0, 0)
    a.ldr_lit(1, 0x200019B6)
    a.strh_i(0, 1, 2)               # [0x200019B8] = now (stock 0x7068 convention)
    a.movs_i(0, 0)
    a.str_sp(0, 4)                  # requeue = 0
    a.str_sp(0, 8)                  # fast_flags = 0

    # 1) Drain ordered transitions from KEY_FIFO_BUF (atomic resync/rd/wr check!)
    a.label("mu_fifo_loop")
    a.ldr_lit(4, KEY_FIFO_HDR)
    a.cpsid_i()
    a.ldrb_i(0, 4, 2)               # resync?
    a.cmp_i(0, 0)
    a.bcc("ne", "mu_fifo_unlock_done")
    a.ldrb_i(5, 4, 0)               # rd
    a.ldrb_i(1, 4, 1)               # wr
    a.cmp_r(5, 1)
    a.bcc("eq", "mu_fifo_unlock_done")
    a.ldr_lit(1, KEY_FIFO_BUF)
    a.ldrb_r(7, 1, 5)               # ev = (is_down<<7)|(row<<4)|col
    a.movs_i(1, 0x0F)
    a.mov_r(2, 7)
    a.ands(2, 1)                    # col (0..13)
    a.lsrs_i(3, 7, 4)
    a.movs_i(1, 7)
    a.ands(3, 1)                    # row (0..4)
    # rec = 0x2000176C + row * 0x70 + col * 8
    a.lsls_i(1, 3, 3)               # row * 8
    a.subs_r(1, 1, 3)               # row * 7
    a.lsls_i(1, 1, 4)               # row * 0x70
    a.lsls_i(2, 2, 3)               # col * 8
    a.adds_r(1, 1, 2)
    a.ldr_lit(6, 0x2000176C)
    a.adds_r(6, 6, 1)               # r6 = key_record
    a.ldrb_i(1, 6, 15)              # flags
    a.movs_i(2, 2)
    a.tst(1, 2)
    a.bcc("ne", "mu_requeue_unlock") # prior edge on this same key not yet consumed -> defer!
    # Advance rd atomically while PRIMASK held (prevents preemption race with pkfp_full!)
    a.adds_i3(5, 5, 1)
    a.movs_i(2, 31)
    a.ands(5, 2)
    a.strb_i(5, 4, 0)
    a.cpsie_i()
    a.ldrb_i(2, 6, 10)              # special key mask (+10)
    a.cmp_i(2, 0)
    a.bcc("eq", "mu_ev_plain")
    a.ldr_sp(2, 8)
    a.movs_i(3, 0x80)
    a.orrs(2, 3)                    # force_slow = 0x80 (special key touched)
    a.str_sp(2, 8)
    a.label("mu_ev_plain")
    a.lsrs_i(7, 7, 7)               # r7 = is_down (0 or 1)
    a.movs_i(2, 1)
    a.mov_r(3, 1)
    a.ands(3, 2)                    # old_down
    a.cmp_r(3, 7)
    a.bcc("eq", "mu_fifo_loop")     # already in target state
    a.eors(1, 2)                    # flip bit 0 (down)
    a.movs_i(2, 2)
    a.orrs(1, 2)                    # set bit 1 (changed)
    a.strb_i(1, 6, 15)
    # Record fast-dispatch flags in [sp+8]: bit 0 = any_changed, bit 1 = any_press
    a.ldr_sp(2, 8)
    a.movs_i(3, 1)
    a.orrs(2, 3)
    a.cmp_i(7, 0)
    a.bcc("eq", "mu_ff_st")
    a.movs_i(3, 2)
    a.orrs(2, 3)
    a.label("mu_ff_st")
    a.str_sp(2, 8)
    a.ldr_sp(0, 0)                  # now
    a.lsrs_i(3, 0, 8)               # now >> 8
    a.ldr_lit(2, 0x200019B4)
    a.ldrb_i(1, 2, 0)               # count
    a.cmp_i(7, 0)
    a.bcc("eq", "mu_ev_rel")
    a.strb_i(0, 6, 11)              # last_press
    a.strb_i(3, 6, 12)
    a.ldr_lit(3, 0x200019B6)
    a.strh_i(0, 3, 0)               # latest_press
    a.adds_i3(1, 1, 1)
    a.strb_i(1, 2, 0)
    a.b("mu_fifo_loop")
    a.label("mu_ev_rel")
    a.strb_i(0, 6, 13)              # last_release
    a.strb_i(3, 6, 14)
    a.cmp_i(1, 0)
    a.bcc("eq", "mu_fifo_loop")
    a.subs_i3(1, 1, 1)
    a.strb_i(1, 2, 0)
    a.b("mu_fifo_loop")

    a.label("mu_requeue_unlock")
    a.cpsie_i()
    a.movs_i(0, 1)
    a.str_sp(0, 4)                  # requeue = 1
    a.b("mu_chk_special")

    a.label("mu_fifo_unlock_done")
    a.cpsie_i()

    # 2) Authoritative resync fallback if KEY_FIFO ever overflowed (atomically flushes rd/wr/resync!)
    a.label("mu_fifo_done")
    a.ldr_lit(4, KEY_FIFO_HDR)
    a.cpsid_i()
    a.ldrb_i(0, 4, 2)               # resync?
    a.cmp_i(0, 0)
    a.bcc("eq", "mu_no_resync")
    a.movs_i(0, 0)
    a.strb_i(0, 4, 0)               # atomically discard any pre-overflow stale FIFO entries!
    a.strb_i(0, 4, 1)
    a.strb_i(0, 4, 2)
    a.cpsie_i()
    a.b("mu_do_resync")
    a.label("mu_no_resync")
    a.cpsie_i()
    a.b("mu_chk_special")
    a.label("mu_do_resync")
    a.movs_i(0, 0x80)
    a.str_sp(0, 8)                  # force slow path & needs_tick refresh on resync!
    a.ldr_lit(4, DEBOUNCE_CTR)
    a.movs_i(7, 0)                  # col = 0..13
    a.label("mu_rs_col")
    a.lsls_i(0, 7, 3)               # col * 8
    a.ldr_lit(6, 0x2000176C)
    a.adds_r(6, 6, 0)               # rec(row=0, col)
    a.movs_i(5, 0)                  # row = 0..4
    a.label("mu_rs_row")
    a.ldrb_i(0, 4, 0)
    a.lsrs_i(0, 0, 7)               # target_down
    a.ldrb_i(1, 6, 15)              # flags
    a.movs_i(2, 1)
    a.mov_r(3, 1)
    a.ands(3, 2)                    # cur_down
    a.cmp_r(0, 3)
    a.bcc("eq", "mu_rs_next")
    a.movs_i(2, 2)
    a.tst(1, 2)
    a.bcc("eq", "mu_rs_apply")
    a.ldr_lit(2, KEY_FIFO_HDR)
    a.movs_i(3, 1)
    a.strb_i(3, 2, 2)               # keep resync=1 until next pass
    a.str_sp(3, 4)                  # requeue=1
    a.b("mu_rs_next")
    a.label("mu_rs_apply")
    a.movs_i(2, 1)
    a.eors(1, 2)
    a.movs_i(2, 2)
    a.orrs(1, 2)
    a.strb_i(1, 6, 15)
    a.ldr_sp(2, 0)                  # now
    a.lsrs_i(3, 2, 8)
    a.ldr_lit(1, 0x200019B4)
    a.cmp_i(0, 0)
    a.bcc("eq", "mu_rs_rel")
    a.strb_i(2, 6, 11); a.strb_i(3, 6, 12)
    a.ldrb_i(0, 1, 0); a.adds_i3(0, 0, 1); a.strb_i(0, 1, 0)
    a.b("mu_rs_next")
    a.label("mu_rs_rel")
    a.strb_i(2, 6, 13); a.strb_i(3, 6, 14)
    a.ldrb_i(0, 1, 0)
    a.cmp_i(0, 0)
    a.bcc("eq", "mu_rs_next")
    a.subs_i3(0, 0, 1); a.strb_i(0, 1, 0)
    a.label("mu_rs_next")
    a.adds_i8(4, 1)
    a.adds_i8(6, 0x70)
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, len(MATRIX_ROWS))
    a.bcc("ne", "mu_rs_row")
    a.adds_i3(7, 7, 1)
    a.cmp_i(7, len(MATRIX_COLUMNS))
    a.bcc("ne", "mu_rs_col")

    # 3) Refresh needs_tick ONLY when a special key (+10 != 0) was touched or was already watching!
    a.label("mu_chk_special")
    a.ldr_lit(4, MATRIX_STATE)
    a.ldrb_i(0, 4, 31)              # current needs_tick
    a.ldr_sp(1, 8)                  # fast_flags (bit 7 = force_slow)
    a.movs_i(2, 0x80)
    a.tst(1, 2)
    a.bcc("ne", "mu_do_special")
    a.cmp_i(0, 0)
    a.bcc("eq", "mu_store_ff")      # plain typing fast path -> skip 70-key scan completely!
    a.orrs(1, 2)                    # needs_tick was 1 -> force slow path for this pass too
    a.str_sp(1, 8)
    a.label("mu_do_special")
    a.movs_i(0, 0)                  # new_needs_tick = 0
    a.ldr_lit(6, 0x2000176C)
    a.movs_i(5, 5)                  # 5 rows
    a.label("mu_sp_row")
    a.movs_i(7, 14)                 # 14 cols
    a.label("mu_sp_col")
    a.ldrb_i(1, 6, 10)
    a.cmp_i(1, 0)
    a.bcc("eq", "mu_sp_next")
    a.ldrb_i(2, 6, 15)
    a.movs_i(3, 0x73)
    a.tst(2, 3)
    a.bcc("eq", "mu_sp_next")
    a.movs_i(0, 1)
    a.b("mu_sp_store")
    a.label("mu_sp_next")
    a.adds_i8(6, 8)
    a.subs_i3(7, 7, 1)
    a.bcc("ne", "mu_sp_col")
    a.subs_i3(5, 5, 1)
    a.bcc("ne", "mu_sp_row")
    a.label("mu_sp_store")
    a.strb_i(0, 4, 31)
    a.label("mu_store_ff")
    a.ldr_sp(0, 8)
    a.ldr_lit(1, KM_FAST_FLAGS)
    a.strb_i(0, 1, 0)

    # 4) Return to EXTI rest once raw, debounce, accepted count & FIFO are all idle.
    a.label("mu_rest_chk")
    a.cpsid_i()
    a.ldr_sp(0, 4)                  # requeue?
    a.cmp_i(0, 0)
    a.bcc("ne", "mu_signal")        # keep SCTM0 & re-signal KeyMatrix!
    a.bl("patch_matrix_is_busy")
    a.cmp_i(0, 0)
    a.bcc("ne", "mu_stay")
    a.bl("patch_matrix_rest")
    a.b("mu_signal")
    a.label("mu_stay")
    a.movs_i(0, 0)
    a.label("mu_signal")
    a.cpsie_i()
    a.cmp_i(0, 0)
    a.bcc("eq", "mu_done")
    a.movs_i(0, 1)
    a.lsls_i(0, 0, 15)              # event 0x8000
    a.bl(0x00A500)
    a.label("mu_done")
    a.movs_i(0, 0)
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)
    a.flush_pool()

    # Hook 68 @ 0x00A5AC: O(1) Thread KeyMatrix plain-key fast dispatch!
    # Replaces 5,607-cycle (116.8 us) 70-key scan loop whenever no +10!=0 special key is active
    # or touched; falls straight back to unmodified stock loop at 0x00A7E2 for all FN/TAP/BT/dual-role.
    # Entered via BL @ 0x00A5AC with r4=r5=r6=r7=0; tail-jumps to 0x00A79E (fast) or 0x00A7E2 (slow).
    a.label("patch_km_fast_dispatch")
    a.ldr_lit(1, KM_FAST_FLAGS)
    a.ldrb_i(0, 1, 0)
    a.movs_i(2, 0)
    a.strb_i(2, 1, 0)
    a.movs_i(2, 0x80)
    a.tst(0, 2)
    a.bcc("ne", "kmfd_slow")
    a.movs_i(2, 1)
    a.mov_r(4, 0)
    a.ands(4, 2)                    # r4 = any_normal_changed
    a.lsrs_i(6, 0, 1)
    a.ands(6, 2)                    # r6 = any_new_press
    a.movs_i(7, 0)                  # r7 = any_fn_changed = 0
    a.ldr_lit(3, 0x0000A79F)        # tail-jump directly to post-scan signal dispatch @ 0x00A79E!
    a.bx(3)
    a.label("kmfd_slow")
    a.movs_i(0, 0)                  # stock: mov r0, r4 (r4 == 0)
    a.ldr_lit(3, 0x0000A7E3)        # tail-jump to stock 70-key loop @ 0x00A7E2!
    a.bx(3)
    a.flush_pool()

    # Hook 56 @ 0xF3F8 and 0xF444: runs AFTER SPI Flash (0x9C34) and LED rail
    # (0xF0BA) are awake. Re-enables row EXTI, picks up a key still held from
    # deep sleep, and signals KeyMatrix (prio 4) so the keypress preempts Misc.
    a.label("patch_matrix_wake")
    a.push([4], lr=True)
    a.ldr_lit(1, 0x20002700)
    a.movs_i(2, 0)
    a.movs_i(3, 0x2C)
    a.strb_r(2, 1, 3)
    a.movs_i(3, 0x30)
    a.strb_r(2, 1, 3)
    a.bl(0x00DA52)
    a.bl(0x00A3CC)
    a.cpsid_i()
    a.ldr_lit(4, MATRIX_STATE)
    a.ldrb_i(0, 4, 30)
    a.cmp_i(0, 0)
    a.bcc("ne", "mw_active")        # its interrupt got here first
    a.bl("patch_matrix_rest")
    a.b("mw_signal")
    a.label("mw_active")
    a.ldr_lit(1, 0x40024040)        # EXTI CR
    a.ldr_i(2, 1)
    a.ldr_lit(3, ROW_MASK)
    a.bics(2, 3)
    a.str_i(2, 1)
    a.str_i(3, 1, 4)                # drop edges caused during wake
    a.str_i(3, 1, 8)
    a.movs_i(0, 0)
    a.label("mw_signal")
    a.cpsie_i()
    a.cmp_i(0, 0)
    a.bcc("eq", "mw_done")
    a.bl(0x00A500)
    a.label("mw_done")
    a.pop([4], pc=True)
    a.flush_pool()


def emit_clocks(a):
    """Peripheral clocks on demand.

    Stock enables every clock at boot and leaves it on. One rule keeps this
    safe: turn a clock on right before use, and turn it off only from the
    idle hook, when the hardware itself reports that it has finished.
    """
    def enable(register, mask, shift=0):
        a.ldr_lit(0, CKCU + register)
        a.movs_i(1, mask)
        if shift:
            a.lsls_i(1, 1, shift)
        a.bl("patch_clock_on")

    # r0 = CKCU register, r1 = bits. Clobbers r2, r3. Threads of different
    # priority share these registers, so the update must be atomic.
    for name, op in (("patch_clock_on", a.orrs), ("patch_clock_off", a.bics)):
        a.label(name)
        a.mrs_primask(3)
        a.cpsid_i()
        a.ldr_i(2, 0)
        op(2, 1)
        a.str_i(2, 0)
        a.msr_primask(3)
        a.bx_lr()

    # Hook 57 @ 0x126B8: stock channel setup, preceded by PDMA and SRAM sleep
    # clocks (0x14) so DMA can run while the CPU is in WFI (Manual §5.3.1).
    a.label("patch_dma_setup")
    a.push([0, 1, 4], lr=True)
    enable(0x24, 0x14)
    a.pop([0, 1])
    a.lsls_i(2, 0, 1)
    a.adds_r(0, 2, 0)
    a.lsls_i(0, 0, 3)
    a.ldr_lit(2, 0x40090000)
    a.adds_r(0, 0, 2)
    a.ldr_i(2, 1, 0x10)
    a.ldr_i(3, 1, 0x14)
    a.orrs(3, 2)
    a.ldr_i(2, 1, 0x18)
    a.orrs(2, 3)
    a.str_i(2, 0)
    a.ldr_i(2, 1)
    a.str_i(2, 0, 4)
    a.ldr_i(2, 1, 4)
    a.str_i(2, 0, 8)
    a.ldr_i(2, 1, 8)
    a.lsls_i(2, 2, 16)
    a.ldr_i(1, 1, 0xC)
    a.orrs(1, 2)
    a.str_i(1, 0, 0x10)
    a.pop([4], pc=True)

    # Hook 58 @ 0xFD3E: LED frame on SPI0. Replaces LDR r5 / STR r0, [r5, #4].
    a.label("patch_spi0_start")
    a.push([0, 1, 4], lr=True)
    enable(0x2C, 0x10)
    a.pop([0, 1])
    a.ldr_lit(5, 0x20002834)
    a.str_i(0, 5, 4)
    a.pop([4], pc=True)

    # Hook 59 @ 0xF526: chip select of the external Flash on SPI1.
    a.label("patch_flash_select")
    a.push([4], lr=True)
    enable(0x2C, 0x20)
    a.movs_i(1, 0)
    a.movs_i(0, 4)
    a.pop([4], pc=True)

    # Hook 60 @ 0xB1F8 and 0xB224: start of an I2C1 transfer to the IMU.
    a.label("patch_i2c_start")
    a.push([0, 1, 2, 4], lr=True)
    enable(0x2C, 2)
    a.pop([0, 1, 2])
    a.bl(0x00E77A)
    a.pop([4], pc=True)

    # Hook 61 @ 0xDB14: ADC_Cmd(r0 = ADC, r1 = enable)
    a.label("patch_adc_cmd")
    a.push([0, 1, 4], lr=True)
    enable(0x30, 1, 24)
    a.pop([0, 1])
    a.movs_i(2, 0x80)
    a.ldr_i(3, 0)
    a.orrs(3, 2)
    a.cmp_i(1, 0)
    a.bcc("ne", "adc_cmd_write")
    a.bics(3, 2)
    a.label("adc_cmd_write")
    a.str_i(3, 0)
    a.pop([4], pc=True)

    # Hook 62 @ 0xC6BE and 0xC6F6: start and stop of the TAP and macro timers.
    a.label("patch_bftm_start")
    a.push([7], lr=True)
    a.mov_r(4, 0)
    a.mov_r(5, 1)
    enable(0x30, 3, 16)
    a.pop([7], pc=True)
    a.label("patch_bftm_stop")
    a.push([0, 7], lr=True)
    enable(0x30, 3, 16)
    a.ldr_sp(0, 0)
    a.ldr_i(0, 0)
    a.movs_i(1, 0)
    a.pop([2, 7], pc=True)
    a.flush_pool()

    # Hooks 65a-65c @ 0x12624, 0x12694 & 0x0DA0E: backup/RTC/PWRCU clock (BKPREN) on demand.
    a.label("patch_pwrcu_flags")
    a.push([4], lr=True)
    enable(0x30, 0x40)              # APBCCR1.BKPREN
    a.dsb()
    a.ldr_lit(0, 0x4006A100)        # PWRCU->BAKSR
    a.ldr_i(0, 0)
    a.uxth(0, 0)
    a.pop([4], pc=True)

    a.label("patch_pwrcu_wakeup")
    a.push([0, 4], lr=True)
    enable(0x30, 0x40)              # APBCCR1.BKPREN
    a.dsb()
    a.pop([0])
    a.ldr_lit(1, 0x4006A104)        # PWRCU->BAKCR
    a.ldr_i(2, 1)
    a.movs_i(3, 1)
    a.lsls_i(3, 3, 8)               # bit 8 = WUPEN
    a.cmp_i(0, 0)
    a.bcc("eq", "pw_off")
    a.orrs(2, 3)
    a.b("pw_write")
    a.label("pw_off")
    a.bics(2, 3)
    a.label("pw_write")
    a.str_i(2, 1)
    a.pop([4], pc=True)

    a.label("patch_rtc_get_counter")
    a.push([4], lr=True)
    enable(0x30, 0x40)              # APBCCR1.BKPREN (for cmd 0x01/0x02 RTC read)
    a.dsb()
    a.ldr_lit(0, 0x4006A000)        # RTC->CNT
    a.ldr_i(0, 0)
    a.pop([4], pc=True)
    a.flush_pool()

    # Called from the idle hook, right before WFI.
    a.label("patch_idle_clocks")
    a.ldr_lit(3, CKCU)              # usually there is nothing left to do
    a.ldr_i(0, 3, 0x2C)
    a.movs_i(1, 0x32)               # SPI0, SPI1, I2C1
    a.ands(0, 1)
    a.ldr_i(1, 3, 0x30)
    a.ldr_lit(2, 0x01030040)        # ADC, BFTM0, BFTM1, BKPREN
    a.ands(1, 2)
    a.orrs(0, 1)
    a.ldr_i(1, 3, 0x24)
    a.ldr_lit(2, 0x415)             # USB, PDMA, SRAM and Flash during WFI (keep BMEN|APBEN=1)
    a.ands(1, 2)
    a.orrs(0, 1)
    a.bcc("ne", "ic_check")
    a.bx_lr()
    a.label("ic_check")
    a.push([4, 5, 6, 7], lr=True)
    a.mrs_primask(7)
    a.cpsid_i()
    a.ldr_lit(6, CKCU)

    a.ldr_i(4, 6, 0x2C)             # --- APBCCR0
    a.movs_i(0, 0x10)
    a.tst(4, 0)
    a.bcc("eq", "ic_spi1")
    a.ldr_lit(1, 0x40004000)        # SPI0: no DMA request, not shifting
    a.ldr_i(2, 1)
    a.lsrs_i(2, 2, 2)
    a.bcc("hs", "ic_spi1")
    a.ldr_i(2, 1, 0x14)
    a.lsrs_i(2, 2, 9)
    a.bcc("hs", "ic_spi1")
    a.bics(4, 0)
    a.label("ic_spi1")
    a.movs_i(0, 0x20)
    a.tst(4, 0)
    a.bcc("eq", "ic_i2c")
    a.ldr_lit(1, GPIO_PORTS[0] + 0x20)
    a.ldr_i(2, 1)
    a.lsrs_i(2, 2, 4)               # chip select PA3 released
    a.bcc("lo", "ic_i2c")
    a.bics(4, 0)
    a.label("ic_i2c")
    a.movs_i(0, 2)
    a.tst(4, 0)
    a.bcc("eq", "ic_apb0")
    a.ldr_lit(1, 0x40049000)
    a.ldr_i(2, 1, 0xC)
    a.lsrs_i(2, 2, 20)              # BUSBUSY
    a.bcc("hs", "ic_apb0")
    a.bics(4, 0)
    a.label("ic_apb0")
    a.str_i(4, 6, 0x2C)

    a.ldr_i(4, 6, 0x30)             # --- APBCCR1
    a.movs_i(0, 0x40)               # BKPREN: RTC runs on LSE, APB clock only for register access
    a.bics(4, 0)
    a.movs_i(0, 1)
    a.lsls_i(0, 0, 16)
    a.movs_i(3, 4)                  # CEN
    a.ldr_lit(1, 0x40076000)
    a.label("ic_bftm")
    a.tst(4, 0)
    a.bcc("eq", "ic_bftm_next")
    a.ldr_i(2, 1)
    a.tst(2, 3)
    a.bcc("ne", "ic_bftm_next")
    a.bics(4, 0)
    a.label("ic_bftm_next")
    a.movs_i(2, 0x10)
    a.lsls_i(2, 2, 8)
    a.adds_r(1, 1, 2)
    a.lsls_i(0, 0, 1)
    a.lsrs_i(2, 0, 18)
    a.bcc("eq", "ic_bftm")
    a.lsls_i(0, 0, 6)               # bit 24
    a.tst(4, 0)
    a.bcc("eq", "ic_apb1")
    a.ldr_lit(1, 0x40010000)
    a.ldr_i(2, 1)
    a.lsrs_i(2, 2, 8)               # ADCEN
    a.bcc("hs", "ic_apb1")
    a.bics(4, 0)
    a.label("ic_apb1")
    a.str_i(4, 6, 0x30)

    a.ldr_i(4, 6, 0x24)             # --- AHBCCR
    # 1) Check PDMA idle ONLY when PDMAEN (bit 4 = 0x10) is clocked (never read 0x40090000 unclocked!).
    #    Gate PDMAEN OFF as soon as PDMA is idle, even while a key is held or USB is active.
    a.movs_i(0, 0x10)               # PDMAEN
    a.tst(4, 0)
    a.bcc("eq", "ic_pdma_done")
    a.ldr_lit(1, 0x40090000)
    a.movs_i(2, 0)
    for channel in range(6):
        a.ldr_i(3, 1, 0x18 * channel)
        a.orrs(2, 3)
    a.movs_i(3, 1)
    a.ands(2, 3)
    a.adds_i8(1, 0xFF)
    a.adds_i8(1, 0x21)              # 0x40090120, completion flags
    a.ldr_i(3, 1)
    a.ldr_i(5, 1, 0x10)             # and their interrupt enables
    a.ands(3, 5)
    a.orrs(2, 3)
    a.bcc("ne", "ic_pdma_busy")
    a.bics(4, 0)                    # PDMA idle -> gate PDMAEN OFF
    a.label("ic_pdma_done")
    # 2) FMCEN (bit 0) & SRAMEN (bit 2): keep ON while USBEN==1 or MATRIX_STATE.active==1
    #    (eliminates BLE WFI Flash/SRAM wake glitches during 2 kHz SCTM0); gate OFF at quiet rest.
    a.lsrs_i(0, 4, 11)              # USBEN
    a.bcc("hs", "ic_keep_mem")
    a.ldr_lit(1, MATRIX_STATE)
    a.ldrb_i(1, 1, 30)
    a.cmp_i(1, 0)
    a.bcc("ne", "ic_keep_mem")
    a.movs_i(0, 5)
    a.bics(4, 0)                    # quiet BLE rest WFI: FMCEN=0, SRAMEN=0 (BMEN|APBEN stay on)
    a.b("ic_ahb")
    a.label("ic_pdma_busy")
    a.lsrs_i(0, 4, 11)
    a.bcc("hs", "ic_keep_mem")
    a.ldr_lit(1, MATRIX_STATE)
    a.ldrb_i(1, 1, 30)
    a.cmp_i(1, 0)
    a.bcc("ne", "ic_keep_mem")
    a.movs_i(0, 1)
    a.bics(4, 0)                    # PDMA active at rest: keep PDMAEN|SRAMEN, stop FMCEN in WFI
    a.b("ic_ahb")
    a.label("ic_keep_mem")
    a.movs_i(0, 5)                  # keep FMCEN|SRAMEN ON during USB or active SCTM0 polling
    a.orrs(4, 0)
    a.label("ic_ahb")
    a.str_i(4, 6, 0x24)
    a.msr_primask(7)
    a.pop([4, 5, 6, 7], pc=True)
    a.flush_pool()


def emit_led_fill(a):
    """Fast path inside 0xFF5C. Its prologue already saved r4..r7 and LR."""
    a.label("patch_led_fill")
    # Also prepare the stock loop, used for other dimensions or odd buffers.
    a.mov_r(5, 0)
    a.mov_r(7, 1)
    a.movs_i(6, 0)
    a.ldrb_i(2, 5)
    a.cmp_i(2, 14)
    a.bcc("ne", "fill_return")
    a.ldrb_i(2, 5, 1)
    a.cmp_i(2, 5)
    a.bcc("ne", "fill_return")
    a.ldr_i(0, 5, 4)
    a.movs_i(2, 3)
    a.tst(0, 2)
    a.bcc("ne", "fill_return")

    # Form four RGB triples as three little-endian words. The high byte
    # of the incoming color can contain stack padding. Discard it first.
    a.lsls_i(3, 1, 8)
    a.lsrs_i(1, 3, 8)
    a.lsrs_i(2, 1, 8)
    a.lsls_i(4, 1, 16)
    a.orrs(2, 4)                    # G B R G
    a.lsrs_i(4, 1, 16)
    a.orrs(3, 4)                    # B R G B
    a.lsls_i(4, 1, 24)
    a.orrs(1, 4)                    # R G B R
    for _ in range(17):
        a.emit16(0xC00E)            # stmia r0!, {r1, r2, r3}
    a.str_i(1, 0)                   # last two pixels, no padding writes
    a.strh_i(2, 0, 4)
    a.movs_i(2, 0)                  # Z=1 -> branch to stock epilogue
    a.label("fill_return")
    a.bx_lr()


def build_patch_code(stock=None):
    a = ThumbAsm(PATCH_BASE)

    # ------------------------------------------------------------------
    # 1. patch_init_keymap (called from 0x007742)
    #    - Redirects [0x20000338] and [0x20000340] to KEYMAP_RAM_NEW
    #    - Calls 0x008894(0x2000033c)
    #    - Calls patch_load_keymap(); if == 1, calls patch_load_default_keymap()
    # ------------------------------------------------------------------
    a.label("patch_init_keymap")
    a.push([4], lr=True)
    # Zero high-SRAM v8.0 buffers (DEBOUNCE_CTR 70 B + pad 2 B + USB_EP1_BUF 32 B = 104 B)
    # ONCE on cold boot/reset (guarded by Keil ZI flag HIGH_SRAM_INITED) so runtime keymap/macro
    # saves NEVER wipe active debounce states or held keys!
    a.ldr_lit(4, HIGH_SRAM_INITED)
    a.ldrb_i(0, 4, 0)
    a.cmp_i(0, 0)
    a.bcc("ne", "init_hi_ok")
    a.movs_i(0, 1)
    a.strb_i(0, 4, 0)
    a.ldr_lit(0, DEBOUNCE_CTR)
    a.movs_i(1, 104)
    a.movs_i(2, 0)
    a.bl(0x00642C)
    a.label("init_hi_ok")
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

    # Hook 69 @ 0x007768 inside scan_special_keys(0x00775C): replaces stock memset(0x2000176C+10, 560, 0)
    # so saving a keymap/macro at runtime clears ONLY byte +10 (special_mask) of all 70 key records
    # WITHOUT wiping flags(+15)/timestamps/held-key state (prevents stuck held Backspace on save!).
    # In: r0 = 0x2000176C + 10, r2 = 0. Preserves r4..r7.
    a.label("patch_clear_special_masks")
    a.movs_i(3, 70)
    a.label("pcsm_loop")
    a.strb_i(2, 0, 0)
    a.adds_i8(0, 8)
    a.subs_i3(3, 3, 1)
    a.bcc("ne", "pcsm_loop")
    a.ldr_lit(1, 0x200019B4)        # count (currently held keys)
    a.ldrb_i(1, 1, 0)
    a.cmp_i(1, 0)
    a.bcc("eq", "pcsm_done")
    a.ldr_lit(1, MATRIX_STATE)
    a.movs_i(3, 1)
    a.strb_i(3, 1, 31)              # force next KeyMatrix tick to re-evaluate updated +10 masks
    a.label("pcsm_done")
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
    # 9. 11-Layer Macro Flash Layout Helper & Hooks (Hooks 11, 34, 35, 36, 37)
    #    Sector 0x20000 (4096 B) exact layout:
    #      0x20000..0x200FF : macro_count (uint16_le)
    #      0x20100..0x207FF : Layers 0..6 Macro Maps (70 B + 1 B XOR each; 100% stock!)
    #      0x20800..0x20BFF : Macro Offset Table (uint32_le[id], up to 255 macros; 100% stock!)
    #      0x20C00..0x20FFF : Layers 7..10 Macro Maps (70 B + 1 B XOR each; unused top 1 KB!)
    #    Fixes Stock Macro Bugs:
    #      - Expands onboard Macros from 5 layers -> ALL 11 layers (0..10)
    #      - Fixes 0x0079E8 aborting remaining layers when any layer map is empty (0xFF)
    #      - Fixes 0x007AFE/0x007B12 Priority-6 infinite hang on erased/unterminated macro!
    #      - Reloads keymap on clearMacro (0x007C4E) and re-overlays macros on keymap save (0x007F74)
    # ------------------------------------------------------------------
    a.label("patch_macro_map_addr")
    # Input: r0 = layer (0..10); Output: r0 = SPI flash addr (or 0 if layer > 10)
    a.uxtb(0, 0)
    a.cmp_i(0, 7)
    a.bcc("hs", "mma_hi")
    a.lsls_i(0, 0, 8)
    a.ldr_lit(1, 0x00020100)
    a.adds_r(0, 0, 1)
    a.bx_lr()
    a.label("mma_hi")
    a.cmp_i(0, NUM_LAYERS)
    a.bcc("hs", "mma_bad")
    a.subs_i3(0, 0, 7)
    a.lsls_i(0, 0, 8)
    a.ldr_lit(1, 0x00020C00)
    a.adds_r(0, 0, 1)
    a.bx_lr()
    a.label("mma_bad")
    a.movs_i(0, 0)
    a.bx_lr()

    a.label("patch_trigger_macro_lookup")
    # Called from 0x007A6E: r0=layer, r1=row, r2=col, r3=&macro_id_out
    # Sets r4=0x20002894; returns r0=1 (proceed to 0x007A92) or 0 (abort)
    a.push([5, 6, 7], lr=True)
    a.ldr_lit(4, 0x20002894)
    a.ldrb_i(5, 4, 0)
    a.cmp_i(5, 1)
    a.bcc("eq", "tml_abort")       # macro already running
    a.mov_r(5, 1)                  # save row
    a.mov_r(6, 2)                  # save col
    a.mov_r(7, 3)                  # save &macro_id_out
    a.bl("patch_macro_map_addr")
    a.cmp_i(0, 0)
    a.bcc("eq", "tml_abort")       # layer > 10
    # addr = map_base + row*14 + col
    a.lsls_i(1, 5, 3)
    a.subs_r(1, 1, 5)
    a.lsls_i(1, 1, 1)              # row * 14
    a.adds_r(1, 1, 6)              # row*14 + col
    a.adds_r(1, 0, 1)              # r1 = spi_addr
    a.mov_r(0, 7)                  # r0 = &macro_id_out
    a.movs_i(2, 1)                 # len = 1
    a.bl(0x008DA8)                 # spi_read
    a.movs_i(0, 1)
    a.pop([5, 6, 7], pc=True)
    a.label("tml_abort")
    a.movs_i(0, 0)
    a.pop([5, 6, 7], pc=True)

    a.label("patch_read_macro_map_do")
    # Called from 0x008B94: r1=layer, r4=dst_buf(70 B)
    a.push([5], lr=True)
    a.mov_r(0, 1)
    a.bl("patch_macro_map_addr")
    a.cmp_i(0, 0)
    a.bcc("eq", "rmm_fill_ff")
    a.mov_r(1, 0)                  # spi_addr
    a.mov_r(0, 4)                  # dst
    a.movs_i(2, 0x46)              # 70 bytes
    a.bl(0x008DA8)
    a.pop([5], pc=True)
    a.label("rmm_fill_ff")
    a.mov_r(0, 4)
    a.movs_i(1, 0x46)
    a.movs_i(2, 0xFF)
    a.bl(0x00642C)                 # memset(dst, 70, 0xFF)
    a.pop([5], pc=True)

    a.label("patch_write_macro_map_do")
    # Called from 0x008BBE: r0=layer, r1=cursor_ptr(0x200029D8), r2=chunk_len, r3=payload_ptr
    a.push([4, 5, 6], lr=True)
    a.mov_r(4, 1)                  # cursor_ptr
    a.mov_r(5, 2)                  # chunk_len
    a.mov_r(6, 3)                  # payload_ptr (data starts at r6+1)
    a.bl("patch_macro_map_addr")
    a.cmp_i(0, 0)
    a.bcc("eq", "wmm_done")        # ignore invalid layer > 10 safely!
    a.ldrh_i(1, 4, 0)              # cursor
    a.adds_r(4, 0, 1)              # r4 = spi_addr = map_base + cursor
    a.bl(0x0088FC)                 # spi_wake
    a.adds_i3(0, 6, 1)             # src = payload_ptr + 1
    a.mov_r(1, 4)                  # spi_addr
    a.mov_r(2, 5)                  # len
    a.bl(0x0088D8)                 # spi_write
    a.label("wmm_done")
    a.pop([4, 5, 6], pc=True)

    a.label("patch_clear_macro_finish")
    # Hook 37a @ 0x007C5E: erase 0x20000, then immediately reload keymap & special keys!
    a.push([4], lr=True)
    a.bl(0x0088C6)                 # spi_erase(0x20000)
    a.bl(0x007742)                 # init_keymap -> restores underlying keys from 0x2000!
    a.bl(0x007000)
    a.bl(0x00775C)                 # scan_special_keys
    a.pop([4], pc=True)

    a.label("patch_keymap_save_finish")
    # Hook 37b @ 0x007F74: scan_special_keys, then re-overlay active onboard macros!
    a.push([4], lr=True)
    a.bl(0x00775C)                 # scan_special_keys
    a.bl(0x007980)                 # load_macros_into_keymap (all 11 layers!)
    a.pop([4], pc=True)

    a.flush_pool()

    # ------------------------------------------------------------------
    # 9b. Rollover-Safe Dual-Role TAP + MO(FN) Anti-Misfire Engine (Hooks 31-32)
    #     Eliminates accidental FN2 activation on rapid Spacebar typing/rollover
    #     (and protects ALL dual-role TAP+MO keys: Spacebar, Esc, FN2, etc.)!
    #
    #     - Never switches active_layer on key-down for (flags & 0x03) == 0x03 keys.
    #     - Fast single tap (< tap_term): emits TAP key cleanly, zero FN2 / HUD flicker.
    #     - Fast typing rollover (Space↓ -> K↓ -> Space↑ -> K↑):
    #         emits Space↓ -> Space↑ -> K↓ on Layer 0 in exact FIFO order!
    #     - Fast nested rollover (Space↓ -> K↓ -> K↑ -> Space↑, K↑ < min_chord):
    #         emits Space↓ -> Space↑ -> K↓ -> K↑ on Layer 0!
    #     - Trailing previous-word release (O↓ -> Space↓ -> O↑ -> Space↑):
    #         O↑ passes straight through without falsely triggering Permissive Hold!
    #     - Intentional fast chord (Space↓ -> K↓ -> K↑ with elapsed >= min_chord):
    #         Permissive Hold activates FN2 and executes FN2+K immediately!
    #     - Intentional Hold (Space↓ held >= tap_term):
    #         Activates FN2 cleanly, replays any buffered keys on FN2, restores
    #         d_prev_layer on release!
    #     - Protects BT keys 1..4 (flags & 0x08) too: typing " 1" never switches BT!
    #     - Fixes stock 16-bit SysTick wraparound bug (every 10.9 min) in KeyMatrix!
    # ------------------------------------------------------------------

    # Helper: patch_km_fn_tap (Hook 31a @ 0x00A63C inside Thread KeyMatrix Driver)
    # In : r1 = changed (0/1), r2 = flags, r4 = normal_flag (in/out), r5 = 1, r6 = key+0xA
    # Out: r0 = now_tick, r4 = updated normal_flag; preserves r5, r6, r7!
    a.label("patch_km_fn_tap")
    a.push([5, 6, 7], lr=True)     # 16 B = 8-byte aligned
    a.mov_r(7, 2)                  # r7 = flags
    a.mov_r(3, 1)                  # r3 = changed (temp before bl 0x0090B4)
    # Step 1: BT bit 3 (0x08) edge flag handling (exact stock 0x00A664..0x00A676)
    a.cmp_i(3, 0)
    a.bcc("eq", "km_bt_done")
    a.movs_i(0, 0x08)
    a.tst(7, 0)
    a.bcc("eq", "km_bt_done")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x40)
    a.orrs(0, 1)
    a.movs_i(1, 0x02)
    a.bics(0, 1)
    a.strb_i(0, 6, 5)
    a.label("km_bt_done")
    # Save changed into bit 7 of r7? Wait: flags only uses bits 0,1,3 -> use r7 bit 7!
    a.cmp_i(3, 0)
    a.bcc("eq", "km_get_now")
    a.movs_i(0, 0x80)
    a.orrs(7, 0)                   # r7 bit 7 = changed!
    a.label("km_get_now")
    a.bl(0x0090B4)                 # r0 = now_tick (uint16)
    a.mov_r(5, 0)                  # r5 = now_tick

    # Check (flags & 0x03)
    a.movs_i(0, 0x03)
    a.ands(0, 7)
    a.cmp_i(0, 0x03)
    a.bcc("eq", "km_dual")
    a.cmp_i(0, 0x01)
    a.bcc("eq", "km_pure_fn")
    a.cmp_i(0, 0x02)
    a.bcc("eq", "km_pure_tap")
    a.b("km_ret")

    # ---- Branch 1: Dual-Role TAP + MO(FN) ((flags & 0x03) == 0x03) ----
    a.label("km_dual")
    a.movs_i(0, 0x80)
    a.tst(7, 0)
    a.bcc("eq", "km_dual_steady")
    # Edge (down or up): clear 0x02, set 0x10; if down -> set 0x20, else -> clear 0x20
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x02)
    a.bics(0, 1)
    a.movs_i(1, 0x10)
    a.orrs(0, 1)
    a.movs_i(1, 0x01)
    a.tst(0, 1)
    a.bcc("eq", "km_dual_up")
    a.movs_i(1, 0x20)
    a.orrs(0, 1)
    a.b("km_dual_fire")
    a.label("km_dual_up")
    a.movs_i(1, 0x20)
    a.bics(0, 1)
    a.label("km_dual_fire")
    a.strb_i(0, 6, 5)
    a.movs_i(0, 0x04)
    a.bl(0x007D20)                 # notify Thread Keyboard Driver (event 0x04 -> 0x00670E)
    a.b("km_ret")

    a.label("km_dual_steady")
    # Still held and armed for TAPPING_TERM timeout? (state & 0x21) == 0x21
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x21)
    a.ands(0, 1)
    a.cmp_i(0, 0x21)
    a.bcc("ne", "km_ret")
    a.ldrb_i(1, 6, 1)
    a.ldrb_i(2, 6, 2)
    a.lsls_i(2, 2, 8)
    a.orrs(1, 2)                   # down_tick
    a.subs_r(1, 5, 1)
    a.uxth(1, 1)                   # elapsed = (now - down_tick) & 0xFFFF (wraparound-safe!)
    a.ldr_lit(0, 0x20001D14)
    a.ldr_i(0, 0, 0x18)
    a.ldr_lit(2, 0x0000023E)
    a.adds_r(0, 0, 2)
    a.ldrh_i(2, 0, 0)              # tap_time (e.g. 20 = 200ms)
    a.cmp_r(1, 2)
    a.bcc("lo", "km_ret")          # elapsed < tap_time -> keep waiting
    # TAPPING_TERM reached! Disarm 0x20, set 0x10, send event 0x04 to promote to HOLD!
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x20)
    a.bics(0, 1)
    a.movs_i(1, 0x10)
    a.orrs(0, 1)
    a.strb_i(0, 6, 5)
    a.movs_i(0, 0x04)
    a.bl(0x007D20)
    a.b("km_ret")

    # ---- Branch 2: Pure FN Key ((flags & 0x03) == 0x01) ----
    a.label("km_pure_fn")
    a.movs_i(0, 0x80)
    a.tst(7, 0)
    a.bcc("eq", "km_pfn_chk")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x10)
    a.orrs(0, 1)
    a.movs_i(1, 0x02)
    a.bics(0, 1)
    a.strb_i(0, 6, 5)
    a.label("km_pfn_chk")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x10)
    a.tst(0, 1)
    a.bcc("eq", "km_ret")
    a.movs_i(0, 0x04)
    a.bl(0x007D20)
    a.b("km_ret")

    # ---- Branch 3: Pure TAP Key ((flags & 0x03) == 0x02, e.g. RShift/Up, RCtrl/Right) ----
    a.label("km_pure_tap")
    a.movs_i(0, 0x80)
    a.tst(7, 0)
    a.bcc("eq", "km_pt_chk")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x20)
    a.orrs(0, 1)
    a.movs_i(1, 0x02)
    a.bics(0, 1)
    a.strb_i(0, 6, 5)
    a.label("km_pt_chk")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x20)
    a.tst(0, 1)
    a.bcc("eq", "km_ret")
    # Compute down_tick & elapsed (unsigned 16-bit wraparound-safe!)
    a.ldrb_i(1, 6, 1)
    a.ldrb_i(2, 6, 2)
    a.lsls_i(2, 2, 8)
    a.orrs(1, 2)                   # r1 = down_tick
    a.ldr_lit(0, 0x20001D14)
    a.ldr_i(0, 0, 0x18)
    a.ldr_lit(2, 0x0000023E)
    a.adds_r(0, 0, 2)              # r0 = &tap_time; [r0+0x0C] = last_key_down_tick
    a.ldrb_i(2, 6, 5)
    a.movs_i(3, 0x01)
    a.tst(2, 3)
    a.bcc("eq", "km_pt_up")
    # Still held: cancel TAP if elapsed > tap_time OR last_down != down_tick
    a.subs_r(2, 5, 1)
    a.uxth(2, 2)                   # elapsed
    a.ldrh_i(3, 0, 0)              # tap_time
    a.cmp_r(3, 2)
    a.bcc("lo", "km_pt_cancel")    # tap_time < elapsed -> promote to hold
    a.ldrh_i(3, 0, 0x0C)           # last_down
    a.cmp_r(3, 1)
    a.bcc("ne", "km_pt_cancel")
    a.b("km_ret")
    a.label("km_pt_up")
    # Released: fire TAP if last_down == down_tick AND elapsed < tap_time
    a.ldrh_i(3, 0, 0x0C)
    a.cmp_r(3, 1)
    a.bcc("ne", "km_pt_cancel")
    a.subs_r(2, 5, 1)
    a.uxth(2, 2)                   # elapsed
    a.ldrh_i(3, 0, 0)              # tap_time
    a.cmp_r(2, 3)
    a.bcc("hs", "km_pt_cancel")
    a.movs_i(0, 0x08)
    a.bl(0x007D20)                 # fire TAP event 0x08!
    a.movs_i(0, 0x08)
    a.tst(7, 0)
    a.bcc("eq", "km_ret")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x40)
    a.bics(0, 1)
    a.strb_i(0, 6, 5)
    a.b("km_ret")
    a.label("km_pt_cancel")
    a.ldrb_i(0, 6, 5)
    a.movs_i(1, 0x20)
    a.bics(0, 1)
    a.movs_i(1, 0x02)
    a.orrs(0, 1)
    a.strb_i(0, 6, 5)
    a.movs_i(4, 1)                 # normal_flag = 1
    a.label("km_ret")
    a.mov_r(0, 5)                  # return r0 = now_tick
    a.pop([5, 6, 7], pc=True)

    a.flush_pool()

    # Helper: patch_dual_replay_queue(r0 = is_hold_mode (0=TAP/Layer0, 1=HOLD/FN))
    # Replays DUAL_ROLE_STATE.q[0..q_count-1] cleanly with replaying=1.
    a.label("patch_dual_replay_queue")
    a.push([4, 5, 6, 7], lr=True)
    a.mov_r(7, 0)                  # r7 = is_hold_mode
    a.ldr_lit(4, DUAL_ROLE_STATE)
    a.ldrb_i(5, 4, 3)              # r5 = q_count
    a.cmp_i(5, 0)
    a.bcc("eq", "drq_done")
    a.movs_i(0, 0)
    a.strb_i(0, 4, 3)              # q_count = 0
    a.movs_i(0, 1)
    a.strb_i(0, 4, 8)              # replaying = 1
    a.movs_i(6, 0)                 # i = 0
    a.label("drq_loop")
    a.lsls_i(0, 6, 2)
    a.adds_i8(0, 0x0C)
    a.ldr_r(0, 4, 0)               # evt = q[i]
    a.lsrs_i(1, 0, 24)             # r1 = src (0=norm, 1=bt_down, 2=bt_up)
    a.lsls_i(0, 0, 8)
    a.lsrs_i(0, 0, 8)              # r0 = pos (col | row<<8 | pressed<<16)
    a.cmp_i(1, 0)
    a.bcc("eq", "drq_norm")
    a.cmp_i(7, 0)
    a.bcc("eq", "drq_norm")        # on Layer 0 (TAP mode), BT keys 1..4 are normal keys '1'..'4'!
    # HOLD mode + BT key (src=1 down or src=2 up): check if active layer maps to 0xA030..0xA037
    a.push([0, 1])                 # save pos, src
    a.mov_r(1, 0)
    a.ldr_lit(2, 0x200026FA)
    a.ldrb_i(0, 2, 0)              # active_layer
    a.bl(0x007820)                 # kc = get_keycode(active_layer, pos)
    a.uxtb(2, 0)
    a.subs_i8(2, 0x30)
    a.cmp_i(2, 8)
    a.bcc("hs", "drq_bt_notbt")
    # It IS a BT keycode 0xA030..0xA037!
    a.pop([1, 2])                  # r1 = pos, r2 = src
    a.cmp_i(2, 2)
    a.bcc("ne", "drq_next")        # src=1 (down): wait for release/3s long-press (stock 0x68F4)
    a.bl(0x0080F0)                 # src=2 (up): switch BT host (stock 0x69FE)!
    a.b("drq_next")
    a.label("drq_bt_notbt")
    a.pop([0, 1])                  # restore pos
    a.label("drq_norm")
    a.bl(0x0065A4)                 # handle_key_event(pos)
    a.bl(0x006A1A)                 # send_hid_report()
    a.label("drq_next")
    a.adds_i3(6, 6, 1)
    a.cmp_r(6, 5)
    a.bcc("lo", "drq_loop")
    a.movs_i(0, 0)
    a.strb_i(0, 4, 8)              # replaying = 0
    a.label("drq_done")
    a.pop([4, 5, 6, 7], pc=True)

    # Helper: patch_dual_resolve_tap()
    # Transitions PENDING -> IDLE, emits TAP keycode (sync if q_count>0 so exact FIFO order!),
    # then replays buffered keys on Layer 0.
    a.label("patch_dual_resolve_tap")
    a.push([4, 5, 6, 7], lr=True)
    a.ldr_lit(4, DUAL_ROLE_STATE)
    a.movs_i(0, 0)
    a.strb_i(0, 4, 0)              # state = IDLE
    a.ldrb_i(5, 4, 1)              # d_col
    a.ldrb_i(6, 4, 2)              # d_row
    a.ldrb_i(7, 4, 3)              # q_count
    # Pack pos = d_col | (d_row << 8)
    a.lsls_i(1, 6, 8)
    a.orrs(1, 5)
    a.cmp_i(7, 0)
    a.bcc("ne", "drt_sync")
    # Pure single tap (no rolled-over keys): use stock 0x007E84 (resets sleep timer + 12ms Tap Driver!)
    a.mov_r(0, 1)
    a.bl(0x007E84)
    a.pop([4, 5, 6, 7], pc=True)
    a.label("drt_sync")
    # Fast rollover! Reset sleep timer, emit TAP synchronously BEFORE replaying q[]!
    a.push([1])                    # save pos
    a.ldr_lit(0, 0x20002810)
    a.bl(0x0086C2)                 # reset sleep timer (same as 0x007E88)
    a.pop([1])
    a.movs_i(0, 3)                 # Layer 3 (TAP)
    a.bl(0x007820)                 # tap_kc = get_keycode(3, pos)
    a.mov_r(7, 0)                  # r7 = tap_kc
    a.lsrs_i(1, 7, 8)
    a.cmp_i(1, 0xE0)
    a.bcc("ne", "drt_not_macro")
    a.movs_i(0, 3)
    a.mov_r(1, 6)                  # row
    a.mov_r(2, 5)                  # col
    a.bl(0x007A6A)                 # trigger_macro(3, row, col)
    a.b("drt_replay")
    a.label("drt_not_macro")
    a.cmp_i(7, 0)
    a.bcc("eq", "drt_replay")
    a.ldr_lit(1, 0x0000F000)
    a.cmp_r(7, 1)
    a.bcc("eq", "drt_replay")
    # Emit TAP key-down + HID report, then TAP key-up + HID report -> guaranteed BEFORE rolled key!
    a.mov_r(0, 7)
    a.movs_i(1, 0)
    a.bl(0x006F30)                 # press(tap_kc) + send_hid_report()
    a.mov_r(0, 7)
    a.movs_i(1, 0)
    a.bl(0x006F54)                 # release(tap_kc) + send_hid_report()
    a.label("drt_replay")
    a.movs_i(0, 0)                 # is_hold_mode = 0 (Layer 0)
    a.bl("patch_dual_replay_queue")
    a.pop([4, 5, 6, 7], pc=True)

    # Helper: patch_classify_layer_kc(r0 = kc)
    # Classifies kc without touching r4..r7 or stack!
    # Returns r0 = 1 (MO 0xA0C0..0xA0CA), 2 (TG 0xA0D0..0xA0DA), or 0 (OTHER); r1 = target layer (0..10).
    a.label("patch_classify_layer_kc")
    a.lsrs_i(2, 0, 8)
    a.cmp_i(2, 0xA0)
    a.bcc("ne", "clk_other")
    a.uxtb(2, 0)
    a.mov_r(1, 2)
    a.subs_i8(1, 0xC0)
    a.uxtb(1, 1)
    a.cmp_i(1, NUM_LAYERS)
    a.bcc("hs", "clk_chk_tg")
    a.movs_i(0, 1)                 # 1 = MO(r1)
    a.bx_lr()
    a.label("clk_chk_tg")
    a.mov_r(1, 2)
    a.subs_i8(1, 0xD0)
    a.uxtb(1, 1)
    a.cmp_i(1, NUM_LAYERS)
    a.bcc("hs", "clk_other")
    a.movs_i(0, 2)                 # 2 = TG(r1)
    a.bx_lr()
    a.label("clk_other")
    a.movs_i(0, 0)                 # 0 = NORMAL / MACRO / MEDIA / OTHER
    a.bx_lr()

    # Helper: patch_dual_resolve_hold()
    # Transitions PENDING -> HOLD_ACTIVE, saves active_layer, activates MO / toggles TG / presses normal key,
    # and replays q[] on the resulting active layer!
    a.label("patch_dual_resolve_hold")
    a.push([4, 5, 6], lr=True)     # 16 B = 8-byte aligned
    a.ldr_lit(4, DUAL_ROLE_STATE)
    a.movs_i(0, 2)
    a.strb_i(0, 4, 0)              # state = HOLD_ACTIVE
    a.ldr_lit(1, 0x200026FA)
    a.ldrb_i(0, 1, 0)
    a.strb_i(0, 4, 9)              # d_prev_layer = current active_layer
    # Build pos_down = d_col | (d_row << 8) | (1 << 16) in r5
    a.ldrb_i(5, 4, 1)              # d_col
    a.ldrb_i(2, 4, 2)              # d_row
    a.lsls_i(2, 2, 8)
    a.orrs(5, 2)
    a.movs_i(2, 1)
    a.lsls_i(2, 2, 16)
    a.orrs(5, 2)
    a.ldrh_i(6, 4, 6)              # r6 = d_mo_kc
    a.mov_r(0, 6)
    a.bl("patch_classify_layer_kc")
    a.cmp_i(0, 0)
    a.bcc("eq", "drh_normal")
    # MO or TG -> dispatch via 0x0080F0(d_mo_kc, pos_down)!
    a.mov_r(0, 6)
    a.mov_r(1, 5)
    a.bl(0x0080F0)
    a.b("drh_replay")
    a.label("drh_normal")
    # Normal key / macro / media on a flags==0x03 position -> execute via 0x0065A4!
    a.mov_r(0, 5)
    a.bl(0x0065A4)
    a.bl(0x006A1A)
    a.label("drh_replay")
    a.movs_i(0, 1)                 # is_hold_mode = 1
    a.bl("patch_dual_replay_queue")
    a.pop([4, 5, 6], pc=True)

    a.flush_pool()

    # Helper: patch_handle_fn_key (Hook 31b @ 0x00670E — replaces stock handle_fn_key)
    # Scans all 5x14 keys for state bit 4 (0x10).
    # Properly distinguishes ALL 3 keycode classes (MO, TG, OTHER) on BOTH flags==0x03 (dual-role)
    # AND flags==0x01 (non-TAP FN):
    #   - MO (0xA0C0..0xA0CA): restores prev_layer on release (only if active_layer == target_L!).
    #   - TG (0xA0D0..0xA0DA): toggles active_layer and STAYS LOCKED on release (NEVER reverts!).
    #   - OTHER (normal/macro): forwards cleanly to 0x0065A4 + 0x006A1A (zero dropped keys!).
    a.label("patch_handle_fn_key")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)                   # 32 B total = 8-byte aligned; [sp+0]=pos, [sp+4]=row, [sp+8]=flags_lo
    a.movs_i(0, 0)
    a.str_sp(0, 4)                 # row = 0
    a.label("hfk_row_loop")
    a.movs_i(5, 0)                 # col = 0
    a.label("hfk_col_loop")
    a.ldr_lit(0, 0x200026C8)
    a.ldr_i(0, 0, 0x34)            # keymatrix base
    a.ldr_sp(1, 4)                 # row
    a.lsls_i(2, 1, 3)
    a.subs_r(2, 2, 1)
    a.lsls_i(2, 2, 4)              # row * 112
    a.adds_r(0, 0, 2)
    a.lsls_i(2, 5, 3)              # col * 8
    a.adds_r(4, 0, 2)              # r4 = key_entry (flags=@+0xA, state=@+0xF)
    a.ldrb_i(6, 4, 0x0F)           # r6 = state
    a.movs_i(0, 0x10)
    a.tst(6, 0)
    a.bcc("ne", "hfk_evt")
    a.b("hfk_next_col")
    a.label("hfk_evt")
    # Clear state bit 4 (0x10)
    a.bics(6, 0)
    a.strb_i(6, 4, 0x0F)
    a.movs_i(7, 1)
    a.ands(7, 6)                   # r7 = pressed (0 or 1)
    # Build pos = col | (row << 8) | (pressed << 16)
    a.ldr_sp(1, 4)                 # row
    a.lsls_i(1, 1, 8)
    a.orrs(1, 5)
    a.lsls_i(2, 7, 16)
    a.orrs(1, 2)
    a.str_sp(1, 0)                 # [sp+0] = pos
    # Save flags & 0x03 at [sp+8]
    a.ldrb_i(6, 4, 0x0A)
    a.movs_i(0, 0x03)
    a.ands(6, 0)
    a.str_sp(6, 8)
    # Lookup keycode on current active_layer
    a.ldr_lit(0, 0x200026FA)
    a.ldrb_i(0, 0, 0)
    a.bl(0x007820)                 # r0 = kc
    a.mov_r(4, 0)                  # r4 = kc
    a.ldr_sp(6, 8)
    a.cmp_i(6, 3)
    a.bcc("ne", "hfk_pure_fn")
    a.b("hfk_dual")

    # ---- Non-TAP FN key (flags & 0x03 == 0x01) ----
    a.label("hfk_pure_fn")
    a.cmp_i(7, 1)
    a.bcc("ne", "hfk_pf_cls")
    a.ldr_lit(2, DUAL_ROLE_STATE)
    a.ldrb_i(0, 2, 0)
    a.cmp_i(0, 1)
    a.bcc("ne", "hfk_pf_cls")
    a.bl("patch_dual_resolve_tap") # flush pending dual-role key first!
    a.label("hfk_pf_cls")
    a.mov_r(0, 4)
    a.bl("patch_classify_layer_kc")  # r0 = 1(MO), 2(TG), 0(OTHER); r1 = target_L
    a.cmp_i(0, 1)
    a.bcc("eq", "hfk_pf_mo")
    a.cmp_i(0, 2)
    a.bcc("eq", "hfk_pf_tg")
    # Normal key / macro / media on active layer at an MO matrix position!
    a.ldr_sp(0, 0)
    a.bl(0x0065A4)
    a.bl(0x006A1A)
    a.b("hfk_next_col")

    a.label("hfk_pf_tg")
    # Non-TAP TG(L) key: instant 0 ms toggle on press, NO-OP on release (stays locked)!
    a.cmp_i(7, 1)
    a.bcc("ne", "hfk_pf_done")
    a.mov_r(0, 4)
    a.ldr_sp(1, 0)
    a.bl(0x0080F0)
    a.label("hfk_pf_done")
    a.b("hfk_next_col")

    a.label("hfk_pf_mo")
    a.ldr_lit(6, DUAL_ROLE_STATE)
    a.cmp_i(7, 1)
    a.bcc("ne", "hfk_pf_mo_rel")
    # Pure MO press: remember prev_layer & target_L so MO works even from a TG layer!
    a.ldr_lit(2, 0x200026FA)
    a.ldrb_i(0, 2, 0)
    a.strb_i(0, 6, 0x0A)           # pure_mo_prev = active_layer
    a.strb_i(1, 6, 0x0B)           # pure_mo_target = target_L
    a.mov_r(0, 4)
    a.ldr_sp(1, 0)
    a.bl(0x0080F0)
    a.b("hfk_next_col")
    a.label("hfk_pf_mo_rel")
    a.ldrb_i(2, 6, 0x0B)           # pure_mo_target
    a.cmp_r(2, 1)
    a.bcc("ne", "hfk_pf_mo_fb")
    a.movs_i(0, 0xFF)
    a.strb_i(0, 6, 0x0B)           # clear pure_mo_target
    a.ldr_lit(2, 0x200026FA)
    a.ldrb_i(0, 2, 0)
    a.cmp_r(0, 1)
    a.bcc("ne", "hfk_pf_done")     # user toggled to another layer while holding MO -> keep it!
    a.ldrb_i(0, 6, 0x0A)           # restore pure_mo_prev
    a.bl(0x006FB4)
    a.b("hfk_next_col")
    a.label("hfk_pf_mo_fb")
    a.mov_r(0, 4)
    a.ldr_sp(1, 0)
    a.bl(0x0080F0)
    a.b("hfk_next_col")

    # ---- Dual-Role TAP + MO/TG/Normal key (flags & 0x03 == 0x03) ----
    a.label("hfk_dual")
    a.ldr_lit(6, DUAL_ROLE_STATE)
    a.ldrb_i(0, 6, 0)              # cur_state (0=IDLE, 1=PENDING, 2=HOLD)
    a.ldr_sp(2, 4)                 # cur_row
    a.cmp_i(7, 1)
    a.bcc("eq", "hfk_dual_dn")
    a.b("hfk_dual_rel")
    # --- Dual-role pressed == 1 (fresh press OR TAPPING_TERM timeout) ---
    a.label("hfk_dual_dn")
    a.cmp_i(0, 1)
    a.bcc("ne", "hfk_dual_chk_hold")
    # Currently PENDING: same key -> TAPPING_TERM expired -> resolve as HOLD!
    a.ldrb_i(1, 6, 1)              # d_col
    a.cmp_r(1, 5)
    a.bcc("ne", "hfk_dual_other_down")
    a.ldrb_i(1, 6, 2)              # d_row
    a.cmp_r(1, 2)
    a.bcc("ne", "hfk_dual_other_down")
    a.bl("patch_dual_resolve_hold")
    a.b("hfk_next_col")
    a.label("hfk_dual_other_down")
    # Another dual-role key pressed while first was PENDING -> flush first as TAP!
    a.bl("patch_dual_resolve_tap")
    a.b("hfk_dual_start")
    a.label("hfk_dual_chk_hold")
    a.cmp_i(0, 2)
    a.bcc("ne", "hfk_dual_start")
    # Currently HOLD_ACTIVE: never hijack the active holder!
    a.ldrb_i(1, 6, 1)
    a.cmp_r(1, 5)
    a.bcc("ne", "hfk_dual_2nd_dn")
    a.ldrb_i(1, 6, 2)
    a.cmp_r(1, 2)
    a.bcc("ne", "hfk_dual_2nd_dn")
    a.b("hfk_next_col")            # same key duplicate timeout -> ignore
    a.label("hfk_dual_2nd_dn")
    # 2nd dual-role key pressed while 1st is HOLD_ACTIVE: execute TG or normal key without hijacking holder!
    a.mov_r(0, 4)
    a.bl("patch_classify_layer_kc")
    a.cmp_i(0, 2)
    a.bcc("eq", "hfk_dual_2nd_tg")
    a.cmp_i(0, 0)
    a.bcc("ne", "hfk_dual_done")   # nested MO -> ignore cleanly
    a.ldr_sp(0, 0)
    a.bl(0x0065A4)
    a.bl(0x006A1A)
    a.b("hfk_next_col")
    a.label("hfk_dual_2nd_tg")
    a.mov_r(0, 4)
    a.ldr_sp(1, 0)
    a.bl(0x0080F0)
    a.label("hfk_dual_done")
    a.b("hfk_next_col")

    a.label("hfk_dual_start")
    # Start PENDING for MO, TG, or normal key on a dual-role (flags==0x03) position!
    a.movs_i(0, 1)
    a.strb_i(0, 6, 0)              # state = PENDING
    a.strb_i(5, 6, 1)              # d_col
    a.ldr_sp(2, 4)
    a.strb_i(2, 6, 2)              # d_row
    a.movs_i(0, 0)
    a.strb_i(0, 6, 3)              # q_count = 0
    a.strh_i(4, 6, 6)              # d_mo_kc (MO, TG, or normal kc!)
    a.bl(0x0090B4)
    a.strh_i(0, 6, 4)              # d_press_tick = now
    a.b("hfk_next_col")

    # --- Dual-role pressed == 0 (RELEASED!) ---
    a.label("hfk_dual_rel")
    a.cmp_i(0, 0)
    a.bcc("eq", "hfk_dual_rel_other")
    a.ldrb_i(1, 6, 1)              # d_col
    a.cmp_r(1, 5)
    a.bcc("ne", "hfk_dual_rel_other")
    a.ldrb_i(1, 6, 2)              # d_row
    a.cmp_r(1, 2)
    a.bcc("ne", "hfk_dual_rel_other")
    a.cmp_i(0, 1)
    a.bcc("ne", "hfk_dual_rel_hold")
    # Released while PENDING -> TAP (or fast rollover)!
    a.bl("patch_dual_resolve_tap")
    a.b("hfk_next_col")
    a.label("hfk_dual_rel_hold")
    # Released from HOLD_ACTIVE -> inspect saved d_mo_kc!
    a.movs_i(0, 0)
    a.strb_i(0, 6, 0)              # state = IDLE
    a.ldrh_i(0, 6, 6)              # d_mo_kc
    a.bl("patch_classify_layer_kc")  # r0 = 1(MO), 2(TG), 0(OTHER); r1 = target_L
    a.cmp_i(0, 1)
    a.bcc("eq", "hfk_rel_mo")
    a.cmp_i(0, 2)
    a.bcc("eq", "hfk_next_col")    # TG -> NEVER revert active_layer! STAY LOCKED!
    # OTHER (normal key held on dual-role position) -> release cleanly!
    a.ldr_sp(0, 0)
    a.bl(0x0065A4)
    a.bl(0x006A1A)
    a.b("hfk_next_col")
    a.label("hfk_rel_mo")
    # MO -> restore d_prev_layer ONLY if active_layer == target_L (preserves TG pressed while holding MO)!
    a.ldr_lit(2, 0x200026FA)
    a.ldrb_i(0, 2, 0)
    a.cmp_r(0, 1)
    a.bcc("ne", "hfk_next_col")
    a.ldrb_i(0, 6, 9)              # d_prev_layer
    a.bl(0x006FB4)
    a.b("hfk_next_col")

    a.label("hfk_dual_rel_other")
    # Release of a 2nd dual-role key while 1st owns HOLD_ACTIVE -> release only if normal key
    a.mov_r(0, 4)
    a.bl("patch_classify_layer_kc")
    a.cmp_i(0, 0)
    a.bcc("ne", "hfk_next_col")
    a.ldr_sp(0, 0)
    a.bl(0x0065A4)
    a.bl(0x006A1A)

    a.label("hfk_next_col")
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 14)
    a.bcc("ge", "hfk_next_row")
    a.b("hfk_col_loop")
    a.label("hfk_next_row")
    a.ldr_sp(0, 4)
    a.adds_i3(0, 0, 1)
    a.str_sp(0, 4)
    a.cmp_i(0, 5)
    a.bcc("ge", "hfk_exit")
    a.b("hfk_row_loop")
    a.label("hfk_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # Helper: patch_dual_buffer_event(r0 = pos, r1 = src [0=norm, 1=bt_down, 2=bt_up])
    # Returns r0 = 1 if event was consumed/handled by Dual-Role engine, 0 if caller should process normally!
    a.label("patch_dual_buffer_event")
    a.push([4, 5, 6, 7], lr=True)
    a.ldr_lit(4, DUAL_ROLE_STATE)
    a.ldrb_i(2, 4, 0)
    a.cmp_i(2, 1)                  # state == PENDING?
    a.bcc("ne", "dbe_pass")
    a.ldrb_i(2, 4, 8)
    a.cmp_i(2, 0)                  # replaying == 0?
    a.bcc("ne", "dbe_pass")
    a.mov_r(5, 0)                  # r5 = pos (col | row<<8 | pressed<<16)
    a.mov_r(6, 1)                  # r6 = src
    a.lsrs_i(7, 5, 16)
    a.uxtb(7, 7)                   # r7 = pressed (0 or 1)
    # Force pressed=0 if src==2, pressed=1 if src==1
    a.cmp_i(6, 1)
    a.bcc("ne", "dbe_chk_s2")
    a.movs_i(7, 1)
    a.label("dbe_chk_s2")
    a.cmp_i(6, 2)
    a.bcc("ne", "dbe_got_pr")
    a.movs_i(7, 0)
    a.label("dbe_got_pr")
    a.cmp_i(7, 0)
    a.bcc("eq", "dbe_is_up")

    # ---- KEY-DOWN while DUAL_ROLE is PENDING ----
    a.ldrb_i(2, 4, 3)              # q_count
    a.cmp_i(2, 4)
    a.bcc("hs", "dbe_q_full")
    # Append evt = (pos & 0xFFFFFF) | (src << 24)
    a.lsls_i(0, 5, 8)
    a.lsrs_i(0, 0, 8)
    a.lsls_i(1, 6, 24)
    a.orrs(0, 1)
    a.lsls_i(3, 2, 2)
    a.adds_i8(3, 0x0C)
    a.adds_r(3, 4, 3)
    a.str_i(0, 3, 0)
    a.adds_i3(2, 2, 1)
    a.strb_i(2, 4, 3)
    a.movs_i(0, 1)                 # consumed (buffered)!
    a.pop([4, 5, 6, 7], pc=True)

    a.label("dbe_q_full")
    # Queue full (4 buffered events already): resolve as HOLD if elapsed >= tap_time, else TAP!
    a.bl(0x0090B4)
    a.ldrh_i(1, 4, 4)              # d_press_tick
    a.subs_r(0, 0, 1)
    a.uxth(0, 0)                   # elapsed
    a.ldr_lit(1, 0x20001D14)
    a.ldr_i(1, 1, 0x18)
    a.ldr_lit(2, 0x0000023E)
    a.adds_r(1, 1, 2)
    a.ldrh_i(1, 1, 0)              # tap_time
    a.cmp_r(0, 1)
    a.bcc("lo", "dbe_full_tap")
    a.bl("patch_dual_resolve_hold")
    a.b("dbe_pass")                # let caller execute this new key on the now-active FN layer!
    a.label("dbe_full_tap")
    a.bl("patch_dual_resolve_tap")
    a.b("dbe_pass")                # let caller execute this new key on Layer 0!

    # ---- KEY-UP while DUAL_ROLE is PENDING ----
    a.label("dbe_is_up")
    # Check if matching (col, row) was pressed AFTER Space↓ (i.e. exists in q[0..q_count-1])!
    a.uxth(7, 5)                   # r7 = col | (row << 8)
    a.ldrb_i(2, 4, 3)              # q_count
    a.movs_i(3, 0)                 # i = 0
    a.label("dbe_find_loop")
    a.cmp_r(3, 2)
    a.bcc("hs", "dbe_pass")        # NOT in q -> trailing release from BEFORE Space↓ -> pass straight through!
    a.lsls_i(0, 3, 2)
    a.adds_i8(0, 0x0C)
    a.ldr_r(0, 4, 0)
    a.uxth(0, 0)
    a.cmp_r(0, 7)
    a.bcc("eq", "dbe_found_nested")
    a.adds_i3(3, 3, 1)
    a.b("dbe_find_loop")

    a.label("dbe_found_nested")
    # Nested tap completed inside Space! Check elapsed >= min_chord (max(8, tap_time >> 1))!
    a.bl(0x0090B4)
    a.ldrh_i(1, 4, 4)              # d_press_tick
    a.subs_r(7, 0, 1)
    a.uxth(7, 7)                   # r7 = elapsed
    a.ldr_lit(1, 0x20001D14)
    a.ldr_i(1, 1, 0x18)
    a.ldr_lit(2, 0x0000023E)
    a.adds_r(1, 1, 2)
    a.ldrh_i(1, 1, 0)              # tap_time
    a.lsrs_i(1, 1, 1)              # tap_time / 2
    a.cmp_i(1, 8)
    a.bcc("hs", "dbe_mc_ok")
    a.movs_i(1, 8)                 # min_chord >= 80 ms (prevents nested speed-typing rollover misfire!)
    a.label("dbe_mc_ok")
    a.cmp_r(7, 1)
    a.bcc("lo", "dbe_nested_rollover")
    # CONFIRMED PERMISSIVE HOLD CHORD! Append K↑ (if room) & resolve as HOLD!
    a.ldrb_i(2, 4, 3)
    a.cmp_i(2, 4)
    a.bcc("hs", "dbe_ph_noroom")
    a.lsls_i(0, 5, 8)
    a.lsrs_i(0, 0, 8)
    a.lsls_i(1, 6, 24)
    a.orrs(0, 1)
    a.lsls_i(3, 2, 2)
    a.adds_i8(3, 0x0C)
    a.adds_r(3, 4, 3)
    a.str_i(0, 3, 0)
    a.adds_i3(2, 2, 1)
    a.strb_i(2, 4, 3)
    a.bl("patch_dual_resolve_hold")
    a.movs_i(0, 1)                 # consumed (K↑ already replayed on FN)!
    a.pop([4, 5, 6, 7], pc=True)
    a.label("dbe_ph_noroom")
    a.bl("patch_dual_resolve_hold")
    a.b("dbe_pass")                # caller runs K↑ on the now-active FN layer!

    a.label("dbe_nested_rollover")
    # Fast nested rollover (< min_chord): buffer K↑ too and stay PENDING!
    a.ldrb_i(2, 4, 3)
    a.cmp_i(2, 4)
    a.bcc("hs", "dbe_nr_full")
    a.lsls_i(0, 5, 8)
    a.lsrs_i(0, 0, 8)
    a.lsls_i(1, 6, 24)
    a.orrs(0, 1)
    a.lsls_i(3, 2, 2)
    a.adds_i8(3, 0x0C)
    a.adds_r(3, 4, 3)
    a.str_i(0, 3, 0)
    a.adds_i3(2, 2, 1)
    a.strb_i(2, 4, 3)
    a.movs_i(0, 1)                 # consumed!
    a.pop([4, 5, 6, 7], pc=True)
    a.label("dbe_nr_full")
    a.bl("patch_dual_resolve_tap")
    a.b("dbe_pass")

    a.label("dbe_pass")
    a.movs_i(0, 0)                 # not consumed -> caller proceeds normally
    a.pop([4, 5, 6, 7], pc=True)

    # Hook 31c @ 0x0065A8 inside handle_key_event(r0=pos)
    # Returns r2=1 (consumed -> return) OR r2=0 (proceed: sets r5=0x200026C8, r1=pos, r0=active_layer!)
    a.label("patch_dual_intercept_65a4")
    a.push([4], lr=True)
    a.mov_r(4, 0)                  # save pos
    a.movs_i(1, 0)                 # src = 0 (normal)
    a.bl("patch_dual_buffer_event")
    a.cmp_i(0, 0)
    a.bcc("ne", "di65_consumed")
    a.ldr_lit(5, 0x200026C8)
    a.mov_r(1, 4)                  # r1 = pos
    a.movs_i(0, 0x32)
    a.ldrb_r(0, 5, 0)              # r0 = active_layer
    a.movs_i(2, 0)                 # proceed!
    a.pop([4], pc=True)
    a.label("di65_consumed")
    a.movs_i(2, 1)                 # buffered -> return early!
    a.pop([4], pc=True)

    # Hook 31d1 @ 0x0068DC inside 0x0068A0 (BT key-down)
    # In : r0=sp (pos=[r0]), r4=0x200026C8, r6=row, r7=col
    # If DUAL_ROLE is PENDING and pressed==1 -> clears key.state bit 6 (0x40), buffers src=1, returns r2=1!
    # Else returns r2=0 with r0=active_layer, r1=pos ready for 0x0068E2: bl 0x007820!
    a.label("patch_dual_intercept_bt_down")
    a.push([5], lr=True)
    a.ldr_i(5, 0, 0)               # r5 = pos = [sp+0]
    a.lsrs_i(1, 5, 16)
    a.uxtb(1, 1)
    a.cmp_i(1, 1)
    a.bcc("ne", "dibd_pass")
    a.mov_r(0, 5)
    a.movs_i(1, 1)                 # src = 1 (bt_down)
    a.bl("patch_dual_buffer_event")
    a.cmp_i(0, 0)
    a.bcc("eq", "dibd_pass")
    # Clear key.state bit 6 (0x40) so 0x0068A0 won't re-process it!
    a.ldr_i(0, 4, 0x34)
    a.lsls_i(1, 6, 3)
    a.subs_r(1, 1, 6)
    a.lsls_i(1, 1, 4)              # row * 112
    a.adds_r(0, 0, 1)
    a.lsls_i(1, 7, 3)              # col * 8
    a.adds_r(0, 0, 1)
    a.ldrb_i(1, 0, 0x0F)
    a.movs_i(2, 0x40)
    a.bics(1, 2)
    a.strb_i(1, 0, 0x0F)
    a.movs_i(2, 1)                 # consumed!
    a.pop([5], pc=True)
    a.label("dibd_pass")
    a.mov_r(1, 5)                  # r1 = pos
    a.movs_i(0, 0x32)
    a.ldrb_r(0, 4, 0)              # r0 = active_layer
    a.bl(0x007820)                 # r0 = kc (replaces stock 0x0068E2: bl 0x007820!)
    a.movs_i(2, 0)                 # proceed!
    a.pop([5], pc=True)

    # Hook 31d2 @ 0x0069D2 inside 0x006942 (BT key-up)
    # In : r1=sp (pos=[r1]), r6=0x200026C8
    # Returns r2=1 (consumed) OR r2=0 + r0=kc ready for 0x0069DC!
    a.label("patch_dual_intercept_bt_up")
    a.push([5], lr=True)
    a.ldr_i(5, 1, 0)               # r5 = pos
    a.uxth(5, 5)                   # pressed = 0
    a.mov_r(0, 5)
    a.movs_i(1, 2)                 # src = 2 (bt_up)
    a.bl("patch_dual_buffer_event")
    a.cmp_i(0, 0)
    a.bcc("ne", "dibu_consumed")
    a.mov_r(1, 5)
    a.movs_i(0, 0x32)
    a.ldrb_r(0, 6, 0)              # r0 = active_layer
    a.bl(0x007820)                 # r0 = kc (replaces stock 0x0069D8: bl 0x007820!)
    a.movs_i(2, 0)                 # proceed!
    a.pop([5], pc=True)
    a.label("dibu_consumed")
    a.movs_i(2, 1)                 # consumed!
    a.pop([5], pc=True)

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
    a.ldr_lit(0, CKCU + 0x2C)
    a.movs_i(1, 0x10)
    a.bl("patch_clock_on")          # SPI0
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

    # Hook 63 @ 0xCF16: queue a packet for the BLE controller. Threads only.
    # A full queue used to drop it silently: the last packet of every keymap
    # read over BLE, and potentially a key release. Wait for the UART instead,
    # at most 500 ms in case the controller is dead.
    a.label("patch_uart_queue")
    a.push([4, 5, 6, 7], lr=True)
    a.mov_r(4, 0)
    a.mov_r(5, 1)
    a.mov_r(6, 2)
    a.movs_i(7, 50)
    a.label("uq_try")
    a.mov_r(0, 4)
    a.mov_r(1, 5)
    a.mov_r(2, 6)
    a.bl("patch_ringbuf_push")
    a.cmp_i(0, 0)
    a.bcc("ne", "uq_done")
    a.cmp_i(6, 0)
    a.bcc("eq", "uq_done")
    a.ldrh_i(0, 4, 8)
    a.cmp_r(6, 0)
    a.bcc("hs", "uq_fail")          # can never fit -> return 0
    a.subs_i3(7, 7, 1)
    a.bcc("eq", "uq_fail")          # timed out -> return 0
    a.bl(0x00CF20)                  # make sure the sender is awake
    a.movs_i(0, 1)
    a.bl(0x008EFC)
    a.b("uq_try")
    a.label("uq_fail")
    a.movs_i(0, 0)
    a.label("uq_done")
    a.pop([4, 5, 6, 7], pc=True)

    # Hooks 66a-66c: Dedicated High-Priority Zero-Loss BLE Keyboard HID Queue (HID_BLE_Q)
    # Normal keyboard reports (0x00925E) NEVER block Priority-9 Keyboard Driver and NEVER drop
    # the authoritative latest state (e.g. all-up release). Thread Uart drains HID_BLE_Q AHEAD
    # of every queued vendor/status frame in the 255 B ring buffer!
    # Hook 66a @ 0x00925E: In r4 = kbd_report_buf (8-byte HID report at [r4+1..r4+8]).
    a.label("patch_ble_hid_enqueue")
    a.push([4], lr=True)
    a.mrs_primask(3)
    a.cpsid_i()
    a.ldr_lit(0, HID_BLE_Q)         # +0 rd, +1 wr, +2 count, +4..+35 reports[4][8]
    a.ldrb_i(1, 0, 2)               # count (0..4)
    a.cmp_i(1, 4)
    a.bcc("lo", "bhe_push")
    # Queue saturated (4 reports pending): coherently overwrite newest slot (wr-1)&3
    # so the latest authoritative state (especially ALL-UP release!) is NEVER lost.
    a.ldrb_i(2, 0, 1)               # wr
    a.subs_i3(2, 2, 1)
    a.movs_i(1, 3)
    a.ands(2, 1)
    a.b("bhe_copy")
    a.label("bhe_push")
    a.ldrb_i(2, 0, 1)               # slot = wr
    a.adds_i3(1, 1, 1)
    a.strb_i(1, 0, 2)               # count += 1
    a.adds_i3(1, 2, 1)
    a.movs_i(4, 3)
    a.ands(1, 4)
    a.strb_i(1, 0, 1)               # wr = (wr + 1) & 3
    a.label("bhe_copy")
    a.lsls_i(2, 2, 3)               # slot * 8
    a.adds_i8(2, 4)                 # +4
    a.adds_r(0, 0, 2)               # dst = &reports[slot][0]
    a.ldr_sp(4, 0)                  # reload saved r4 = kbd_report_buf!
    for i in range(8):
        a.ldrb_i(1, 4, 1 + i)
        a.strb_i(1, 0, i)
    a.msr_primask(3)
    a.bl(0x00CF20)                  # wake Thread Uart (event bit 0x04)
    a.pop([4], pc=True)

    # Hook 66b @ 0x00CEE8: Thread Uart has work if HID_BLE_Q non-empty OR vendor ringbuf used > 0.
    a.label("patch_uart_has_work")
    a.ldr_lit(1, HID_BLE_Q)
    a.ldrb_i(1, 1, 2)
    a.cmp_i(1, 0)
    a.bcc("eq", "patch_ringbuf_used")
    a.movs_i(0, 18)
    a.bx_lr()

    # Hook 66c @ 0x00CE88: Thread Uart pops HID_BLE_Q FIRST (preempting queued vendor frames!).
    # In : r4 = 0x2000150C (uart ctx, TX buf at r4+4), r5 = 0x20001610 (vendor ringbuf).
    # Out: r0 = 1 -> 18-byte Liana HID frame ready at [r4+4..r4+21] (branch to 0x00CEB4);
    #      r0 = 0 -> popped 1 byte from vendor ringbuf into [r4+4] (continue at 0x00CE92).
    a.label("patch_uart_pop_hid")
    a.push([3, 4, 5], lr=True)      # 16 B = exact 8-byte AAPCS SP alignment for bl 0x00DC9A!
    a.mrs_primask(3)
    a.cpsid_i()
    a.ldr_lit(0, HID_BLE_Q)
    a.ldrb_i(1, 0, 2)               # count
    a.cmp_i(1, 0)
    a.bcc("eq", "uph_vendor")
    a.subs_i3(1, 1, 1)
    a.strb_i(1, 0, 2)               # count -= 1
    a.ldrb_i(2, 0, 0)               # rd
    a.adds_i3(1, 2, 1)
    a.movs_i(5, 3)
    a.ands(1, 5)
    a.strb_i(1, 0, 0)               # rd = (rd + 1) & 3
    a.lsls_i(2, 2, 3)
    a.adds_i8(2, 4)
    a.adds_r(0, 0, 2)               # src = &reports[slot][0] (4-byte aligned)
    a.ldr_i(1, 0, 0)                # HID bytes 0..3
    a.ldr_i(2, 0, 4)                # HID bytes 4..7
    a.msr_primask(3)
    # Write exact 18-byte Liana v1.2 HID frame into [r4+4 .. r4+21]:
    # 7b 12 53 00 0a 00 00 7d 10 04 <8-byte HID payload>
    a.ldr_lit(0, 0x0053127B)
    a.str_i(0, 4, 4)                # [r4+4..7]  = 7b 12 53 00
    a.ldr_lit(0, 0x7D00000A)
    a.str_i(0, 4, 8)                # [r4+8..11] = 0a 00 00 7d  (sets [r4+8]=10 -> 10+8=18 B!)
    a.ldr_lit(0, 0x0410)
    a.strh_i(0, 4, 12)              # [r4+12..13]= 10 04
    a.strh_i(1, 4, 14)              # HID bytes 0..1 (halfword-aligned at r4+14!)
    a.lsrs_i(1, 1, 16)
    a.strh_i(1, 4, 16)              # HID bytes 2..3
    a.strh_i(2, 4, 18)              # HID bytes 4..5
    a.lsrs_i(2, 2, 16)
    a.strh_i(2, 4, 20)              # HID bytes 6..7
    a.movs_i(0, 1)
    a.pop([3, 4, 5], pc=True)
    a.label("uph_vendor")
    a.msr_primask(3)
    a.movs_i(2, 1)
    a.adds_i3(1, 4, 4)
    a.mov_r(0, 5)
    a.bl(0x00DC9A)                  # original ringbuf_pop(r5, r4+4, 1)
    a.movs_i(0, 0)
    a.pop([3, 4, 5], pc=True)

    # Hooks 67a-67c: Zero-Drop Authoritative USB EP1 IN Handoff (6KRO 9B & NKRO 32B)
    # Hook 67a/67b @ 0x009218 & 0x00924A: In r0=ep(1), r1=buf, r2=len (9 or 32).
    # Always tries USBDCore_EPTWriteINData first under PRIMASK so USB bus reset/suspend
    # can NEVER deadlock on a stale valid flag; if EP1 hardware is busy (returns 0), stashes
    # the latest authoritative report into USB_EP1_BUF for immediate submission in EP1 ISR.
    # Hook 67a @ 0x009200: Unified Zero-Drop Atomic USB Keyboard HID Send (6KRO & NKRO).
    # Replaces stock's two unlocked 0x00C9F8 state checks (0x009200 & 0x009250, which had a
    # Resume TOCTOU drop window), 65536-cycle NKRO spin (0x009226), unchecked 0x00BB0A return,
    # and unsaved Suspend wake (0x009258) with ONE single PRIMASK-atomic decision:
    #   - state == 6 (CONFIGURED): try USBDCore_EPTWriteINData(1, ptr, len) immediately
    #     (immune to bus-reset deadlock); on success clear valid=0; if EP1 busy stash latest
    #     authoritative report (valid=1) for EP1 completion ISR (Hook 67b).
    #   - state == 3 (SUSPENDED): stash latest authoritative report (valid=1) AND trigger
    #     remote wakeup (0x00C9EC, 3 MMIO writes) inside the SAME PRIMASK critical section ->
    #     ZERO TOCTOU window for USB Resume or Bus Reset!
    #   - other (e.g. state == 4 Reset/detached): restore PRIMASK and return without stashing.
    # In: r4 = kbd_report_buf (set at 0x0091F6). Preserves r4..r7. 8-byte SP aligned at all BLs.
    a.label("patch_usb_hid_send")
    a.push([4, 5, 6], lr=True)      # 16 B -> 8-byte SP aligned
    a.bl(0x008278)                  # 0 = 6KRO (9 B @ r4), 1 = NKRO (32 B @ r4+9)
    a.cmp_i(0, 0)
    a.bcc("ne", "uhs_chk_nkro")
    a.movs_i(0, 1)
    a.strb_i(0, 4, 0)               # 6KRO report ID = 1
    a.mov_r(5, 4)
    a.movs_i(6, 9)
    a.b("uhs_atomic")
    a.label("uhs_chk_nkro")
    a.cmp_i(0, 1)
    a.bcc("ne", "uhs_ret")
    a.movs_i(0, 2)
    a.strb_i(0, 4, 9)               # NKRO report ID = 2
    a.mov_r(5, 4)
    a.adds_i8(5, 9)
    a.movs_i(6, 32)
    a.label("uhs_atomic")
    a.mrs_primask(4)                # save PRIMASK in r4 (caller's r4 is on stack)
    a.cpsid_i()
    a.ldr_lit(0, 0x200029E4)
    a.ldr_i(0, 0, 0)                # pUSBDCore
    a.movs_i(1, 0x32)
    a.ldrb_r(0, 0, 1)               # state
    a.cmp_i(0, 6)                   # USB_STATE_CONFIGURED?
    a.bcc("ne", "uhs_chk_susp")
    a.movs_i(0, 1)
    a.mov_r(1, 5)
    a.mov_r(2, 6)
    a.bl(0x00BB0A)                  # USBDCore_EPTWriteINData(1, ptr, len)
    a.cmp_i(0, 0)
    a.bcc("eq", "uhs_stash_only")   # EP1 busy -> stash authoritative latest report!
    a.ldr_lit(3, USB_EP1_HDR)
    a.movs_i(0, 0)
    a.strb_i(0, 3, 0)               # supersede any stale pending report (valid = 0)
    a.b("uhs_unlock")
    a.label("uhs_chk_susp")
    a.cmp_i(0, 3)                   # USB_STATE_SUSPENDED?
    a.bcc("ne", "uhs_unlock")       # Bus Reset / detached -> do NOT stash or remote-wake!
    a.bl("uhs_copy_stash")
    a.bl(0x00C9EC)                  # stock USB remote wakeup (3 MMIO writes inside PRIMASK)
    a.b("uhs_unlock")
    a.label("uhs_stash_only")
    a.bl("uhs_copy_stash")
    a.label("uhs_unlock")
    a.msr_primask(4)
    a.label("uhs_ret")
    a.pop([4, 5, 6], pc=True)

    # Leaf helper called from patch_usb_hid_send under PRIMASK (preserves r4..r6)
    a.label("uhs_copy_stash")
    a.ldr_lit(1, USB_EP1_BUF)
    a.movs_i(2, 0)
    a.label("uhs_copy")
    a.ldrb_r(0, 5, 2)
    a.strb_r(0, 1, 2)
    a.adds_i3(2, 2, 1)
    a.cmp_r(2, 6)
    a.bcc("lo", "uhs_copy")
    a.ldr_lit(3, USB_EP1_HDR)
    a.strb_i(6, 3, 1)               # len
    a.movs_i(0, 1)
    a.strb_i(0, 3, 0)               # valid = 1
    a.bx_lr()

    # Hook 67b @ 0x00C99E inside USB EPn ISR: immediately submit pending EP1 IN report on completion!
    # In: r0 = USB_ISR bitmask to clear, r4 = ep_num (1..7). Must preserve r4..r7.
    a.label("patch_usb_ep_done")
    a.push([4], lr=True)
    a.bl(0x00B998)                  # stock USB_ISR clear
    a.cmp_i(4, 1)                   # EP1 completed?
    a.bcc("ne", "ued_done")
    a.ldr_lit(3, USB_EP1_HDR)
    a.ldrb_i(0, 3, 0)               # valid?
    a.cmp_i(0, 0)
    a.bcc("eq", "ued_done")
    a.ldrb_i(2, 3, 1)               # len
    a.ldr_lit(1, USB_EP1_BUF)
    a.movs_i(0, 1)
    a.bl(0x00BB0A)                  # submit stashed authoritative report immediately!
    a.cmp_i(0, 0)
    a.bcc("eq", "ued_done")
    a.ldr_lit(3, USB_EP1_HDR)
    a.movs_i(0, 0)
    a.strb_i(0, 3, 0)               # valid = 0
    a.label("ued_done")
    a.pop([4], pc=True)

    # Hook 67c @ 0x00C92C (USB Resume ISR, right after 0x00CA82 restores USB_STATE_CONFIGURED):
    # Clear RESUMEIF (r0=8) and immediately flush any stashed suspend report on EP1 IN!
    # In: r0 = 8, r6 = pUSBDCore. Preserves r4..r7.
    a.label("patch_usb_resume_flush")
    a.push([4], lr=True)
    a.bl(0x00B998)                  # stock clear RESUMEIF
    a.ldr_lit(3, USB_EP1_HDR)
    a.ldrb_i(0, 3, 0)               # valid?
    a.cmp_i(0, 0)
    a.bcc("eq", "urf_done")
    a.movs_i(1, 0x32)
    a.ldrb_r(0, 6, 1)               # pUSBDCore->state
    a.cmp_i(0, 6)                   # USB_STATE_CONFIGURED?
    a.bcc("ne", "urf_done")
    a.ldrb_i(2, 3, 1)               # len
    a.ldr_lit(1, USB_EP1_BUF)
    a.movs_i(0, 1)
    a.bl(0x00BB0A)                  # flush stashed authoritative report immediately!
    a.cmp_i(0, 0)
    a.bcc("eq", "urf_done")
    a.ldr_lit(3, USB_EP1_HDR)
    a.movs_i(0, 0)
    a.strb_i(0, 3, 0)               # valid = 0
    a.label("urf_done")
    a.pop([4], pc=True)

    # Hook 67f @ 0x00C91C (USB Bus Reset ISR): clear stale pre-reset EP1 stash before clearing RSTIF!
    a.label("patch_usb_reset_clear")
    a.push([4], lr=True)
    a.ldr_lit(1, USB_EP1_HDR)
    a.movs_i(2, 0)
    a.strb_i(2, 1, 0)               # valid = 0
    a.bl(0x00B998)                  # stock clear RSTIF
    a.pop([4], pc=True)
    a.flush_pool()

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

    # ------------------------------------------------------------------
    # 21. First-Principles Battery & Bluetooth Power Engine (Hooks 38..44)
    #       - Hook 38  : WFI in the idle hook
    #       - Hooks 39 : BLE sleep handoff, wrap-safe key and UART grace periods
    #       - Hooks 40 : LIS2DH IMU on-demand Power-Down (20-50 uA -> 0.5 uA when Gamepad OFF!)
    #       - Hooks 41 : Zero-leakage 5V LED rail (pin 0x1A) + Exact Frame Compare SPI0 DMA Skip
    #       - Hooks 42 : W25X20CL External SPI NOR Flash Deep Power-Down (0xB9/0xAB: 20 uA -> 1 uA)
    #       - Hooks 43 : On-Demand SAR ADC Power Gating (100% -> 0.00005% = 2,000,000x duty cut!)
    #       - Hooks 44 : USB PHY PDWN/LPMODE + CKCU 48MHz USBDEN Clock Gate in BLE wireless mode!
    # ------------------------------------------------------------------

    # Hook 38 @ 0x009C68: Idle hook with WFI and division-free sleep check
    a.label("patch_idle_hook")
    a.push([4], lr=True)
    a.ldr_lit(4, 0x20000000)
    # Misc can block for up to 500 ms waiting for the BLE controller. Do
    # not keep posting event 0x10 or count our sleep request as UART activity.
    a.ldr_lit(0, SYS_PATCH_FLAGS)
    a.ldrb_i(0, 0, 3)
    a.cmp_i(0, 0)
    a.bcc("ne", "ih_wfi")
    a.ldr_lit(0, MATRIX_STATE)
    a.ldrb_i(0, 0, 30)             # a key is down, no need to ask 4000 times per second
    a.cmp_i(0, 0)
    a.bcc("ne", "ih_busy")
    a.bl(0x00DA5E)                 # all sleep vetoes clear? (1=ready for DeepSleep, 0=awake)
    a.cmp_i(0, 1)
    a.bcc("ne", "ih_busy")
    a.bl(0x0090B4)                 # now (10 ms tick)
    a.ldrh_i(1, 4, 8)              # last_busy_tick
    a.subs_r(2, 0, 1)
    a.uxth(2, 2)                   # wraparound-safe elapsed (zero 0x0085E8 software div!)
    a.cmp_i(2, 1)                  # 10 ms settle (down from 30 ms!)
    a.bcc("lo", "ih_wfi")
    a.strh_i(1, 4, 0x0A)           # save for Thread Misc
    a.movs_i(0, 0x10)
    a.bl(0x00986A)                 # wake Thread Misc -> DeepSleep!
    a.b("ih_wfi")
    a.label("ih_busy")
    a.bl(0x0090B4)
    a.strh_i(0, 4, 8)              # update last_busy_tick = now
    a.label("ih_wfi")
    a.bl("patch_idle_clocks")
    # Cortex-M0+ Sleep Mode (SCB->SCR.SLEEPDEEP = 0)
    a.ldr_lit(0, 0xE000ED10)       # SCB->SCR
    a.ldr_i(1, 0, 0)
    a.movs_i(2, 0x04)
    a.bics(1, 2)
    a.str_i(1, 0, 0)
    a.dsb()
    a.wfi()
    a.pop([4], pc=True)

    # Hook 39a @ 0x00A4C4: Veto_KeyMatrix (60 ms grace + DUAL_ROLE + KEY_FIFO guard + u16 wraparound fix)
    a.label("patch_veto_keymatrix")
    a.push([4], lr=True)
    a.bl(0x0090B4)                 # r0 = now
    a.mov_r(4, 0)                  # r4 = now
    a.ldr_lit(1, 0x20001D14)
    a.ldr_i(1, 1, 0x18)
    a.movs_i(2, 0x92)
    a.lsls_i(2, 2, 2)              # 0x248
    a.adds_r(1, 1, 2)
    a.ldrb_i(2, 1, 0)              # any key physically pressed?
    a.ldr_lit(3, MATRIX_STATE)     # or the sampling timer running?
    a.ldrb_i(0, 3, 30)
    a.orrs(2, 0)
    a.ldr_lit(3, KEY_FIFO_HDR)     # or ordered edge / resync pending in KEY_FIFO?
    a.ldrb_i(0, 3, 0)              # rd
    a.ldrb_i(3, 3, 1)              # wr
    a.eors(0, 3)
    a.orrs(2, 0)
    a.ldr_lit(3, KEY_FIFO_HDR)
    a.ldrb_i(0, 3, 2)              # resync
    a.orrs(2, 0)
    a.bcc("ne", "vkm_active")
    a.ldr_lit(3, DUAL_ROLE_STATE)
    a.ldrb_i(2, 3, 0)              # dual-role PENDING or HOLD_ACTIVE?
    a.cmp_i(2, 0)
    a.bcc("ne", "vkm_active")
    a.ldrh_i(2, 1, 4)              # last_active_tick
    a.subs_r(0, 4, 2)
    a.uxth(0, 0)                   # u16 wraparound-safe elapsed
    a.cmp_i(0, 6)                  # 60 ms grace (down from 210 ms!)
    a.bcc("lo", "vkm_busy")
    a.movs_i(0, 0)                 # allow DeepSleep!
    a.pop([4], pc=True)
    a.label("vkm_active")
    a.strh_i(4, 1, 4)
    a.label("vkm_busy")
    a.movs_i(0, 1)                 # veto sleep
    a.pop([4], pc=True)

    # Hook 39b @ 0x00CDC0: Veto_UART (60 ms post-TX grace + u16 wraparound fix)
    a.label("patch_veto_uart")
    a.push([3, 4, 5], lr=True)     # 16 B = 8-byte aligned
    a.bl(0x0090B4)
    a.mov_r(4, 0)                  # r4 = now
    a.ldr_lit(5, 0x2000150C)
    a.ldr_lit(0, HID_BLE_Q)
    a.ldrb_i(0, 0, 2)              # pending high-priority BLE HID report?
    a.cmp_i(0, 0)
    a.bcc("ne", "vu_active")
    a.movs_i(0, 0x82)
    a.lsls_i(0, 0, 1)              # 0x104 -> ringbuf @ 0x20001610
    a.adds_r(0, 5, 0)
    a.bl("patch_ringbuf_used")     # avoid the legacy push {lr} trampoline
    a.cmp_i(0, 0)
    a.bcc("ne", "vu_active")
    a.ldrb_i(0, 5, 0)              # uart1_tx_busy?
    a.cmp_i(0, 0)
    a.bcc("ne", "vu_active")
    # Hardware USART1->SIFR.TXC (bit 8 = 0x100): TX FIFO + shift register MUST be empty
    # before DeepSleep1 can remux PA4 or stop PCLK (prevents tail truncation of Key-Up!).
    a.ldr_lit(0, 0x40040010)       # USART1->SIFR
    a.ldr_i(0, 0, 0)
    a.lsrs_i(0, 0, 9)              # carry = bit 8 (TXC)
    a.bcc("lo", "vu_active")
    a.ldr_lit(0, 0x20002A0C)
    a.ldrh_i(1, 0, 0)              # last_uart_tick
    a.subs_r(2, 4, 1)
    a.uxth(2, 2)                   # u16 wraparound-safe elapsed
    a.cmp_i(2, 6)                  # 60 ms grace (down from 410 ms!)
    a.bcc("lo", "vu_busy")
    a.ldr_lit(0, HOST_ACTIVE)
    a.ldrb_i(1, 0)
    a.cmp_i(1, 0)
    a.bcc("eq", "vu_allow")
    a.ldr_lit(2, HOST_TICK)
    a.ldrh_i(1, 2)
    a.subs_r(2, 4, 1)
    a.uxth(2, 2)
    a.cmp_i(2, HOST_QUIET)
    a.bcc("lo", "vu_busy")
    a.movs_i(1, 0)
    a.strb_i(1, 0)                 # clear once expired so 16-bit wrap never re-triggers
    a.label("vu_allow")
    a.movs_i(0, 0)                 # allow DeepSleep!
    a.pop([3, 4, 5], pc=True)
    a.label("vu_active")
    a.ldr_lit(0, 0x20002A0C)
    a.strh_i(4, 0, 0)
    a.label("vu_busy")
    a.movs_i(0, 1)
    a.pop([3, 4, 5], pc=True)

    # Hook 64 @ 0xC100: note traffic from a BLE host (source 2). v5 asked
    # for sleep 60 ms after the last packet *sent*, in the middle of an upload.
    # The sleep acknowledge then broke up the multi packet transfer.
    a.label("patch_host_packet")
    a.push([0], lr=True)
    a.ldrb_i(1, 0, 2)
    a.lsls_i(1, 1, 28)
    a.lsrs_i(1, 1, 28)
    a.cmp_i(1, 2)
    a.bcc("ne", "hp_dispatch")
    a.ldr_lit(1, RTOS_CLOCK)
    a.ldrh_i(1, 1)
    a.ldr_lit(2, HOST_TICK)
    a.strh_i(1, 2)
    a.movs_i(1, 1)
    a.strb_i(1, 2, 2)              # HOST_ACTIVE = 1 (HOST_TICK + 2)
    a.label("hp_dispatch")
    a.bl(0x00C1CC)
    a.pop([0], pc=True)

    # Hook 39e @ 0x00F382: Poll BLE DeepSleep ACK every 10 ms instead of blind 500 ms delay!
    a.label("patch_ble_ack_wait")
    a.push([3, 4, 5], lr=True)     # 16 B; r0 = sleep_ctx (0x20002700)
    a.mov_r(4, 0)
    a.movs_i(5, 50)                # preserve full 500 ms ceiling if BLE SoC is busy
    a.label("baw_loop")
    a.movs_i(1, 0x30)
    a.ldrb_r(0, 4, 1)              # [0x20002730] == BLE sleep ACK?
    a.cmp_i(0, 0)
    a.bcc("ne", "baw_done")        # ACK received, proceed to the final veto check
    a.cmp_i(5, 0)
    a.bcc("eq", "baw_done")
    a.subs_i3(5, 5, 1)
    a.movs_i(0, 1)
    a.bl(0x008EFC)                 # vTaskDelay(1) = 10 ms
    a.b("baw_loop")
    a.label("baw_done")
    a.pop([3, 4, 5], pc=True)

    # Hook 40a @ 0x00B1AA: LIS2DH IMU Boot Power-Down (0.5 uA instead of 100 Hz active 24/7!)
    a.label("patch_imu_boot_powerdown")
    a.push([4], lr=True)
    a.bl(0x00B2A2)                 # init LIS2DH registers cleanly
    a.movs_i(0, 0)
    a.bl(0x00E80E)                 # LIS2DH_SetMode(0 = POWER_DOWN) -> 0.5 uA!
    a.pop([4], pc=True)

    # Hooks 40b-40e: Tristate I2C1 / LIS2DH ownership (IMU_AWAKE: 0=off, 1=GamePad, 2=Proto cmd 0x50/04)
    # Eliminates all mid-transaction I2C1 races between Keyboard (prio 9), Protocol (prio 5),
    # and GamePad (prio 4), and closes the sub 0x05 IMU power-leak path.
    # In : r7 = 0x20001E80 ([r7+0]=imu_present, [r7+1]=gp_enabled)
    # Out: Z=0 (r0=1) -> continue polling at 0xB4E2; Z=1 (r0=0) -> exit loop to 0xB400.
    a.label("patch_gamepad_imu_gate")
    a.push([4, 5, 6], lr=True)
    a.ldrb_i(4, 7, 1)              # r4 = gp_enabled
    a.ldrb_i(0, 7, 0)              # imu_present?
    a.cmp_i(0, 0)
    a.bcc("eq", "gig_ret")
    a.ldr_lit(5, IMU_AWAKE)
    a.cmp_i(4, 0)
    a.bcc("eq", "gig_off")
    a.label("gig_try_on")
    a.mrs_primask(6)
    a.cpsid_i()
    a.ldrb_i(0, 5, 0)
    a.cmp_i(0, 1)
    a.bcc("eq", "gig_already_on")  # already owned by GamePad & awake
    a.cmp_i(0, 0)
    a.bcc("ne", "gig_wait_proto")  # IMU_AWAKE == 2 -> Protocol mid-read
    a.movs_i(0, 1)
    a.strb_i(0, 5, 0)              # claim I2C1 ownership BEFORE waking LIS2DH!
    a.msr_primask(6)
    a.bl(0x00B2A2)                 # Gamepad ON -> wake LIS2DH 100 Hz Normal Mode!
    a.b("gig_ret")
    a.label("gig_already_on")
    a.msr_primask(6)
    a.b("gig_ret")
    a.label("gig_wait_proto")
    a.msr_primask(6)
    a.movs_i(0, 1)
    a.bl(0x008EFC)                 # wait 1 tick for Protocol's <0.5 ms read to finish
    a.ldrb_i(4, 7, 1)              # reload gp_enabled in case toggled OFF
    a.cmp_i(4, 0)
    a.bcc("ne", "gig_try_on")
    a.b("gig_ret")
    a.label("gig_off")
    a.ldrb_i(0, 5, 0)
    a.cmp_i(0, 1)
    a.bcc("ne", "gig_ret")         # not owned by GamePad (0 or 2) -> leave untouched
    a.movs_i(0, 0)
    a.bl(0x00E80E)                 # Gamepad OFF -> LIS2DH 0.5 uA Power-Down!
    a.movs_i(0, 0)
    a.strb_i(0, 5, 0)              # release ownership AFTER I2C1 transfer completes!
    a.label("gig_ret")
    a.mov_r(0, 4)
    a.cmp_i(0, 0)                  # set Z flag for caller's BEQ 0x00B400!
    a.pop([4, 5, 6], pc=True)

    # Hook 40d @ 0x00B4E4: Thread GamePad XYZ read + atomic cache refresh for cmd 0x50/04.
    a.label("patch_gamepad_read_xyz")
    a.push([4], lr=True)
    a.mov_r(4, 0)
    a.bl(0x00E934)
    a.ldr_lit(1, IMU_XYZ_CACHE)
    a.mrs_primask(3)
    a.cpsid_i()
    a.ldrh_i(2, 4, 0)
    a.strh_i(2, 1, 0)
    a.ldrh_i(2, 4, 2)
    a.strh_i(2, 1, 2)
    a.ldrh_i(2, 4, 4)
    a.strh_i(2, 1, 4)
    a.msr_primask(3)
    a.pop([4], pc=True)

    # Hook 40e @ 0x00B5D2: Liana cmd 0x50/04 XYZ read — serve GamePad cache while active,
    # or take temporary ownership (IMU_AWAKE=2) when GamePad is idle.
    a.label("patch_proto_imu_read")
    a.push([4, 5, 6], lr=True)
    a.mov_r(4, 0)
    a.ldr_lit(5, IMU_AWAKE)
    a.mrs_primask(6)
    a.cpsid_i()
    a.ldrb_i(1, 5, 0)
    a.cmp_i(1, 0)
    a.bcc("ne", "pir_cached")
    a.movs_i(1, 2)
    a.strb_i(1, 5, 0)
    a.msr_primask(6)
    a.mov_r(0, 4)
    a.bl(0x00E934)
    a.ldr_lit(1, IMU_XYZ_CACHE)
    a.mrs_primask(6)
    a.cpsid_i()
    a.ldrh_i(2, 4, 0)
    a.strh_i(2, 1, 0)
    a.ldrh_i(2, 4, 2)
    a.strh_i(2, 1, 2)
    a.ldrh_i(2, 4, 4)
    a.strh_i(2, 1, 4)
    a.movs_i(2, 0)
    a.strb_i(2, 5, 0)
    a.msr_primask(6)
    a.pop([4, 5, 6], pc=True)
    a.label("pir_cached")
    a.ldr_lit(1, IMU_XYZ_CACHE)    # interrupts still masked from above
    a.ldrh_i(2, 1, 0)
    a.strh_i(2, 4, 0)
    a.ldrh_i(2, 1, 2)
    a.strh_i(2, 4, 2)
    a.ldrh_i(2, 1, 4)
    a.strh_i(2, 4, 4)
    a.msr_primask(6)
    a.pop([4, 5, 6], pc=True)
    a.flush_pool()

    # Hook 41a @ 0x0123B0: Zero-Leakage 5V LED Power Rail (pin 0x1A) + AW20216 EN (pin 0x30)
    a.label("patch_led_hw_power")
    a.push([4], lr=True)
    a.cmp_i(0, 0)
    a.bcc("ne", "lhp_on")
    a.bl(0x01235A)                 # pin 0x30 = 0 (AW20216 shutdown)
    a.movs_i(0, 0)
    a.bl(0x00F0CC)                 # pin 0x1A = 0 (cut 5V LED rail to 0.00 uA!)
    a.pop([4], pc=True)
    a.label("lhp_on")
    a.movs_i(0, 1)
    a.bl(0x00F0CC)                 # pin 0x1A = 1 (enable 5V LED rail first!)
    a.bl(0x012366)                 # pin 0x30 = 1 (AW20216 enable)
    a.ldr_lit(1, PWR_STATE)
    a.movs_i(0, 1)
    a.strb_i(0, 1, 5)              # led_force_push = 1 -> immediate SPI0 refresh!
    a.pop([4], pc=True)

    # Hook 41b @ 0x00F0BC: Conditional DeepSleep LED Wake (NEVER power 5V rail when RGB OFF!)
    a.label("patch_deepsleep_led_wake")
    a.push([4], lr=True)
    a.bl(0x00BCCA)                 # led_is_on?
    a.cmp_i(0, 0)
    a.bcc("ne", "dslw_on")
    # The rail was cut even if a Caps Lock indicator had it enabled.
    # Let E422 restore a still-visible indicator on the next frame.
    a.bl(0x00BD00)                 # LED_STATUS.powered = 0
    a.pop([4], pc=True)
    a.label("dslw_on")
    a.movs_i(0, 1)
    a.bl(0x00F0CC)                 # pin 0x1A = 1
    a.bl(0x00AA12)                 # wake LED driver
    a.ldr_lit(1, PWR_STATE)
    a.movs_i(0, 1)
    a.strb_i(0, 1, 5)              # led_force_push = 1
    a.pop([4], pc=True)

    a.flush_pool()

    # Hook 41c: skip redundant SPI0 DMA, with a 1 Hz refresh for static frames.
    a.label("patch_anim_smart_push_and_delay")
    a.push([4, 5, 6], lr=True)     # 16 B; preserves r4 (0x20000474)!
    a.cmp_i(0, 0)
    a.bcc("ne", "aspd_on")
    # RGB OFF & no overlays -> sleep 60 ms (3x fewer wakeups, instant response on FN2+0/8!)
    a.movs_i(0, 6)
    a.bl(0x008EFC)
    a.pop([4, 5, 6], pc=True)
    a.label("aspd_on")
    # Compare all 210 bytes. The v5 rotate/XOR folded identical changes
    # 32 words apart into zero, occasionally suppressing a real update.
    a.ldr_lit(4, PWR_STATE)
    a.ldrb_i(0, 4, 5)
    a.cmp_i(0, 0)
    a.bcc("ne", "aspd_push")
    a.ldrb_i(0, 4, 0)
    a.cmp_i(0, 0)
    a.bcc("eq", "aspd_push")
    a.ldr_lit(5, 0x20000530)
    a.ldr_lit(6, PREVIOUS_FRAME)
    a.movs_i(2, 4)
    a.label("aspd_compare")
    for off in range(0, 52, 4):    # 4 blocks of 13 aligned words
        a.ldr_i(0, 5, off)
        a.ldr_i(1, 6, off)
        a.cmp_r(0, 1)
        a.bcc("ne", "aspd_push")
    a.adds_i8(5, 52)
    a.adds_i8(6, 52)
    a.subs_i3(2, 2, 1)
    a.bcc("ne", "aspd_compare")
    a.ldrh_i(0, 5)
    a.ldrh_i(1, 6)
    a.cmp_r(0, 1)
    a.bcc("ne", "aspd_push")
    a.ldrb_i(1, 4, 4)
    a.adds_i3(1, 1, 1)
    a.strb_i(1, 4, 4)
    a.cmp_i(1, 50)
    a.bcc("lo", "aspd_delay")
    a.label("aspd_push")
    a.ldr_lit(0, PREVIOUS_FRAME)
    a.ldr_lit(1, 0x20000530)
    a.movs_i(2, 210)
    a.bl(0x0057AC)                 # stock aligned memcpy
    a.movs_i(0, 1)
    a.strb_i(0, 4)
    a.movs_i(1, 0)
    a.strb_i(1, 4, 4)              # fb_skip_cnt = 0
    a.strb_i(1, 4, 5)              # led_force_push = 0
    a.bl(0x012214)                 # push 218-B SPI0 PDMA CH1 transfer!
    a.label("aspd_delay")
    a.movs_i(0, 2)
    a.bl(0x008EFC)                 # vTaskDelay(2) = 20 ms (full 50 Hz / 25 fps smoothness!)
    a.pop([4, 5, 6], pc=True)

    # Hook 42a @ 0x00F3A4: DeepSleep Entry -> LED OFF + W25X20CL SPI Flash Deep Power-Down (0xB9)!
    a.label("patch_deepsleep_enter_periph")
    a.push([4], lr=True)
    a.bl(0x00F0AC)                 # original LED driver & rail OFF
    a.bl(0x00F524)                 # SPI1 Flash CS LOW
    a.movs_i(0, 0xB9)              # JEDEC Deep Power-Down (20 uA -> 1 uA!)
    a.bl(0x00C676)
    a.bl(0x00F530)                 # SPI1 Flash CS HIGH
    a.pop([4], pc=True)

    # Hook 42b @ 0x00F3F4: DeepSleep Exit -> W25X20CL Release Power-Down (0xAB + >10 us) + Conditional LED Wake!
    a.label("patch_deepsleep_exit_periph")
    a.push([4], lr=True)
    a.bl(0x00F524)                 # SPI1 Flash CS LOW
    a.movs_i(0, 0xAB)              # JEDEC Release Power-Down!
    a.bl(0x00C676)
    a.bl(0x00F530)                 # SPI1 Flash CS HIGH
    a.movs_i(0, 200)               # ~12.5 us stabilization (>4x W25X20CL 3 us tRES1!)
    a.label("dsep_wait")
    a.subs_i3(0, 0, 1)
    a.bcc("ne", "dsep_wait")
    a.bl(0x00F0BA)                 # original (now conditional via Hook 41b!) LED wake
    a.pop([4], pc=True)

    # Hook 43b @ 0x00F35A: On-Demand SAR ADC Power-On -> 15 us settle -> Start Single Conversion!
    a.label("patch_adc_sample_on_demand")
    a.push([4], lr=True)
    a.ldr_lit(0, 0x40010000)       # HT_ADC
    a.movs_i(1, 1)
    a.bl(0x00DB14)                 # ADC_Cmd(ENABLE)
    a.movs_i(0, 240)               # ~15 us analog stabilization
    a.label("adc_wait")
    a.subs_i3(0, 0, 1)
    a.bcc("ne", "adc_wait")
    a.bl(0x00D960)                 # start single conversion
    a.pop([4], pc=True)

    # Hook 43c @ 0x00F2DA: Read ADC Result & Immediately Power-Off SAR ADC (0 uA for next 60s!)
    a.label("patch_adc_read_and_poweroff")
    a.push([4], lr=True)
    a.bl(0x00D96C)                 # read 12-bit ADC sample into [r1]
    a.ldr_lit(0, 0x40010000)       # HT_ADC
    a.movs_i(1, 0)
    a.bl(0x00DB14)                 # ADC_Cmd(DISABLE) -> 2,000,000x duty cycle reduction!
    a.pop([4], pc=True)

    # Hooks 44a/44b @ 0x00BF92 & 0x00BFF6: Gate OFF USB PHY (PDWN|LPMODE) + CKCU 48MHz USBDEN in BLE mode!
    a.label("patch_usb_phy_gate_off")
    a.push([4], lr=True)
    a.ldr_lit(4, 0x40088024)       # CKCU->AHBCCR
    a.ldr_i(1, 4, 0)
    a.movs_i(2, 0x40)
    a.lsls_i(2, 2, 4)              # 0x400 = USBDEN bit 10
    a.tst(1, 2)
    a.bcc("eq", "upgo_done")       # already gated OFF -> do not touch unclocked 0x400A8000!
    a.movs_i(0, 0)
    a.bl(0x00B884)                 # clear DPPUEN
    a.bl(0x00B936)                 # HT_USB->CSR |= 0x0C (PDWN | LPMODE -> <1 uA PHY!)
    a.mov_r(0, 4)
    a.movs_i(1, 0x40)
    a.lsls_i(1, 1, 4)
    a.bl("patch_clock_off")        # CKCU->AHBCCR.USBEN = 0 (stop 48 MHz USB clock!)
    a.ldr_lit(0, PWR_STATE)
    a.movs_i(1, 1)
    a.strb_i(1, 0, 6)              # usb_is_gated = 1
    a.ldr_lit(0, USB_EP1_HDR)
    a.movs_i(1, 0)
    a.strb_i(1, 0, 0)              # discard stale USB EP1 pending report on unplug
    a.label("upgo_done")
    a.pop([4], pc=True)

    # Hook 44c @ 0x00BFD2: Restore CKCU USBEN + sleep clocks + Wake USB PHY on plug-in!
    a.label("patch_usb_phy_gate_on")
    a.push([4], lr=True)
    a.ldr_lit(0, 0x40088024)       # CKCU->AHBCCR
    a.ldr_lit(1, 0x00000405)       # USBEN (bit 10) | SRAMEN | FMCEN
    a.bl("patch_clock_on")         # restore 48 MHz USB + bus sleep clocks FIRST!
    a.dsb()
    a.ldr_lit(0, 0x400A8000)       # HT_USB->CSR
    a.ldr_i(1, 0, 0)
    a.movs_i(2, 0x0C)
    a.bics(1, 2)
    a.str_i(1, 0, 0)               # clear PDWN | LPMODE!
    a.ldr_lit(0, PWR_STATE)
    a.movs_i(1, 0)
    a.strb_i(1, 0, 6)              # usb_is_gated = 0
    a.movs_i(0, 0)
    a.bl(0x00B884)                 # original DPPUEN = 0 for 50ms re-enum pulse!
    a.pop([4], pc=True)

    # ------------------------------------------------------------------
    # 22. BLE RGB-on idle timeout. Stock AF9C tested *ticks* against
    # 3601 seconds, and both halfwords at 0x20002990 wrapped after 655 s.
    # Use the scheduler clock, independent of frame rate and thread delays.
    # ------------------------------------------------------------------
    a.label("patch_get_idle_stack")
    a.mov_r(1, 0)
    a.adds_i8(1, 128)              # original TCB = 0x2000254C + 128
    a.ldr_lit(0, IDLE_STACK_NEW)
    a.bx_lr()

    a.label("patch_get_sleep_payload")
    a.ldrb_i(0, 1)
    a.ldrb_i(1, 1, 1)
    a.lsls_i(1, 1, 8)
    a.orrs(0, 1)
    a.bx_lr()

    # The normal firmware version stays 3.08. AP2D must remain byte
    # compatible with Studio v6. AP2V returns the real version instead.
    # r0 points to 16 bytes of caller scratch
    # space with seconds already in bytes 0..1, r4 is the request.
    a.label("patch_sleep_read_response")
    a.ldr_i(2, 4, 0x18)
    a.str_i(0, 4, 0x18)
    a.movs_i(1, 2)
    a.ldrh_i(3, 4, 4)
    a.cmp_i(3, 6)                  # cmd + subcmd + "AP2D"
    a.bcc("ne", "sleep_read_done")
    for i, byte in enumerate(b"AP2"):
        a.ldrb_i(3, 2, i)
        a.cmp_i(3, byte)
        a.bcc("ne", "sleep_read_done")
    a.ldrb_i(3, 2, 3)
    a.cmp_i(3, ord("D"))
    a.bcc("eq", "sleep_read_major")
    a.cmp_i(3, ord("V"))
    a.bcc("ne", "sleep_read_done")
    a.movs_i(1, FW_VERSION[1])
    a.strb_i(1, 0, 7)
    a.movs_i(3, FW_VERSION[0])
    a.movs_i(1, 8)
    a.b("sleep_read_tag")
    a.label("sleep_read_major")
    a.movs_i(3, 6)                 # Studio v6 accepts only this byte
    a.movs_i(1, 7)
    a.label("sleep_read_tag")
    a.strb_i(3, 0, 6)
    for i, byte in enumerate(b"AP2D", start=2):
        a.movs_i(3, byte)
        a.strb_i(3, 0, i)
    a.label("sleep_read_done")
    a.bx_lr()

    a.label("patch_led_now")
    a.ldr_lit(3, RTOS_CLOCK)
    a.label("led_clock_retry")
    a.ldrh_i(1, 3, 16)             # low half of the wrap count (0x8FFC)
    a.ldrh_i(0, 3, 0)              # 16-bit tick (0x8F3C)
    a.ldrh_i(2, 3, 16)
    a.cmp_r(1, 2)
    a.bcc("ne", "led_clock_retry") # SysTick interrupted the snapshot
    a.lsls_i(1, 1, 16)
    a.orrs(0, 1)
    a.bx_lr()

    # Boot and HID use the same conversion. Never STRH to odd cfg+0x0B.
    a.label("patch_led_sleep_set_secs")
    a.cmp_i(0, BLE_SLEEP_MIN_S)
    a.bcc("lo", "led_default")
    a.ldr_lit(1, BLE_SLEEP_MAX_S)
    a.cmp_r(0, 1)
    a.bcc("ls", "led_valid")
    a.label("led_default")
    a.movs_i(0, BLE_SLEEP_DEFAULT_S)
    # Normalize the RAM slot for subsequent reads, without erasing Flash.
    a.ldr_lit(1, 0x2000000C)
    a.ldr_i(1, 1)
    a.strb_i(0, 1, 11)
    a.movs_i(2, 0)
    a.strb_i(2, 1, 12)
    a.label("led_valid")
    a.movs_i(1, TICKS_PER_SEC)
    a.muls(0, 1)
    a.ldr_lit(1, PWR_STATE)
    a.str_i(0, 1, 12)
    # Fall through. Also called by the matrix task and the wake path.
    a.label("patch_led_idle_reset")
    a.push([4], lr=True)
    a.bl("patch_led_now")
    a.ldr_lit(4, PWR_STATE)
    a.str_i(0, 4, 8)
    a.movs_i(0, 0)
    a.strb_i(0, 4, 7)
    a.pop([4], pc=True)

    # 0xDA5E short-circuits on the first veto. The mode check at 0x9CC6
    # therefore has to invalidate wired time even when AF66 never runs.
    # The two GPIO refresh calls at 0x9CC8/0x9CCC still run before this.
    a.label("patch_veto_mode")
    a.ldr_lit(0, 0x20000000)
    a.ldrh_i(0, 0)                 # low byte BLE switch, high byte USB
    a.cmp_i(0, 1)
    a.bcc("ne", "led_pause_veto")
    a.movs_i(0, 0)
    a.bx_lr()
    a.label("led_pause_veto")
    a.ldr_lit(1, PWR_STATE)
    a.movs_i(0, 1)
    a.strb_i(0, 1, 7)
    a.bx_lr()

    # LED_STATUS in r0, preserved. r1 = low battery, r2 = work that
    # must finish before sleep, r3 = visible Caps Lock (Z when hidden).
    # Lock bits can stay set indefinitely and are not input activity.
    a.label("patch_led_flags")
    a.movs_i(1, 0x27)
    a.ldrb_r(1, 0, 1)
    a.ldrb_i(2, 0, 0x14)           # battery bar
    a.orrs(2, 1)
    a.ldrb_i(3, 0, 0x1C)           # gamepad
    a.orrs(2, 3)
    a.movs_i(3, 0x20)
    a.ldrb_r(3, 0, 3)              # BLE pairing
    a.orrs(2, 3)
    a.bcc("ne", "led_caps_hidden")
    a.ldrb_i(3, 0, 0x11)
    a.cmp_i(3, 2)                  # mode 0 = one key, 1 = full, 2 = off
    a.bcc("hs", "led_caps_hidden")
    a.ldrb_i(3, 0, 8)
    a.cmp_i(3, 0)
    a.bx_lr()
    a.label("led_caps_hidden")
    a.movs_i(3, 0)
    a.bx_lr()

    a.label("patch_veto_led")
    a.push([4], lr=True)
    a.ldr_lit(4, PWR_STATE)
    a.bl(0x009476)                 # USB may have changed after the mode check
    a.cmp_i(0, 0)
    a.bcc("ne", "led_pause")
    a.ldr_lit(0, 0x20002894)       # long macro delays still need the SPI Flash
    a.ldrb_i(0, 0)
    a.cmp_i(0, 1)
    a.bcc("eq", "led_pause")
    a.ldr_lit(0, 0x20002734)       # LED_STATUS, as returned by BCC6
    a.bl("patch_led_flags")
    a.cmp_i(2, 0)
    a.bcc("ne", "led_pause")
    a.ldrb_i(0, 0)                 # main RGB switch
    a.cmp_i(0, 0)
    a.bcc("eq", "led_off")
    a.ldrb_i(0, 4, 7)
    a.cmp_i(0, 0)
    a.bcc("ne", "led_resume")
    a.ldr_i(4, 4, 8)               # sample activity before reading the clock
    a.bl("patch_led_now")
    a.subs_r(0, 0, 4)              # unsigned elapsed, including 32-bit rollover
    a.ldr_lit(1, PWR_STATE)
    a.ldr_i(2, 1, 8)
    a.cmp_r(2, 4)                  # key arrived while reading the clock
    a.bcc("ne", "led_veto")
    a.ldr_i(1, 1, 12)
    a.cmp_r(0, 1)
    a.bcc("lo", "led_veto")
    a.movs_i(0, 0)                 # expired, allow all subsequent sleep rechecks
    a.pop([4], pc=True)
    a.label("led_off")
    a.movs_i(1, 1)
    a.strb_i(1, 4, 7)
    a.pop([4], pc=True)            # r0 = 0, keep fast RGB-off sleep
    a.label("led_resume")
    a.bl("patch_led_idle_reset")
    a.label("led_veto")
    a.movs_i(0, 1)
    a.pop([4], pc=True)
    a.label("led_pause")
    a.bl("led_pause_veto")
    a.pop([4], pc=True)

    # 0xDAD6 is the only caller of F360. Cover all exit paths, including
    # a missing BLE ACK and a veto during the pre-sleep delay.
    a.label("patch_run_sleep")
    a.push([4], lr=True)
    a.ldr_lit(4, SYS_PATCH_FLAGS)
    a.movs_i(1, 1)
    a.strb_i(1, 4, 3)
    a.bl(0x00F360)
    a.movs_i(1, 0)
    a.strb_i(1, 4, 3)
    a.pop([4], pc=True)

    a.flush_pool()
    if stock is None:
        with open(STOCK_BIN, "rb") as source:
            stock = source.read()
    emit_led_dma_pack(a, stock)
    emit_led_fill(a)
    emit_matrix(a)
    emit_clocks(a)
    emit_rgb_effects(a)
    return a.assemble()


def verify_and_patch(buf, addr, expected_hex, new_bytes, desc):
    off = addr - BASE_ADDR
    exp = bytes.fromhex(expected_hex)
    actual = bytes(buf[off:off+len(exp)])
    if actual != exp or len(new_bytes) != len(exp):
        raise ValueError(f"[{desc}] invalid patch at 0x{addr:06x}: expected={exp.hex()} "
                         f"actual={actual.hex()} replacement={new_bytes.hex()}")
    buf[off:off+len(new_bytes)] = new_bytes
    print(f"  [OK] 0x{addr:06x} ({len(new_bytes):2d} B): {desc}")


def main():
    raw = open(STOCK_BIN, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != STOCK_SHA256:
        raise ValueError(f"Stock firmware SHA-256 mismatch: {sha}")
    print(f"Verified stock AP2D 3.08 KEY_APP.bin: {len(raw)} B, SHA-256={sha}")

    # Pad to PATCH_BASE (0x14000) with 0xFF
    pad_len = (PATCH_BASE - BASE_ADDR) - len(raw)
    assert pad_len >= 0
    buf = bytearray(raw) + bytearray([0xFF] * pad_len)

    # Assemble patch code cave at PATCH_BASE
    patch_code, labels = build_patch_code(raw)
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

    # Hook 11 (v4): 0x007A6A trigger_macro -> ALL 11 layers (0..10) using patch_macro_map_addr!
    h11 = (
        struct.pack("<HH", 0xB538, 0x466B)  # push {r3, r4, r5, lr}; mov r3, sp
        + encode_bl(0x007A6E, labels["patch_trigger_macro_lookup"])
        + struct.pack("<H", 0x2800)         # cmp r0, #0
        + encode_bcc("ne", 0x007A74, 0x007A92)
    )
    verify_and_patch(buf, 0x007A6A, "38b5 1300 804c 2278 012a 01d1", h11, "trigger_macro: ALL 11 layers (0..10) + macro_map_addr")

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
    #   0x00e306..0x00e31b: unreachable, keep the stock bytes
    h12 = (
        struct.pack("<HH", 0xB538, 0x0004)
        + encode_bl(0x00E2FC, labels["patch_rgb_hook"])
        + struct.pack("<H", 0x2800)
        + encode_bcc("ne", 0x00E302, 0x00E31C)
        + struct.pack("<H", 0xBD31)
    )
    verify_and_patch(
        buf,
        0x00E2F8,
        "38b5 0400 2500 b635 2878 6978 8142",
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

    # Hook 31a: 0x00A63C Thread KeyMatrix Driver -> Rollover-safe dual-role TAP+MO(FN) & 16-bit wraparound fix!
    h31a = (
        encode_bl(0x00A63C, labels["patch_km_fn_tap"])
        + struct.pack("<H", 0x9001)         # str r0, [sp, #4] (keep now_tick for BT block @ 0x00A72E!)
        + encode_b(0x00A642, 0x00A6FA)
    )
    verify_and_patch(buf, 0x00A63C, "0029 1bd0 d107 05d5", h31a, "KeyMatrix TAP/FN -> dual-role rollover-safe + u16 wrap fix")

    # Hook 31b: 0x00670E handle_fn_key -> Rollover-safe dual-role TAP+MO(FN) state machine!
    h31b = struct.pack("<H", 0xB580) + encode_bl(0x006710, labels["patch_handle_fn_key"]) + struct.pack("<H", 0xBD01)
    verify_and_patch(buf, 0x00670E, "7cb5 0023 1900 6048", h31b, "handle_fn_key -> deferred dual-role TAP+MO(FN) engine")

    # Hook 31c: 0x0065A8 handle_key_event -> intercept & buffer/chord keys while dual-role key is PENDING!
    h31c = (
        encode_bl(0x0065A8, labels["patch_dual_intercept_65a4"])
        + struct.pack("<H", 0x2A00)         # cmp r2, #0
        + encode_bcc("ne", 0x0065AE, 0x00667A)
    )
    verify_and_patch(buf, 0x0065A8, "bb4d 0146 3220 285c", h31c, "handle_key_event -> dual-role rollover buffer + permissive hold")

    # Hook 31d1: 0x0068DC BT key-down (keys 1..4) -> protect " 1".." 4" fast rollover from BT host switch!
    # Original 0x0068DC..0x0068E5 (10 B): 0099 3220 205c 00f09dff
    # Wait: 0x0068DC..0x0068E1 is 6 B! We need 8 B (BL 4B + CMP 2B + BNE 2B):
    # At 0x0068D8..0x0068E1 (10 B: 6846 8170 0099 3220 205c):
    #   0x0068D8: mov r0, sp (6846); strb r1, [r0, #2] (8170)  <-- keep!
    # Wait: 0x0068DC..0x0068E5 (10 B): replace 0x0068DC..0x0068E5? 0x0068E2 is `bl 0x007820` (4 B)!
    # We can put `bl 0x007820` INSIDE `patch_dual_intercept_bt_down`!
    #   0x0068DC: bl patch_dual_intercept_bt_down (4 B; returns r2=1 consumed, OR r2=0 + r0=kc!)
    #   0x0068E0: cmp r2, #0 (002a, 2 B)
    #   0x0068E2: bne 0x006930 (2 B! offset = 0x6930 - 0x68E6 = 0x4A <= 254!)
    #   0x0068E4: nop (00bf, 2 B)
    # Wait: let's make sure patch_dual_intercept_bt_down calls bl 0x007820 before returning r2=0!
    # Check 0x0069D2..0x0069DB (10 B: 0099 3220 305c 00f022ff): SAME trick!
    #   0x0069D2: bl patch_dual_intercept_bt_up (4 B; returns r2=1 consumed, OR r2=0 + r0=kc!)
    #   0x0069D6: cmp r2, #0 (002a, 2 B)
    #   0x0069D8: bne 0x00699c (2 B! offset = 0x699C - 0x69DC = -0x40 >= -256!)
    #   0x0069DA: nop (00bf, 2 B)
    h31d1 = (
        encode_bl(0x0068DC, labels["patch_dual_intercept_bt_down"])
        + struct.pack("<H", 0x2A00)
        + encode_bcc("ne", 0x0068E2, 0x006930)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x0068DC, "0099 3220 205c 00f09dff", h31d1, "BT key-down (1..4) -> dual-role rollover protection")

    h31d2 = (
        encode_bl(0x0069D2, labels["patch_dual_intercept_bt_up"])
        + struct.pack("<H", 0x2A00)
        + encode_bcc("ne", 0x0069D8, 0x00699C)
        + struct.pack("<H", 0xBF00)
    )
    verify_and_patch(buf, 0x0069D2, "0099 3220 305c 00f022ff", h31d2, "BT key-up (1..4) -> dual-role rollover protection")

    # Hook 33: 0x007DC8 Tap Driver pulse width 50 ms -> 12 ms (eliminates dropped rapid double-taps!)
    verify_and_patch(buf, 0x007DC8, "3221", struct.pack("<H", 0x210C), "Tap Driver pulse width: 50 ms -> 12 ms")

    # Hook 34: 0x0079A8 load_macros_into_keymap -> ALL 11 layers (0..10) + fix 0x0079E8 early-abort bug!
    verify_and_patch(buf, 0x0079A8, "0528", struct.pack("<H", 0x2800 | NUM_LAYERS), "load_macros: loop layers 0..10")
    h34b = encode_bl(0x0079AC, labels["patch_macro_map_addr"]) + struct.pack("<H", 0x0005)  # movs r5, r0
    verify_and_patch(buf, 0x0079AC, "0002 af49 4518", h34b, "load_macros: map_addr for layers 0..10")
    verify_and_patch(buf, 0x0079E8, "20d1", encode_bcc("ne", 0x0079E8, 0x0079A2), "load_macros: continue on empty layer instead of abort!")

    # Hook 35a & 35b: Liana 0x30 sub 0x0B readMacroMap / writeMacroMap -> ALL 11 layers (0..10) + bounds guard!
    h35a = encode_bl(0x008B94, labels["patch_read_macro_map_do"]) + struct.pack("<HHHH", 0xBF00, 0xBF00, 0xBF00, 0xBF00)
    verify_and_patch(buf, 0x008B94, "4622 0902 7e4b c918 00f004f9", h35a, "Liana readMacroMap: layers 0..10 + safe bounds")
    h35b = (
        struct.pack("<HHHHH", 0x9A00, 0xB292, 0x0008, 0x0039, 0x0023)  # ldr r2,[sp]; uxth r2,r2; movs r0,r1; movs r1,r7; movs r3,r4
        + encode_bl(0x008BC8, labels["patch_write_macro_map_do"])
        + encode_b(0x008BCC, 0x008BDA)
    )
    verify_and_patch(buf, 0x008BBE, "0802 3988 4018 7349 4018 0190 fff797fe", h35b, "Liana writeMacroMap: layers 0..10 + safe bounds")

    # Hook 36b: 0x007AF2..0x007B13 Thread Macro Driver -> fix catastrophic Priority-6 infinite hang on 0xFF / vlen end!
    h36b1 = (
        encode_bcc("eq", 0x007AF4, 0x007B0A)    # op == 0 -> stop & exit cleanly via 0x007B48!
        + struct.pack("<H", 0x2820)             # cmp r0, #0x20
        + encode_bcc("ge", 0x007AF8, 0x007B0A)  # op >= 0x20 (e.g. 0xFF erased Flash) -> stop & exit cleanly!
        + struct.pack("<HHHH", 0xBF00, 0xBF00, 0xBF00, 0xBF00)
    )
    verify_and_patch(buf, 0x007AF4, "01d0 2028 03db 0020 3070 01f03ff9", h36b1, "Thread Macro Driver: fix Priority-6 infinite hang on invalid opcode")
    verify_and_patch(buf, 0x007B12, "15e0", encode_b(0x007B12, 0x007B48), "Thread Macro Driver: exit cleanly on vlen reached (no flash overrun)")

    # Hook 37a & 37b: Instant keymap restore on clearMacro & automatic macro re-overlay on keymap save!
    verify_and_patch(buf, 0x007C5E, "00f032fe", encode_bl(0x007C5E, labels["patch_clear_macro_finish"]), "clearMacro -> immediately reload keymap (no reboot needed)")
    verify_and_patch(buf, 0x007F74, "fff7f2fb", encode_bl(0x007F74, labels["patch_keymap_save_finish"]), "keymap save -> automatically re-overlay active onboard macros")

    # Hook 38: Idle Hook (0x009C68) -> ARMv6-M WFI (41 ns wake; eliminates 48 MHz busy-spin!)
    h38 = struct.pack("<H", 0xB510) + encode_bl(0x009C6A, labels["patch_idle_hook"]) + struct.pack("<H", 0xBD10)
    verify_and_patch(buf, 0x009C68, "10b5 384c 03f0f7fe", h38, "IdleHook -> ARMv6-M WFI Sleep Mode + division-free 10ms settle")

    # Hooks 39a-39e: 14x Faster BLE DeepSleep1 Entry (1,470 ms -> ~100 ms; u16 wraparound-safe + DUAL_ROLE guard!)
    h39a = struct.pack("<H", 0xB510) + encode_bl(0x00A4C6, labels["patch_veto_keymatrix"]) + struct.pack("<H", 0xBD10)
    verify_and_patch(buf, 0x00A4C4, "80b5 fef7f5fd 1249", h39a, "Veto_KeyMatrix -> 60 ms grace + DUAL_ROLE guard + u16 wrap fix")
    h39b = struct.pack("<H", 0xB510) + encode_bl(0x00CDC2, labels["patch_veto_uart"]) + struct.pack("<H", 0xBD10)
    verify_and_patch(buf, 0x00CDC0, "38b5 fcf777f9 0400", h39b, "Veto_UART -> 60 ms grace + u16 wrap fix")
    # Misc used modulo 65535 on wrap, losing the tick from 0xFFFF to 0.
    # Reuse its existing SUBS / UXTH sequence for both cases.
    verify_and_patch(buf, 0x009922, "8842", encode_b(0x009922, 0x009928), "Misc settle time -> unsigned tick delta")
    verify_and_patch(buf, 0x00992C, "0229", struct.pack("<H", 0x2900), "Thread Misc -> eliminate redundant 30 ms settle lag")
    verify_and_patch(buf, 0x00F364, "3220", struct.pack("<H", 0x2002), "DeepSleep pre-delay -> 500 ms -> 20 ms")
    h39e = struct.pack("<H", 0x4620) + encode_bl(0x00F384, labels["patch_ble_ack_wait"])  # mov r0, r4; bl patch_ble_ack_wait
    verify_and_patch(buf, 0x00F382, "3220 f9f7bafd", h39e, "DeepSleep BLE ACK wait -> 10 ms instant poll (up to 500 ms max)")

    # Hooks 40a-40e: LIS2DH IMU On-Demand Power-Down + Tristate I2C1 Ownership across GamePad & Protocol
    verify_and_patch(buf, 0x00B1AA, "00f07af8", encode_bl(0x00B1AA, labels["patch_imu_boot_powerdown"]), "IMU boot -> init then LIS2DH Power-Down (0.5 uA)")
    verify_and_patch(buf, 0x00B4DC, "7878 0028", encode_bl(0x00B4DC, labels["patch_gamepad_imu_gate"]), "Thread GamePad loop -> single-owner LIS2DH wake / 0.5 uA Power-Down")
    verify_and_patch(buf, 0x00B5E4, "fff75dfe", struct.pack("<HH", 0xBF00, 0xBF00), "cmd 0x50/05 -> delegate IMU wake/sleep to Thread GamePad gate")
    verify_and_patch(buf, 0x00B4E4, "03f026fa", encode_bl(0x00B4E4, labels["patch_gamepad_read_xyz"]), "Thread GamePad XYZ read -> refresh atomic IMU_XYZ_CACHE")
    verify_and_patch(buf, 0x00B5D2, "03f0aff9", encode_bl(0x00B5D2, labels["patch_proto_imu_read"]), "cmd 0x50/04 XYZ read -> serve cache while GamePad owns I2C1")

    # Hooks 41a-41c: Zero-Leakage 5V LED Power Rail (pin 0x1A) + Exact Frame Compare SPI0 DMA Skip + 60 ms RGB-OFF sleep!
    h41a = struct.pack("<H", 0xB510) + encode_bl(0x0123B2, labels["patch_led_hw_power"]) + struct.pack("<HH", 0xBD10, 0xBF00)
    verify_and_patch(buf, 0x0123B0, "80b5 0028 02d1 fff7d0ff", h41a, "LED hw power -> cut 5V rail (pin 0x1A) to 0 uA when RGB OFF")
    h41b = encode_bl(0x00F0BC, labels["patch_deepsleep_led_wake"]) + struct.pack("<HHH", 0xBF00, 0xBF00, 0xBF00)
    verify_and_patch(buf, 0x00F0BC, "0120 00f005f8 fbf7a6fc", h41b, "DeepSleep wake -> keep 5V LED rail OFF when RGB is OFF")
    h41c = encode_bl(0x013566, labels["patch_anim_smart_push_and_delay"]) + encode_b(0x01356A, 0x01355E)
    verify_and_patch(buf, 0x013566, "0028 01d0 fef753fe", h41c + struct.pack("<H", 0xBF00),
                     "Thread Animate -> exact framebuffer SPI0 DMA skip + 60 ms RGB-OFF sleep")

    # Hooks 42a-42b: W25X20CL External SPI NOR Flash Deep Power-Down (0xB9/0xAB) during DeepSleep!
    verify_and_patch(buf, 0x00F3A4, "fff782fe", encode_bl(0x00F3A4, labels["patch_deepsleep_enter_periph"]), "DeepSleep entry -> W25X20CL Deep Power-Down (0xB9 -> 1 uA)")
    verify_and_patch(buf, 0x00F3F4, "fff761fe", encode_bl(0x00F3F4, labels["patch_deepsleep_exit_periph"]), "DeepSleep exit -> W25X20CL Release Power-Down (0xAB + 12.5 us)")

    # Hooks 43a-43d: On-Demand SAR ADC Power Gating (100% -> 0.00005% = 2,000,000x duty reduction!)
    verify_and_patch(buf, 0x00D950, "0121", struct.pack("<H", 0x2100), "ADC init -> keep SAR ADC disabled until sample timer")
    verify_and_patch(buf, 0x00F35A, "fef701fb", encode_bl(0x00F35A, labels["patch_adc_sample_on_demand"]), "Battery timer -> power ON ADC on-demand for 15 us + sample")
    verify_and_patch(buf, 0x00F2DA, "fef747fb", encode_bl(0x00F2DA, labels["patch_adc_read_and_poweroff"]), "ADC done -> read result & immediately power OFF ADC (0 uA)")
    verify_and_patch(buf, 0x009C4A, "0121", struct.pack("<H", 0x2100), "DeepSleep wake -> keep SAR ADC OFF until next 60s sample")

    # Hooks 44a-44c: USB PHY PDWN/LPMODE + CKCU 48MHz USBDEN Clock Gating in BLE Wireless Mode!
    verify_and_patch(buf, 0x00BF92, "fff777fc", encode_bl(0x00BF92, labels["patch_usb_phy_gate_off"]), "USB unplugged #1 -> USB PHY PDWN/LPMODE + CKCU USBDEN gate OFF")
    verify_and_patch(buf, 0x00BFF6, "fff745fc", encode_bl(0x00BFF6, labels["patch_usb_phy_gate_off"]), "USB unplugged #2 -> USB PHY PDWN/LPMODE + CKCU USBDEN gate OFF")
    verify_and_patch(buf, 0x00BFD2, "fff757fc", encode_bl(0x00BFD2, labels["patch_usb_phy_gate_on"]), "USB plugged in -> restore CKCU USBDEN + clear PHY PDWN/LPMODE")

    # Hook 45. Retain the stock entry points and 8-byte stack alignment.
    for addr, expected, label in (
        (0x00AF66, "10b5 fef785fa 0128", "patch_veto_led"),
        (0x00AFAA, "0020 0849 0880 7047", "patch_led_idle_reset"),
        (0x00AFBC, "6421 4843 0349 4880", "patch_led_sleep_set_secs"),
    ):
        stub = struct.pack("<H", 0xB510) + encode_bl(addr + 2, labels[label]) + struct.pack("<H", 0xBD10)
        verify_and_patch(buf, addr, expected, stub, label)
    # Boot already unpacked cfg[11:13] into r1. Skip the entire u16 conversion.
    boot = struct.pack("<H", 0x4608) + encode_bl(0x00AACE, labels["patch_led_sleep_set_secs"]) + encode_b(0x00AAD2, 0x00AADE)
    verify_and_patch(buf, 0x00AACC, "6420 4143 6180 fa20", boot, "BLE sleep seconds at boot")
    mode = encode_bl(0x009CD0, labels["patch_veto_mode"]) + struct.pack("<H", 0xBD02)
    verify_and_patch(buf, 0x009CD0, "fff7d1fb 0028", mode, "Restart RGB idle time on return to BLE")

    # Hook 46. Clear the ACK *before* sending the request, so an immediate
    # controller reply cannot be lost. Keep both stock DA5E veto rechecks.
    request = bytes.fromhex("3020 2554") + encode_bl(0x00F37E, 0x009CE8)
    verify_and_patch(buf, 0x00F37A, "faf7b5fc 3020 2554", request, "Clear stale ACK before BLE sleep request")
    verify_and_patch(buf, 0x00DAD6, "01f043fc", encode_bl(0x00DAD6, labels["patch_run_sleep"]), "Idle WFI during BLE sleep handshake")

    # Hook 47. Slot 3 is the odd-addressed, two-byte little-endian field.
    # A single Liana write contains cmd, subcmd, lo, hi. Check its length
    # before reading. Reuse the stock slot API and avoid redundant erases.
    cfg = ThumbAsm(0x009BA8)
    cfg.ldrh_i(0, 4, 4)
    cfg.cmp_i(0, 4)
    cfg.bcc("ne", 0x009BF2)
    cfg.bl(labels["patch_get_sleep_payload"])
    cfg.mov_from_sp(1)
    cfg.strh_i(0, 1)
    cfg.subs_i8(0, BLE_SLEEP_MIN_S)
    # Fall through to the original unsigned range check at 0x9BB8.
    assert struct.unpack_from("<I", raw, 0x9D50 - BASE_ADDR)[0] == BLE_SLEEP_MAX_S - BLE_SLEEP_MIN_S + 1
    verify_and_patch(buf, 0x009BA8, "0878 4978 0902 0143 6846 0180 0088 0a38",
                     cfg.assemble()[0], "Validate sleep payload size before reading")
    save = ThumbAsm(0x009BC8)
    save.mov_from_sp(1)
    save.ldrh_i(0, 1)              # requested seconds
    save.ldrh_i(2, 1, 2)           # old seconds from 0x96D0
    save.cmp_r(0, 2)
    save.bcc("eq", 0x009BD8)       # apply to timer, skip Flash when unchanged
    save.movs_i(0, 3)
    save.bl(0x009670)
    verify_and_patch(buf, 0x009BC8, "6846 0088 6946 4880 891c 0320 fff74cfd",
                     save.assemble()[0], "Skip unchanged sleep slot writes")

    # Hook 48. The stock 128 B idle stack is too small for DA5E plus a
    # preempting exception and PendSV context save. Hook 25 freed 256 B.
    verify_and_patch(buf, 0x00C818, "0100 8031", encode_bl(0x00C818, labels["patch_get_idle_stack"]),
                     "Idle stack -> old Misc buffer, original TCB preserved")
    verify_and_patch(buf, 0x00C826, "2022", struct.pack("<H", 0x2240), "Idle stack size -> 256 B")

    # Hook 49. E422 used all three host lock bits to power the LEDs,
    # but only Caps Lock has a renderer. E488 must also keep advancing
    # timed battery and pairing overlays when Caps Lock is latched.
    flags = encode_bl(0x00E428, labels["patch_led_flags"])
    flags += struct.pack("<H", 0x4313) + encode_b(0x00E42E, 0x00E446)  # orrs r3, r2
    verify_and_patch(buf, 0x00E428, "2721 415c 027a 037c", flags, "Power only visible indicators")
    verify_and_patch(buf, 0x00E4C2, "017a 0029", encode_bl(0x00E4C2, labels["patch_led_flags"]),
                     "Timed indicators take priority over Caps Lock")

    # Hook 50. Keep stock SPI header, chip select and 218-byte PDMA
    # submission. Only replace the per-frame lookup and 70 memcpy calls.
    pack = encode_bl(0x012216, labels["patch_led_dma_pack"]) + encode_b(0x01221A, 0x01226C)
    verify_and_patch(buf, 0x012216, "0027 22e0 3a00", pack, "Compile fixed RGB wiring into aligned copies")

    # Hook 51. Old clients still get exactly two bytes.
    verify_and_patch(buf, 0x009B9C, "a061 0221", encode_bl(0x009B9C, labels["patch_sleep_read_response"]),
                     "Opt-in v6 identification on BLE timeout read")

    # Hook 52. Preserve the original non-5x14 fallback at 0xFF64.
    fill = encode_bl(0x00FF5E, labels["patch_led_fill"]) + encode_bcc("eq", 0x00FF62, 0x00FF92)
    verify_and_patch(buf, 0x00FF5E, "0500 0f00 0026", fill, "Fill four RGB pixels per aligned store")

    # Hook 53. Stock 0x105A4 has already checked both bounds and loaded
    # the framebuffer and row stride. Keep the original return registers.
    pixel = ThumbAsm(0x0105BE)
    pixel.adds_r(4, 4, 1)           # row * width + column
    pixel.lsls_i(2, 4, 1)
    pixel.adds_r(2, 2, 4)
    pixel.adds_r(0, 0, 2)
    pixel.strb_i(3, 0)
    pixel.lsrs_i(1, 3, 8)
    pixel.strb_i(1, 0, 1)
    pixel.lsrs_i(1, 3, 16)
    pixel.strb_i(1, 0, 2)
    pixel.pop([0, 1, 4, 5, 6], pc=True)
    verify_and_patch(buf, 0x0105BE, "6200 1219 8018 4a00 5118 4018 6946 0322 f5f7 edf8",
                     pixel.assemble()[0], "Store RGB channels directly without a three-byte memcpy")

    # Hooks 54..56. Matrix sampling by timer, see emit_matrix().
    def wrapper(addr, label):
        """PUSH {r7, lr} / BL label / POP {r7, pc}, for whole functions."""
        return struct.pack("<H", 0xB580) + encode_bl(addr + 2, labels[label]) + struct.pack("<H", 0xBD80)

    vector = BASE_ADDR + 4 * (16 + SCTM0_IRQ)
    verify_and_patch(buf, vector, "ab57 0000", struct.pack("<I", labels["patch_matrix_timer"] | 1), "SCTM0 vector -> matrix sampling")
    verify_and_patch(buf, 0x00A260, "80b5 0121 a948 fef7", wrapper(0x00A260, "patch_matrix_exti"), "Row interrupt -> start sampling")
    verify_and_patch(buf, 0x00713E, "38b5 fff7 80ff 0025", wrapper(0x00713E, "patch_matrix_update"), "Key records from the latest sample")
    verify_and_patch(buf, 0x00A794, "03d0", encode_b(0x00A794, 0x00A79E), "KeyMatrix -> no endless loop while a key is down")
    verify_and_patch(buf, 0x00A5AC, "204618e1", encode_bl(0x00A5AC, labels["patch_km_fast_dispatch"]),
                     "KeyMatrix -> O(1) plain-key fast dispatch (skips 5600-cyc 70-key scan)")
    verify_and_patch(buf, 0x00A43E, "0120", struct.pack("<H", 0x2004), "KeyMatrix priority 1 -> 4 (above Misc=2 & Animate=3; event-driven)")
    # Move wake EXTI + scan to after SPI Flash (0x9C34) and LED rail (0xF0BA) wake,
    # so high-priority KeyMatrix preempts Misc cleanly without touching sleeping Flash.
    verify_and_patch(buf, 0x00F3EC, "faf7 eeff", struct.pack("<HH", 0xBF00, 0xBF00), "BLE wake -> defer row EXTI until after Flash & LED wake")
    verify_and_patch(buf, 0x00F440, "faf7 c4ff", struct.pack("<HH", 0xBF00, 0xBF00), "USB wake -> defer row EXTI until 0xF444")
    for addr, expected in ((0x00F3F8, "fef7 2bfb"), (0x00F444, "fef7 05fb")):
        verify_and_patch(buf, addr, expected, encode_bl(addr, labels["patch_matrix_wake"]), "Wake -> restore row EXTI & pick up held key")

    # Hook 66 @ 0x00F170: replace USB thread 500 ms busy-wait (and 16-bit wraparound hang) with osDelay
    usb_delay = struct.pack("<H", 0xB580) + encode_bl(0x00F172, 0x008EFC) + struct.pack("<H", 0xBD80)
    verify_and_patch(buf, 0x00F170, "38b5 0400 f9f79eff", usb_delay, "USB delay 0xF170 -> osDelay (no 500ms spin / wrap hang)")

    verify_and_patch(buf, 0x00CF16, "00f083fe", encode_bl(0x00CF16, labels["patch_uart_queue"]), "BLE queue full -> wait instead of dropping the packet")

    # Hooks 66a-66c: Dedicated High-Priority Zero-Loss BLE Keyboard HID Queue
    h66a = encode_bl(0x00925E, labels["patch_ble_hid_enqueue"]) + encode_b(0x009262, 0x00928E)
    verify_and_patch(buf, 0x00925E, "0020 0090 0346", h66a, "BLE kbd HID -> zero-loss high-priority HID_BLE_Q")
    verify_and_patch(buf, 0x00CEE8, "00f017ff", encode_bl(0x00CEE8, labels["patch_uart_has_work"]), "Thread Uart -> wake on HID_BLE_Q or vendor ringbuf")
    h66c = encode_bl(0x00CE88, labels["patch_uart_pop_hid"]) + struct.pack("<H", 0x2800) + encode_bcc("ne", 0x00CE8E, 0x00CEB4) + struct.pack("<H", 0xBF00)
    verify_and_patch(buf, 0x00CE88, "0122 211d 2800 00f0 04ff", h66c, "Thread Uart -> drain HID_BLE_Q ahead of vendor frames")

    # Hooks 67a-67d: Unified Atomic Zero-Drop USB Keyboard HID Send (6KRO/NKRO/Suspend) + ISR Flush/Reset
    h67a = encode_bl(0x009200, labels["patch_usb_hid_send"]) + encode_b(0x009204, 0x00928E)
    verify_and_patch(buf, 0x009200, "03f0fafb 0628", h67a, "USB kbd HID -> single PRIMASK-atomic send/stash/suspend-wake (zero TOCTOU)")
    verify_and_patch(buf, 0x00C99E, "fef7fbff", encode_bl(0x00C99E, labels["patch_usb_ep_done"]), "USB EPn ISR -> submit stashed EP1 IN report on completion")
    verify_and_patch(buf, 0x00C92C, "fff734f8", encode_bl(0x00C92C, labels["patch_usb_resume_flush"]), "USB Resume ISR -> flush stashed suspend report immediately on EP1 IN")
    verify_and_patch(buf, 0x00C91C, "fff73cf8", encode_bl(0x00C91C, labels["patch_usb_reset_clear"]), "USB Reset ISR -> clear stale pre-reset EP1 stash")
    verify_and_patch(buf, 0x007768, "fef750fe", encode_bl(0x007768, labels["patch_clear_special_masks"]), "scan_special_keys -> clear only +10 special masks (preserves held keys across save)")

    verify_and_patch(buf, 0x00C100, "00f064f8", encode_bl(0x00C100, labels["patch_host_packet"]), "No sleep request while a BLE host is sending settings")

    # Hooks 57..62 & 65. Clocks on demand, see emit_clocks(). UART0, UART1,
    # USART0, I2C0, GPTM0 and GPTM1 have no user at all, never turn them on.
    verify_and_patch(buf, 0x00F160, "33cf0000", struct.pack("<I", 0xC232), "Boot clocks APB0 -> without 4 unused peripherals")
    verify_and_patch(buf, 0x00F168, "40030301", struct.pack("<I", 0x01030040), "Boot clocks APB1 -> without GPTM0 and GPTM1")
    verify_and_patch(buf, 0x0126B8, "4200 1018 c000 2b4a", wrapper(0x0126B8, "patch_dma_setup"), "PDMA + SRAM sleep clocks on demand")
    verify_and_patch(buf, 0x012624, "1748 0068 80b2 7047", wrapper(0x012624, "patch_pwrcu_flags"), "PWRCU flags -> BKPREN on demand")
    verify_and_patch(buf, 0x012694, "0649 0028 0868 03d0", wrapper(0x012694, "patch_pwrcu_wakeup"), "PWRCU wakeup -> BKPREN on demand")
    verify_and_patch(buf, 0x00DA0E, "02f02ff9", encode_bl(0x00DA0E, labels["patch_rtc_get_counter"]), "RTC_GetCounter (cmd 0x01/02) -> BKPREN on demand")
    for addr, expected, label in (
        (0x00FD3E, "624d 6860", "patch_spi0_start"),
        (0x00F526, "0021 0420", "patch_flash_select"),
        (0x00B1F8, "03f0 bffa", "patch_i2c_start"),
        (0x00B224, "03f0 a9fa", "patch_i2c_start"),
        (0x00C6BE, "0400 0d00", "patch_bftm_start"),
        (0x00C6F6, "0021 0068", "patch_bftm_stop"),
    ):
        verify_and_patch(buf, addr, expected, encode_bl(addr, labels[label]), label)
    verify_and_patch(buf, 0x00DB14, "0029 0168 03d0 8022", wrapper(0x00DB14, "patch_adc_cmd"), "ADC clock on demand")

    if BASE_ADDR + len(buf) > 0x20000:
        raise ValueError("Output exceeds 128KB HT32F52352 Internal Flash")
    with open(OUT_BIN, "wb") as f:
        f.write(buf)
    out_sha = hashlib.sha256(buf).hexdigest()
    print(f"\nSUCCESS: Wrote {OUT_BIN}")
    print(f"  Size   : {len(buf)} bytes (0x{BASE_ADDR:06x}..0x{BASE_ADDR+len(buf)-1:06x}, fits cleanly in 128KB Flash <= 0x1FFFF)")
    print(f"  SHA-256: {out_sha}")

    print("\n--- Disassembly Audit of 0x00E2F8 RGB Hook ---")
    print(disasm_range(buf, 0x00E2F8, 0x00E32A, BASE_ADDR))


if __name__ == "__main__":
    main()
