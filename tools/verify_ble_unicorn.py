# /// script
# dependencies = ["unicorn==2.1.4"]
# ///
"""Independent Cortex-M0 cross-check. Run with uv run tools/verify_ble_unicorn.py."""
import struct
from pathlib import Path

from unicorn import UC_ARCH_ARM, UC_MODE_MCLASS, UC_MODE_THUMB, Uc
from unicorn.arm_const import (
    UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M0,
)

ROOT = Path(__file__).resolve().parents[1]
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


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so assertions execute")
    check_stock()
    check_patched()
