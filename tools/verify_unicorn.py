# /// script
# dependencies = ["unicorn==2.1.4"]
# ///
"""Independent Cortex-M0 cross-check. Run with uv run tools/verify_unicorn.py.

Add --bench to estimate the CPU time of the Animate thread instead.
"""
import os
import random
import struct
import sys
from pathlib import Path

from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc
from unicorn.arm_const import (
    UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R4, UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M0,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)  # the emulator suite opens the firmware by relative path
import verify_patch_emu as emulator

SET_SECONDS, VETO_LED, RESET = 0xAFBC, 0xAF66, 0xAFAA
STACK, RETURN = 0x20003418, 0x1F000


class Timer:
    def __init__(self, path):
        self.cpu = Uc(UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB)
        self.cpu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        self.cpu.mem_map(0, 0x20000)
        self.cpu.mem_map(0x20000000, 0x4000)
        self.cpu.mem_write(0x4000, path.read_bytes())
        self.cpu.reg_write(UC_ARM_REG_SP, STACK)
        # Firmware globals normally initialized before the first Idle poll.
        self.cpu.mem_write(0x200029C8, struct.pack("<I", 0x20002734))
        self.cpu.mem_write(0x20002734, b"\x01")  # RGB on, overlays off

    def tick(self, t):
        self.cpu.mem_write(0x200003D0, struct.pack("<H", t & 0xFFFF))
        self.cpu.mem_write(0x200003E0, struct.pack("<I", t >> 16))

    def call(self, fn, arg=0):
        self.cpu.reg_write(UC_ARM_REG_R0, arg)
        self.cpu.reg_write(UC_ARM_REG_LR, RETURN | 1)
        self.cpu.emu_start(fn | 1, RETURN, count=200)
        if self.cpu.reg_read(UC_ARM_REG_PC) != RETURN or self.cpu.reg_read(UC_ARM_REG_SP) != STACK:
            raise AssertionError(f"Unbalanced or missing return from {fn:#x}")
        return self.cpu.reg_read(UC_ARM_REG_R0)


def check_stock():
    timer = Timer(ROOT / "firmware/stock/annepro2_discovery_KEY_APP.bin")
    # The unit check vetoes sleep even after 3700 ticks have elapsed.
    # At 656 seconds the stored threshold instead truncates to 64 ticks.
    for seconds, stored, veto in ((36, 3600, 0), (37, 3700, 1), (600, 60000, 1),
                                  (656, 64, 0), (3600, 32320, 1)):
        timer.call(SET_SECONDS, seconds)
        assert struct.unpack("<H", timer.cpu.mem_read(0x20002992, 2))[0] == stored
        timer.cpu.mem_write(0x20002990, struct.pack("<H", stored))
        assert timer.call(VETO_LED) == 1
        timer.call(0xAFB2)  # one more 20 ms animation update
        assert timer.call(VETO_LED) == veto, seconds
    print("Stock 3.08 unit mismatch and 16-bit truncation reproduced")


def check_patched():
    timer = Timer(ROOT / "annepro2_discovery_KEY_APP_3.08_11layers.bin")
    for start in (0x23, 0xFFFE, 0xFFFFFFF0):
        for seconds in range(10, 3601):
            timer.tick(start)
            timer.call(SET_SECONDS, seconds)
            timer.tick(start + seconds * 100 - 1)
            assert timer.call(VETO_LED) == 1, (start, seconds, "early")
            timer.tick(start + seconds * 100)
            assert timer.call(VETO_LED) == 0, (start, seconds, "late")
            timer.call(RESET)
            assert timer.call(VETO_LED) == 1, (start, seconds, "reset")
    print("v6 Cortex-M0 cross-check passed for 3 × 3591 intervals, before/at/reset")


class Animation:
    """One pass of the Animate thread loop, 0x1355E up to its branch back."""
    LOOP, END, CTX, FRAME = 0x1355E, 0x1356A, 0x20000478, 0x20000530
    STACK = 0x20002F40, 0x200030C0
    SUBMIT = 0xFE6C  # (channel, source, length), starts the SPI0 PDMA transfer

    def __init__(self, image, effect, seed, palette=None, end=END):
        emu = emulator.setup_rgb_effect(image, effect, palette or random.Random(seed).randbytes(21))
        self.end = end
        self.cpu = cpu = Uc(UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB)
        cpu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        cpu.mem_map(0, 0x20000)
        cpu.mem_map(0x20000000, 0x4000)
        cpu.mem_map(0x40000000, 0x100000)  # idle peripherals read as zero
        cpu.mem_map(0xE000E000, 0x1000)
        cpu.mem_write(0, bytes(emu.flash))
        for stub in (0x58B8, 0x8EFC, self.SUBMIT):  # GPIO, RTOS delay, DMA
            cpu.mem_write(stub, b"\x70\x47")
        cpu.mem_write(0x20000000, bytes(emu.sram))
        cpu.mem_write(self.STACK[0], b"\xa5" * (self.STACK[1] - self.STACK[0]))
        self.packets = []
        cpu.hook_add(UC_HOOK_CODE, self._submit, begin=self.SUBMIT, end=self.SUBMIT)
        self.step = 0

    def _submit(self, cpu, *_):
        source, length = (cpu.reg_read(UC_ARM_REG_R0 + i) for i in (1, 2))
        self.packets.append(bytes(cpu.mem_read(source, length)))

    def frame(self, layer, brightness, keys):
        cpu = self.cpu
        self.step += 1
        cpu.mem_write(0x200003D0, struct.pack("<H", self.step * 2 & 0xFFFF))
        cpu.mem_write(0x200026FA, bytes([layer]))
        cpu.mem_write(0x2000275A, bytes([brightness]))
        cpu.mem_write(self.CTX + 0x18, struct.pack("<5H", *keys))
        cpu.reg_write(UC_ARM_REG_R4, self.CTX - 4)
        cpu.reg_write(UC_ARM_REG_SP, self.STACK[1])
        cpu.emu_start(self.LOOP | 1, self.end, count=200_000)
        if cpu.reg_read(UC_ARM_REG_PC) != self.end or cpu.reg_read(UC_ARM_REG_SP) != self.STACK[1]:
            raise AssertionError(f"Frame {self.step} did not complete, PC={cpu.reg_read(UC_ARM_REG_PC):#x}")
        low, high = (edge - 0x20000000 for edge in self.STACK)
        sram = bytes(cpu.mem_read(0x20000000, 0x4000))
        return sram[:low], sram[high:]  # everything except the thread's own stack

    def stack_used(self):
        stack = bytes(self.cpu.mem_read(self.STACK[0], self.STACK[1] - self.STACK[0]))
        return len(stack.lstrip(b"\xa5"))


def check_rgb(frames=1500):
    image = (ROOT / emulator.PATCHED_BIN).read_bytes()
    reference = emulator.without_rgb_fast_paths(image, (ROOT / emulator.STOCK_BIN).read_bytes())
    sent = peak = 0
    for effect in range(1, 28):
        rng = random.Random(effect)
        old, new = (Animation(fw, effect, effect) for fw in (reference, image))
        keys, layer, brightness = [0] * 5, 0, 80
        for i in range(frames):
            if rng.random() < 0.08:
                keys[rng.randrange(5)] ^= 1 << rng.randrange(14)
            if rng.random() < 0.02:
                layer = rng.randrange(11)
            if rng.random() < 0.01:
                brightness = rng.randrange(101)
            assert old.frame(layer, brightness, keys) == new.frame(layer, brightness, keys), (effect, i)
        assert old.packets == new.packets and new.packets, effect
        # Several stock effects draw nothing during their first 250 frames.
        # Only solid, bitmap and off are static, apart from the layer key.
        assert len(set(new.packets)) > frames // 20 or effect in (1, 2, 9), effect
        # Leave room for the 64 B that an interrupt and a context switch push.
        assert new.stack_used() <= old.stack_used() <= 384 - 64, effect
        sent += len(new.packets)
        peak = max(peak, new.stack_used())
    print(f"RGB fast paths match in all SRAM and {sent} SPI packets, 27 effects × {frames} frames, peak stack {peak} B")


def instruction_cycles(hw):
    """Cortex-M0+ timing with zero wait states. A taken Bcc costs one more."""
    if hw >> 12 == 0b1100 or hw >> 9 in (0b1011010, 0b1011110):  # LDM, STM, PUSH, POP
        count = (hw & (0x1FF if hw >> 12 == 0b1011 else 0xFF)).bit_count()
        return count + (2 if hw >> 8 == 0xBD else 1)
    if 0x4800 <= hw < 0xA000:  # every LDR and STR form
        return 2
    if hw >> 11 == 0b11100 or hw >> 8 == 0x47 or hw & 0xFF87 in (0x4487, 0x4687):  # B, BX, BLX, PC writes
        return 2
    return 3 if hw >> 11 == 0b11110 else 1  # BL, MRS, MSR, DSB


def frame_cycles(image, fx, frames, end=Animation.END):
    """Average cycles per pass, idle keyboard, past the first 250 blank frames."""
    run = Animation(image, fx["id"], 0, bytes(fx["palette"]), end)
    flash = bytes(run.cpu.mem_read(0, 0x20000))
    cost = [instruction_cycles(hw) for hw, in struct.iter_unpack("<H", flash)]
    total, branch = 0, None

    def count(_, addr, *__):
        nonlocal total, branch
        total += cost[addr >> 1] + (branch is not None and addr != branch + 2)
        branch = addr if flash[addr + 1] >> 4 == 0b1101 else None

    for _ in range(250):
        run.frame(0, 80, [0] * 5)
    run.cpu.hook_add(UC_HOOK_CODE, count)
    for _ in range(frames):
        run.frame(0, 80, [0] * 5)
    return total / frames


def bench(frames=250):
    from ap2d_studio import RGB_EFFECTS
    image = (ROOT / emulator.PATCHED_BIN).read_bytes()
    stock = (ROOT / emulator.STOCK_BIN).read_bytes()
    reference = emulator.without_rgb_fast_paths(image, stock)
    print("Average cycles per 20 ms Animate pass, and CPU load at 48 MHz\n")
    print(f"{'effect':26}{'stock':>9}{'v6':>9}{'v6.1':>9}{'v6.1 load':>11}")
    for fx in RGB_EFFECTS:
        old, new = (frame_cycles(fw, fx, frames) for fw in (reference, image))
        # The stock loop ends later and never had the creative effects.
        base = "-" if fx["custom"] else f"{frame_cycles(stock, fx, frames, 0x13578):.0f}"
        print(f"{fx['name']:26}{base:>9}{old:>9.0f}{new:>9.0f}{new * 50 / 48e6:>11.2%}")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so assertions execute")
    if sys.argv[1:] == ["--bench"]:
        bench()
    else:
        check_stock()
        check_patched()
        check_rgb()
