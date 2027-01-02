# /// script
# dependencies = ["unicorn==2.1.4"]
# ///
"""Whole keyboard simulator. Boots the real image, scheduler and interrupts.

Unicorn executes the Cortex-M0 code. This file adds what the HT32F52352 has
around it: NVIC, SysTick, clocks, GPIO, EXTI, timers, PDMA, UART, SPI, ADC and
the key matrix. Time is counted in 48 MHz cycles with zero wait states.

It also reports what a unit test cannot see:
  * how long the CPU really runs, sleeps (WFI) and deep sleeps,
  * which peripheral clocks are on during that time,
  * any access to a peripheral whose clock is off.
"""
import heapq
import struct
from collections import Counter, defaultdict
from pathlib import Path

from unicorn import (
    UC_ARCH_ARM, UC_HOOK_BLOCK, UC_HOOK_INTR, UC_MODE_MCLASS, UC_MODE_THUMB, Uc, UcError,
)
from unicorn.arm_const import (
    UC_ARM_REG_CONTROL, UC_ARM_REG_LR, UC_ARM_REG_MSP, UC_ARM_REG_PC, UC_ARM_REG_PRIMASK,
    UC_ARM_REG_PSP, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12,
    UC_ARM_REG_SP, UC_ARM_REG_XPSR, UC_CPU_ARM_CORTEX_M0,
)

ROOT = Path(__file__).resolve().parents[1]
STOCK = ROOT / "firmware/stock/annepro2_discovery_KEY_APP.bin"
PATCHED = ROOT / "annepro2_discovery_KEY_APP_3.08_11layers.bin"
HCLK = 48_000_000
MS = HCLK // 1000
FRAME = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12, UC_ARM_REG_LR)

# Register page -> (name, clock register, bit). GPIO, AFIO and EXTI included.
AHB, APB0, APB1 = 0x24, 0x2C, 0x30
PERIPHERALS = {
    0x40000: ("USART0", APB0, 8), 0x40001: ("UART0", APB0, 10), 0x40004: ("SPI0", APB0, 4),
    0x40010: ("ADC", APB1, 24), 0x40022: ("AFIO", APB0, 14), 0x40024: ("EXTI", APB0, 15),
    0x40034: ("SCTM0", APB1, 28), 0x40035: ("SCTM1", APB1, 29),
    0x40040: ("USART1", APB0, 9), 0x40041: ("UART1", APB0, 11), 0x40044: ("SPI1", APB0, 5),
    0x40048: ("I2C0", APB0, 0), 0x40049: ("I2C1", APB0, 1), 0x4006A: ("RTC/PWRCU", APB1, 6),
    0x4006E: ("GPTM0", APB1, 8), 0x4006F: ("GPTM1", APB1, 9), 0x40074: ("SCTM1", APB1, 29),
    0x40075: ("SCTM1", APB1, 29), 0x40076: ("BFTM0", APB1, 16), 0x40077: ("BFTM1", APB1, 17),
    0x40090: ("PDMA", AHB, 4), 0x400A8: ("USB", AHB, 10), 0x400AA: ("USB", AHB, 10),
    0x400B0: ("GPIOA", AHB, 16), 0x400B2: ("GPIOB", AHB, 17),
    0x400B4: ("GPIOC", AHB, 18), 0x400B6: ("GPIOD", AHB, 19),
}
CLOCKS = {(reg, bit): name for name, reg, bit in PERIPHERALS.values()}
IRQ = dict(RTC=1, EXTI0_1=4, EXTI2_3=5, EXTI4_15=6, ADC=8, GPTM1=11, GPTM0=12, SCTM0=13, SCTM1=14,
           BFTM0=17, BFTM1=18, I2C1=20, SPI0=21, SPI1=22, USART1=24, USB=29, PDMA0_1=30, PDMA2_5=31)

# Matrix wiring from the pin table at 0x5BB0: port page, bit.
COLUMNS = [("C", 4), ("C", 5), ("C", 8), ("C", 0), ("A", 10), ("B", 1), ("A", 8),
           ("C", 13), ("C", 12), ("A", 15), ("A", 14), ("A", 11), ("D", 1), ("D", 2)]
ROWS = [2, 1, 15, 14, 3]  # all on port C
BLE_SWITCH, USB_DETECT, BLE_WAKE = ("C", 10), ("C", 11), ("A", 6)


def block_cycles(code):
    """Cortex-M0+ instruction timing. Branches that end a block count as taken."""
    total = i = 0
    while i + 1 < len(code):
        hw = code[i] | code[i + 1] << 8
        i += 2
        if hw >> 12 == 0b1100 or hw >> 9 in (0b1011010, 0b1011110):
            n = (hw & (0x1FF if hw >> 12 == 0b1011 else 0xFF)).bit_count()
            total += n + (2 if hw >> 8 == 0xBD else 1)
        elif 0x4800 <= hw < 0xA000 or hw >> 11 == 0b11100 or hw >> 8 == 0x47 or hw & 0xFF87 in (0x4487, 0x4687):
            total += 2
        elif hw >> 11 == 0b11110:
            total += 3
            i += 2
        elif hw >> 12 == 0b1101:
            total += 2
        else:
            total += 1
    return total


class Keyboard:
    def __init__(self, image, ble=True, usb=False, spi_flash=b"", trace=(),
                 row_rise_us=0.0, row_fall_us=0.0):
        if isinstance(image, (str, Path)):
            image = Path(image).read_bytes()
        self.flash = b"\xff" * 0x4000 + image
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M0)
        uc.mem_map(0, 0x20000)
        uc.mem_write(0, self.flash)
        uc.mem_map(0x20000000, 0x4000)
        uc.mmio_map(0x40000000, 0x100000, self._read, None, self._write, None)
        uc.mmio_map(0xE000E000, 0x1000, self._scs_read, None, self._scs_write, None)
        uc.hook_add(UC_HOOK_BLOCK, self._block)
        uc.hook_add(UC_HOOK_INTR, self._interrupt)

        self.now = 0
        self.events, self._order = [], 0
        self.regs = defaultdict(int)
        self.regs[0x40088000 + AHB] = 0x65
        for i in range(4):  # unique ID, checked before boot continues
            self.regs[0x40080310 + 4 * i] = 0x1234 + i
        self.costs, self.entries = {}, {}
        self.pending, self.enabled, self.active = set(), set(), []
        self.priority = defaultdict(int)
        self.trap = None
        self.sleeping = self.halted = False
        self.deadline = 0

        # SysTick, in cycles of HCLK / 8 or HCLK
        self.st_ctrl = self.st_load = 0
        self.st_next = None

        # board
        self.keys = set()
        self.ble, self.usb = ble, usb
        self.row_rise_us = float(row_rise_us)
        self.row_fall_us = float(row_fall_us)
        self._row_state = [0] * len(ROWS)
        self._row_target = [0] * len(ROWS)
        self._row_gen = [0] * len(ROWS)
        self.spi = bytearray(b"\xff" * 0x40000)
        self.spi[:len(spi_flash)] = spi_flash
        self.spi_cmd, self.spi_rx, self.spi_down, self.spi_wel = [], 0xFF, False, False
        self.spi0_busy_until = 0
        self.uart_tx_done_until = 0
        self.pdma3_stall_cycles = 0
        self.exti_level = {}
        self.ble_rx = []
        self.ble_auto = True
        self.ble_wake = 1  # PA6, the controller pulls it low before it talks
        self.led_frames, self.uart_tx, self.usb_tx, self.log = [], [], [], []
        self.usb_sram = bytearray(1024)
        self.imu, self.imu_reg, self.imu_phase = {0x0F: 0x33, 0x2D: 0x40}, 0, 0
        self.trace = set(trace)

        # accounting
        self.cycles = Counter()      # run, sleep, deep
        self.clock_time = Counter()  # (state, peripheral) -> cycles
        self.sleep_bits = Counter()  # low AHBCCR bits while in WFI
        self.accesses = Counter()
        self.violations = Counter()
        self.irq_count = Counter()
        self.thread_time = Counter()
        self.wakeups = 0

        sp, reset = struct.unpack_from("<II", image)
        uc.reg_write(UC_ARM_REG_MSP, sp)
        uc.reg_write(UC_ARM_REG_SP, sp)
        self.pc = reset & ~1

    # --- time -----------------------------------------------------------------

    def at(self, delay, fn):
        self._order += 1
        heapq.heappush(self.events, (self.now + max(1, int(delay)), self._order, fn))
        self.deadline = min(self.deadline, self.events[0][0])

    def _clocks(self):
        ck = self.regs
        ahb, a0, a1 = (ck[0x40088000 + r] for r in (AHB, APB0, APB1))
        key = (ahb, a0, a1)
        if key != getattr(self, "_ck_key", None):
            self._ck_key = key
            regs = {AHB: ahb, APB0: a0, APB1: a1}
            self._ck_on = [n for (r, b), n in CLOCKS.items() if regs[r] >> b & 1]
        return self._ck_on

    def _spend(self, cycles, state):
        self.now += cycles
        self.cycles[state] += cycles
        if state != "deep":
            self.clock_time[state, tuple(self._clocks())] += cycles
        if state == "sleep":
            self.sleep_bits[self.regs[0x40088024] & 0x65] += cycles

    def _due(self):
        while self.events and self.events[0][0] <= self.now:
            heapq.heappop(self.events)[2]()
        if self.st_next is not None and self.now >= self.st_next:
            self.st_next += self._tick_cycles()
            if self.st_next <= self.now:
                self.st_next = self.now + self._tick_cycles()
            self.st_ctrl |= 1 << 16
            if self.st_ctrl & 2:
                self.pend(15)

    def _tick_cycles(self):
        return (self.st_load + 1) * (1 if self.st_ctrl & 4 else 8)

    def _next(self):
        times = [self.events[0][0]] if self.events else []
        if self.st_next is not None:
            times.append(self.st_next)
        return min(times) if times else None

    # --- CPU ------------------------------------------------------------------

    def _block(self, uc, addr, size, _):
        cost = self.costs.get((addr, size))
        if cost is None:
            cost = self.costs[addr, size] = block_cycles(bytes(uc.mem_read(addr, size)))
        if self.now >= self.deadline or (self.pending and self._deliverable() is not None):
            self.stop_pc = addr
            uc.emu_stop()
            return
        self.now += cost
        self._run_cost += cost
        hook = self.entries.get(addr)
        if hook:
            hook(self)

    def _interrupt(self, uc, number, _):
        self.trap = number
        uc.emu_stop()

    def _deliverable(self):
        if self.uc.reg_read(UC_ARM_REG_PRIMASK) & 1:
            return None
        ready = [(self.priority[n], n) for n in self.pending if n < 16 or n - 16 in self.enabled]
        if not ready:
            return None
        level, number = min(ready)
        if self.active and self.priority[self.active[-1]] <= level:
            return None
        return number

    def pend(self, number):
        self.pending.add(number)

    def irq(self, name):
        self.pend(16 + IRQ[name])

    def _enter(self, number):
        uc = self.uc
        self.pending.discard(number)
        handler = bool(self.active)
        psp = not handler and uc.reg_read(UC_ARM_REG_CONTROL) & 2
        sp = uc.reg_read(UC_ARM_REG_SP)
        xpsr = uc.reg_read(UC_ARM_REG_XPSR)
        pad = sp & 4
        new = sp - 0x20 - pad
        frame = [uc.reg_read(r) for r in FRAME] + [self.pc, xpsr & ~0x200 | 1 << 24 | pad << 7]
        uc.mem_write(new, struct.pack("<8I", *frame))
        uc.reg_write(UC_ARM_REG_SP, new)
        uc.reg_write(UC_ARM_REG_XPSR, 1 << 24 | number)
        uc.reg_write(UC_ARM_REG_LR, 0xFFFFFFF1 if handler else 0xFFFFFFFD if psp else 0xFFFFFFF9)
        self.active.append(number)
        self.irq_count[number] += 1
        vector, = struct.unpack_from("<I", self.flash, 0x4000 + 4 * number)
        self.pc = vector & ~1
        self._spend(16, "run")

    def _exit(self, code):
        uc = self.uc
        self.active.pop()
        outer = self.active[-1] if self.active else 0
        uc.reg_write(UC_ARM_REG_XPSR, 1 << 24 | outer)
        control = uc.reg_read(UC_ARM_REG_CONTROL) & 1
        if not outer:
            uc.reg_write(UC_ARM_REG_CONTROL, control | (2 if code & 4 else 0))
        sp = uc.reg_read(UC_ARM_REG_SP)
        frame = struct.unpack("<8I", uc.mem_read(sp, 32))
        for reg, value in zip(FRAME, frame):
            uc.reg_write(reg, value)
        uc.reg_write(UC_ARM_REG_SP, sp + 0x20 + (4 if frame[7] & 0x200 else 0))
        uc.reg_write(UC_ARM_REG_XPSR, frame[7] & 0xF1000000 | outer)
        self.pc = frame[6] & ~1
        self._spend(13, "run")

    def run(self, ms=None, until=None, limit_ms=10_000):
        """Advance by ms of simulated time, or until a condition on self is true."""
        end = self.now + int((ms if ms is not None else limit_ms) * MS)
        uc = self.uc
        while self.now < end:
            if until and until(self):
                return True
            self._due()
            if self.sleeping:
                # PRIMASK does not keep a pending, enabled interrupt from waking WFI.
                if any(n < 16 or n - 16 in self.enabled for n in self.pending):
                    self.sleeping = False
                    self.wakeups += 1
                    continue
                deep = self.scr() & 4
                step = self.events[0][0] if deep and self.events else None if deep else self._next()
                step = end if step is None else min(step, end)
                before = self.now
                self._spend(max(1, step - self.now), "deep" if deep else "sleep")
                if deep and self.st_next is not None:
                    self.st_next += self.now - before  # SysTick is stopped
                continue
            number = self._deliverable() if self.pending else None
            if number is not None:
                self._enter(number)
            upcoming = self._next()
            self.deadline = end if upcoming is None else min(upcoming, end)
            self.trap, self.stop_pc, self._run_cost = None, None, 0
            clocks = tuple(self._clocks())
            try:
                uc.emu_start(self.pc | 1, 0xFFFFFFFE)
            except UcError as exc:
                raise RuntimeError(f"{exc} at PC={uc.reg_read(UC_ARM_REG_PC):#x} LR={uc.reg_read(UC_ARM_REG_LR):#x}") from exc
            self.cycles["run"] += self._run_cost
            self.clock_time["run", clocks] += self._run_cost
            self.thread_time[self.active[-1] if self.active else self.current_thread()] += self._run_cost
            if self.stop_pc is not None:
                self.pc = self.stop_pc
                continue
            pc = uc.reg_read(UC_ARM_REG_PC)
            if self.trap == 8:
                self._exit(uc.reg_read(UC_ARM_REG_PC) | 1)
            elif self.trap == 2:
                self.pc = pc
                self._enter(11)
            elif self.trap is None and struct.unpack("<H", uc.mem_read(pc - 2, 2))[0] in (0xBF30, 0xBF20):
                self.pc, self.sleeping = pc, True
                if self.scr() & 4:
                    if self.ble and self.now < self.uart_tx_done_until:
                        self.violations["USART1", "deep_sleep_before_txc", hex(pc), hex(self.uart_tx_done_until - self.now)] += 1
                    self._matrix_changed()
            else:
                raise RuntimeError(f"Trap {self.trap} at {pc:#x}")
        return until is None

    def current_thread(self):
        tcb = self.word(0x200003DC)  # pxCurrentTCB
        return tcb

    def word(self, addr):
        return struct.unpack("<I", self.uc.mem_read(addr, 4))[0]

    def byte(self, addr):
        return self.uc.mem_read(addr, 1)[0]

    def scr(self):
        return self.regs[0xE000ED10]

    # --- system control space -------------------------------------------------

    def _scs_read(self, uc, off, size, _):
        addr = 0xE000E000 + off
        if off == 0x10:
            value, self.st_ctrl = self.st_ctrl, self.st_ctrl & ~(1 << 16)
            return value
        if off == 0x14:
            return self.st_load
        if off == 0x18 and self.st_next is not None:
            return max(0, self.st_next - self.now) // (1 if self.st_ctrl & 4 else 8)
        if off in (0x100, 0x180):
            return sum(1 << n for n in self.enabled)
        if off in (0x200, 0x280):
            return sum(1 << n - 16 for n in self.pending if n >= 16)
        if off == 0xD04:
            return (self.active[-1] if self.active else 0) | (1 << 28 if 14 in self.pending else 0)
        return self.regs[addr]

    def _scs_write(self, uc, off, size, value, _):
        addr = 0xE000E000 + off
        bits = [n for n in range(32) if value >> n & 1]
        if off == 0x10:
            was, self.st_ctrl = self.st_ctrl & 1, value & 7
            if value & 1 and not was:
                self.st_next = self.now + self._tick_cycles()
            elif not value & 1:
                self.st_next = None
            self.deadline = 0
        elif off == 0x14:
            self.st_load = value & 0xFFFFFF
        elif off == 0x18:
            if self.st_next is not None:
                self.st_next = self.now + self._tick_cycles()
        elif off == 0x100:
            self.enabled.update(bits)
        elif off == 0x180:
            self.enabled.difference_update(bits)
        elif off == 0x200:
            self.pending.update(n + 16 for n in bits)
        elif off == 0x280:
            self.pending.difference_update(n + 16 for n in bits)
        elif 0x400 <= off < 0x420:
            for i in range(4):
                self.priority[16 + (off & ~3) - 0x400 + i] = value >> 8 * i + 6 & 3
        elif off in (0xD1C, 0xD20):
            for i in range(4):
                self.priority[(8 if off == 0xD1C else 12) + i] = value >> 8 * i + 6 & 3
            self.regs[addr] = value
        elif off == 0xD04:
            if value >> 28 & 1:
                self.pend(14)
            if value >> 27 & 1:
                self.pending.discard(14)
        else:
            self.regs[addr] = value

    # --- peripherals ----------------------------------------------------------

    def _clocked(self, addr, kind):
        info = PERIPHERALS.get(addr >> 12)
        if info is None:
            return True
        name, reg, bit = info
        self.accesses[name] += 1
        if self.regs[0x40088000 + reg] >> bit & 1:
            return True
        self.violations[name, kind, hex(self.uc.reg_read(UC_ARM_REG_PC)), hex(addr)] += 1
        return False

    def _read(self, uc, off, size, _):
        addr = 0x40000000 + off
        if not self._clocked(addr, "read"):
            return 0
        page, reg = addr >> 12, addr & 0xFFF
        value = self.regs[addr & ~3]
        if page == 0x40088:  # CKCU
            if reg == 0x08:
                value = 0x3F
            elif reg == 0x34:
                value = self.regs[0x40088004] & 7
        elif page == 0x4006A:
            value = {0x108: 0x27, 0x100: 0}.get(reg, value)
            if reg == 0x00:  # RTC counter
                on = self.regs[0x4006A008] & 1
                value = (self.now - self.rtc_origin) * 32768 // HCLK >> (self.regs[0x4006A008] >> 8 & 15) if on else 0
        elif page in (0x400B0, 0x400B2, 0x400B4, 0x400B6) and reg == 0x1C:
            value = self._inputs("ABCD"[(page - 0x400B0) // 2])
        elif page in (0x40044, 0x40004):  # SPI
            if reg == 0x10:
                value = self.spi_rx if page == 0x40044 else 0xFF
            elif reg == 0x14:
                if page == 0x40004 and self.now < self.spi0_busy_until:
                    value = (1 << 8) | 0b100  # BUSY=1 while SPI0 shift register is active
                else:
                    value = 0b011 | 0b100     # TXBE | TXE | RXBNE, BUSY=0
            elif reg == 0x1C:
                value = 0
        elif page == 0x40040:  # USART1
            if reg == 0x00:
                value = self.ble_rx.pop(0) if self.ble_rx else 0
            elif reg == 0x10:
                value = self._uart_status()
            elif reg == 0x08:
                value = value & ~(0xF << 24) | min(15, len(self.ble_rx)) << 24
            elif reg == 0x1C:
                value = len(self.ble_rx) << 8
        elif page == 0x40049 and reg == 0x0C:
            self.regs[addr] = value & ~4  # reading clears ADRS
            if value == 0x180004:
                self._i2c_event(0x190000)
        elif page == 0x40049 and reg == 0x18:
            value = self.imu.get(self.imu_reg, 0)
        elif page == 0x40010:
            if reg == 0x30 or reg == 0x80 or reg == 0x84:
                value = 0xA00
        elif page in (0x40076, 0x40077) and reg == 0x08:
            value = self._bftm_count(page)
        elif page == 0x400AA:  # USB endpoint SRAM (1 KB)
            off_s = addr & 0x3FC
            value = struct.unpack_from("<I", self.usb_sram, off_s)[0]
        elif page == 0x40024 and reg == 0x44:
            value = self.regs[addr]
        if "mmio" in self.trace:
            self.log.append((self.now, "R", hex(addr), hex(value), hex(uc.reg_read(UC_ARM_REG_PC))))
        return value >> 8 * (addr & 3)

    def _write(self, uc, off, size, value, _):
        addr = 0x40000000 + off
        if not self._clocked(addr, "write"):
            return
        page, reg = addr >> 12, addr & 0xFFF
        old = self.regs[addr]
        if "mmio" in self.trace:
            self.log.append((self.now, "W", hex(addr), hex(value), hex(uc.reg_read(UC_ARM_REG_PC))))
        if page in (0x400B0, 0x400B2, 0x400B4, 0x400B6):
            base = addr & ~0xFFF
            out = self.regs[base + 0x20]
            if reg == 0x24:
                value, addr = out | value & 0xFFFF & ~(value >> 16), base + 0x20
            elif reg == 0x28:
                value, addr = out & ~value, base + 0x20
            self.regs[addr] = value
            self._matrix_changed()
            self._chip_select(page, out, self.regs[base + 0x20])
            return
        if page == 0x40024:
            if reg in (0x44, 0x48):  # write 1 to clear the edge flags
                value = old & ~value
            self.regs[addr] = value
            if reg < 0x40:
                self._matrix_changed()
            self._exti_irq()
            return
        if page == 0x40090:
            return self._pdma_write(addr, reg, value)
        if page == 0x400AA:  # USB endpoint SRAM
            off_s = addr & 0x3FF
            for i in range(size):
                self.usb_sram[off_s + i] = value >> 8 * i & 0xFF
            return
        if page == 0x400A8:  # HT32 USB device controller
            return self._usb_write(addr, reg, value, old)
        self.regs[addr] = value
        if addr == 0x4006A008 and value & 1 and not old & 1:
            self.rtc_origin = self.now
        if page == 0x40044 and reg == 0x10:
            self.spi_rx = self._spi_flash(value & 0xFF)
        elif page == 0x40004 and reg == 0x10:
            # SPI0 shift takes ~64 cycles per byte (6 MHz SCLK at 48 MHz PCLK)
            self.spi0_busy_until = max(self.spi0_busy_until, self.now) + 64
        elif page in (0x40076, 0x40077):
            self._bftm_write(page, reg, value, old)
        elif page == 0x40010 and value and reg in (0x08, 0x0C, 0x70, 0x04):
            self.at(20 * 48, lambda: self._adc_done())
        elif page in (0x40034, 0x40035, 0x40074, 0x40075, 0x4006E, 0x4006F):
            self._timer_write(page, reg, value, old)
        elif page == 0x40049:
            self._i2c_write(reg, value)
        elif page == 0x40040 and reg in (0x08, 0x0C):
            self._uart_irq()

    # GPIO, key matrix and EXTI

    def _out(self, port, bit):
        return self.regs[{"A": 0x400B0020, "B": 0x400B2020, "C": 0x400B4020, "D": 0x400B6020}[port]] >> bit & 1

    def _inputs(self, port):
        value = self.regs[{"A": 0x400B0020, "B": 0x400B2020, "C": 0x400B4020, "D": 0x400B6020}[port]]
        if port == "A":
            value = value & ~(1 << BLE_WAKE[1]) | self.ble_wake << BLE_WAKE[1]
        if port == "C":
            value &= ~(sum(1 << b for b in ROWS) | 1 << BLE_SWITCH[1] | 1 << USB_DETECT[1])
            value |= self.ble << BLE_SWITCH[1] | self.usb << USB_DETECT[1]
            if self.row_rise_us > 0.0 or self.row_fall_us > 0.0:
                for r, st in enumerate(self._row_state):
                    if st:
                        value |= 1 << ROWS[r]
            else:
                for row, col in self.keys:
                    if self._out(*COLUMNS[col]):
                        value |= 1 << ROWS[row]
        return value

    def _update_row_rc(self):
        if self.row_rise_us <= 0.0 and self.row_fall_us <= 0.0:
            return
        raw = [0] * len(ROWS)
        for row, col in self.keys:
            if self._out(*COLUMNS[col]):
                raw[row] = 1
        for r in range(len(ROWS)):
            tgt = raw[r]
            if tgt == self._row_target[r]:
                continue
            self._row_target[r] = tgt
            self._row_gen[r] += 1
            gen = self._row_gen[r]
            if tgt == self._row_state[r]:
                continue
            delay_us = self.row_rise_us if tgt else self.row_fall_us
            if delay_us <= 0.0:
                self._row_state[r] = tgt
            else:
                def _done(row=r, level=tgt, g=gen):
                    if self._row_gen[row] == g:
                        self._row_state[row] = level
                        self._matrix_changed()
                self.at(max(1, int(delay_us * 48)), _done)

    def _matrix_changed(self):
        """Edge detection for the lines the firmware selects with AFIO ESSR."""
        self._update_row_rc()
        levels = {}
        for port in "ABCD":
            value = self._inputs(port)
            for bit in range(16):
                levels[port, bit] = value >> bit & 1
        for line in range(16):
            port = "ABCD"[(self.regs[0x40022000 + (line >> 3) * 4] >> (line & 7) * 4 & 0xF) % 4]
            new, old = levels[port, line], self.exti_level.get(line, 0)
            self.exti_level[line] = new
            # The wake-up path is level sensitive: 0 = high, 1 = low wakes.
            if self.regs[0x40024050] >> line & 1 and self.regs[0x40024054] >> line & 1 != new:
                self.regs[0x40024058] |= 1 << line
                if self.regs[0x40024050] >> 31 & 1 and self.scr() & 4:
                    self.pend(16 + 3)
            if new == old:
                continue
            kind = self.regs[0x40024000 + 4 * line] >> 28 & 7
            if kind == 4 or kind == 3 and new or kind == 2 and not new:
                self.regs[0x40024044] |= 1 << line
        self._exti_irq()

    def _exti_irq(self):
        active = self.regs[0x40024044] & self.regs[0x40024040]
        for mask, name in ((3, "EXTI0_1"), (0xC, "EXTI2_3"), (0xFFF0, "EXTI4_15")):
            if active & mask:
                self.irq(name)
            else:
                self.pending.discard(16 + IRQ[name])

    def press(self, row, col):
        self.keys.add((row, col))
        self._matrix_changed()

    def release(self, row, col):
        self.keys.discard((row, col))
        self._matrix_changed()

    # external SPI Flash on SPI1, LED driver on SPI0

    def _chip_select(self, page, old, new):
        if page != 0x400B0 or not (old ^ new) & 8:
            return
        cmd, self.spi_cmd = self.spi_cmd, []
        if not new & 8 or not cmd:
            return
        if self.spi_down:  # only release from power down is accepted
            if cmd[0] == 0xAB:
                self.spi_down = False
            else:
                self.violations["SPI Flash", "powered down", hex(cmd[0]), ""] += 1
            return
        op, addr = cmd[0], int.from_bytes(bytes(cmd[1:4]), "big") & 0x3FFFF
        if op == 0x06:
            self.spi_wel = True
        elif op == 0xB9:
            self.spi_down = True
        elif op in (0x02, 0x20) and self.spi_wel:
            self.spi_wel = False
            if op == 0x20:
                self.spi[addr & ~0xFFF:(addr & ~0xFFF) + 0x1000] = b"\xff" * 0x1000
            for n, byte in enumerate(cmd[4:] if op == 0x02 else ()):  # wraps inside a page
                self.spi[addr & ~0xFF | addr + n & 0xFF] &= byte
        elif op in (0x02, 0x20):
            self.violations["SPI Flash", "write without enable", hex(op), hex(addr)] += 1

    def _spi_flash(self, byte):
        cmd = self.spi_cmd
        cmd.append(byte)
        skip = {0x03: 5, 0x0B: 6}.get(cmd[0])
        if skip and len(cmd) >= skip:
            return self.spi[(int.from_bytes(bytes(cmd[1:4]), "big") + len(cmd) - skip) & 0x3FFFF]
        if cmd[0] == 0x05:
            return 2 if self.spi_wel else 0
        if cmd[0] == 0x9F and len(cmd) > 1:
            return (0xEF, 0x30, 0x12)[min(len(cmd) - 2, 2)]
        return 0xFF

    # PDMA

    def _pdma_write(self, addr, reg, value):
        base = 0x40090000
        if reg == 0x128:
            for ch in range(6):  # clearing the global flag clears the whole group
                if value >> 5 * ch & 1:
                    value |= 0x1F << 5 * ch
            self.regs[base + 0x120] &= ~value
            return
        old = self.regs[addr]
        self.regs[addr] = value
        if reg < 0x90 and reg % 0x18 == 0 and value & 1:
            ch = reg // 0x18
            count = self.regs[base + ch * 0x18 + 0x10] >> 16
            source = self.regs[base + ch * 0x18 + 4]
            if not old & 1 or True:
                self._pdma_start(ch, source, count)

    def _pdma_start(self, ch, source, count):
        data = bytes(self.uc.mem_read(source, count)) if count else b""
        cycles = {1: 8 * 8, 3: HCLK * 10 // 115200}.get(ch, 16) * max(1, count)
        if ch == 1:
            # SPI0 shift register stays BUSY slightly past PDMA completion (~1 byte)
            self.spi0_busy_until = max(self.spi0_busy_until, self.now + cycles + 64)
        elif ch == 3:
            cycles += self.pdma3_stall_cycles
            # Real USART1 TSR shifts the final byte (~87 us) AFTER PDMA TC clears!
            self.uart_tx_done_until = max(self.uart_tx_done_until, self.now + cycles + (HCLK * 10 // 115200))

        def done():
            base = 0x40090000
            self.regs[base + ch * 0x18] &= ~1
            self.regs[base + 0x120] |= 0b01001 << 5 * ch
            (self.led_frames if ch == 1 else self.uart_tx).append((self.now, data))
            if self.regs[base + 0x130] >> 5 * ch & 0b01001:
                self.irq("PDMA0_1" if ch < 2 else "PDMA2_5")
            if ch == 3:
                self._ble_receive(data)
        self.at(cycles, done)

    # USART1 to the BLE controller

    def _uart_status(self):
        level = self.regs[0x40040008] >> 6 & 3
        trigger = (1, 2, 4, 6)[level]  # HT32F52352 real 8-entry USART1 RX FIFO thresholds
        txc = 0x100 if self.now >= self.uart_tx_done_until else 0
        status = txc | 0x80 | (0x20 if len(self.ble_rx) >= trigger else 0)
        return status | (0x40 if self.ble_rx and self.now >= self.rx_idle else 0)

    rx_idle = rtc_origin = 0

    def _uart_irq(self):
        status, enable = self._uart_status(), self.regs[0x4004000C]
        if status & 0x20 and enable & 1 or status & 0x40 and enable & 0x100:
            self.irq("USART1")

    def ble_send(self, data):
        """Hold the wake line, then send bytes at 115200 baud, like the BLE controller."""
        def wake(level):
            self.ble_wake = level
            self._matrix_changed()
        wake(0)
        self.at(3 * MS, lambda: self._ble_bytes(data))
        self.at(4 * MS + len(data) * 10 * HCLK // 115200, lambda: wake(1))

    def _ble_bytes(self, data):
        bit = HCLK // 115200
        for i, byte in enumerate(data):
            def arrive(b=byte):
                self.ble_rx.append(b)
                self.rx_idle = self.now + 40 * bit
                self._uart_irq()
            self.at((i + 1) * 10 * bit, arrive)
        self.at((len(data) + 6) * 10 * bit, self._uart_irq)

    def _ble_receive(self, data):
        """Acknowledge command 0x11/1, the sleep request, like the controller does."""
        if self.ble_auto and len(data) >= 10 and data[2] == 0x53 and data[8:10] == b"\x11\x01":
            self.at(MS, lambda: self._ble_bytes(bytes.fromhex("7b1235000200017d9101")))

    # I2C1 to the LIS2DH accelerometer. Status words as the stock handler
    # at 0xB2D2 decodes them: TXNRX, MASTER, BUSBUSY, TXDE or RXDNE, ADRS.

    def _i2c_event(self, status):
        def event():
            self.regs[0x4004900C] = status
            if self.regs[0x40049004]:
                self.irq("I2C1")
        self.at(90 * 48, event)

    def _i2c_write(self, reg, value):
        if reg == 0x1C:  # target address, bit 10 = read
            self.regs[0x4004900C] = 0x080000
            self.imu_phase = 0
            self._i2c_event(0x180004 if value >> 10 & 1 else 0x3A0004)
        elif reg == 0x18:
            self.regs[0x4004900C] = 0x380000
            if self.imu_phase == 0:
                self.imu_reg = value & 0x7F
            else:
                self.imu[self.imu_reg] = value & 0xFF
            self.imu_phase += 1
            self._i2c_event(0x3A0000)
        elif reg == 0 and value & 2:  # STOP
            def stopped():
                self.regs[0x40049000] &= ~2
                self.regs[0x4004900C] = 0
            self.at(10 * 48, stopped)

    # timers

    def _bftm_count(self, page):
        base = page << 12
        if not self.regs[base] & 1 << 2:
            return self.regs[base + 8]
        return (self.now - self._bftm_origin[page]) & 0xFFFFFFFF

    _bftm_origin = None

    def _bftm_write(self, page, reg, value, old):
        base = page << 12
        if self._bftm_origin is None:
            self._bftm_origin = {}
        if reg == 4:  # SR, write 0 clears
            return
        if reg == 8:
            self._bftm_origin[page] = self.now - value
        if reg == 0 and value >> 2 & 1 and not old >> 2 & 1:
            self._bftm_origin[page] = self.now - self.regs[base + 8]
        generation = self.regs["bftm", page] = self.regs["bftm", page] + 1
        if self.regs[base] >> 2 & 1:
            wait = (self.regs[base + 12] - self._bftm_count(page)) & 0xFFFFFFFF

            def match():
                if self.regs["bftm", page] != generation:
                    return
                self.regs[base + 4] |= 1
                one_shot = self.regs[base] & 2
                if one_shot:
                    self.regs[base] &= ~4
                else:
                    self._bftm_origin[page] = self.now
                    self._bftm_write(page, 0, self.regs[base], self.regs[base])
                if self.regs[base] & 1:
                    self.irq("BFTM0" if page == 0x40076 else "BFTM1")
            self.at(wait or 1, match)

    def _timer_write(self, page, reg, value, old):
        """SCTM and GPTM as a plain up counter with an update event."""
        base = page << 12
        name = PERIPHERALS[page][0]
        if reg == 0x7C:  # INTSR, write 0 clears
            self.regs[base + 0x7C] = old & value
            return
        if reg == 0x10:  # CTR.TME
            generation = self.regs["tm", page] = self.regs["tm", page] + 1
            if value & 1:
                period = (self.regs[base + 0x84] + 1) * (self.regs[base + 0x88] + 1)

                def update():
                    if self.regs["tm", page] != generation:
                        return
                    _, clk_reg, clk_bit = PERIPHERALS[page]
                    if not (self.regs[0x40088000 + clk_reg] >> clk_bit & 1):
                        return  # clock-gated timer does not advance or fire
                    self.regs[base + 0x7C] |= 1 << 8
                    if self.regs[base + 0x74] >> 8 & 1:
                        self.irq(name)
                    self.at(period, update)
                self.at(period, update)

    def _adc_done(self):
        self.regs[0x40010000 + 0x88] |= 1
        self.irq("ADC")

    # USB device controller (lightweight model for enumeration, hot-plug & HID IN)

    def _usb_write(self, addr, reg, value, old):
        base = 0x400A8000
        if reg == 0x08:  # USB_ISR (W1C)
            self.regs[addr] = old & ~value
            return
        if reg >= 0x14 and (reg - 0x14) % 0x14 == 0x08:  # EPnISR (W1C)
            self.regs[addr] = old & ~value
            return
        self.regs[addr] = value
        if reg == 0x00 and not (value & 0x0C) and not (value & 0x1000) and (old == 0 or (old & 0x04)):  # power-up from reset/PDWN (not 0xB942 Suspend->Resume)
            # Hardware sets USB reset/SOF flag (bit 2) so 0xB8D4 completes cleanly
            self.regs[base + 0x08] |= 4
        elif reg >= 0x14 and (reg - 0x14) % 0x14 == 0 and value & 2:  # EPnCSR.DTX
            ep = (reg - 0x14) // 0x14
            ep_base = base + 0x14 + ep * 0x14
            ier_addr, isr_addr, tcr_addr, cfgr_addr = ep_base + 0x04, ep_base + 0x08, ep_base + 0x0C, ep_base + 0x10
            count = self.regs[tcr_addr] & 0x1FF
            buf_off = self.regs[cfgr_addr] & 0x3FF
            data = bytes(self.usb_sram[buf_off:buf_off + count])
            def sent():
                self.regs[tcr_addr] = 0
                self.usb_tx.append((self.now, ep, data))
                # Fire real HT32 EPn IN completion interrupt (IDTXIF=bit 1, EPnIF=bit 8+ep)!
                self.regs[isr_addr] |= 2
                self.regs[base + 0x08] |= 1 << (8 + ep)
                if (self.regs[ier_addr] & 2) and (self.regs[base + 0x04] & (1 << (8 + ep))):
                    self.irq("USB")
            self.at(MS, sent)

    def set_usb(self, connected):
        self.usb = connected
        self._matrix_changed()

    def set_ble(self, enabled):
        self.ble = enabled
        self._matrix_changed()

    # --- reports --------------------------------------------------------------

    def reset_stats(self):
        for c in (self.cycles, self.clock_time, self.sleep_bits, self.irq_count, self.thread_time, self.accesses):
            c.clear()
        self.wakeups = 0

    def summary(self):
        total = sum(self.cycles.values())
        clocks = Counter()
        for (state, names), t in self.clock_time.items():
            for n in names:
                clocks[n] += t
        return {
            "ms": total / MS,
            **{k: self.cycles[k] / total for k in ("run", "sleep", "deep")},
            "wakeups/s": self.wakeups * HCLK / total,
            "clocks": {n: round(t / total, 3) for n, t in sorted(clocks.items())},
        }


if __name__ == "__main__":
    import sys
    image = Path(sys.argv[1]) if len(sys.argv) > 1 else PATCHED
    kb = Keyboard(image)
    try:
        kb.run(2000)
    finally:
        print(kb.now / MS, "ms", hex(kb.pc), kb.summary())
        print("violations", dict(kb.violations))
