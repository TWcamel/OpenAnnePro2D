# /// script
# dependencies = ["unicorn==2.1.4"]
# ///
"""Behaviour and power tests on the whole keyboard simulator.

    uv run tools/verify_system.py                 run every test
    uv run tools/verify_system.py --report        only print the comparison
    uv run tools/verify_system.py --baseline X    compare with another image

Expected typing behaviour comes from the stock 3.08 firmware, executed with
the same key events.
"""
import argparse
import random
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import ap2d_studio as studio  # noqa: E402
from system_sim import MS, PATCHED, STOCK, Keyboard  # noqa: E402

LETTERS = [i for i, kc in enumerate(studio.FACTORY_LAYERS[0]) if 0xF004 <= kc <= 0xF038]
ALWAYS_ON = {"AFIO", "EXTI", "USART1", "GPIOA", "GPIOB", "GPIOC", "GPIOD"}
SPACE = 56


class Device(studio.AnnePro2DDevice):
    """Studio's own protocol code, connected through the simulated BLE UART."""

    def __init__(self, keyboard):
        self.kb, self.version, self.sync_id, self.fd, self.mod_version = keyboard, 0x12, 1, None, None

    def transact(self, cmd, subcmd, payload=b"", prefix=b"", timeout=2.0, wait_reply=True, version=None,
                 reply_each_frame=False):
        kb, reply, packet = self.kb, b"", None
        frames = studio.build_liana_frames(cmd, subcmd, payload, prefix, dst=3, src=2)
        for i, frame in enumerate(frames):
            seen = len(kb.uart_tx)
            kb.ble_send(frame[:8 + int.from_bytes(frame[4:6], "little")])
            if not wait_reply or not (reply_each_frame or i == len(frames) - 1):
                kb.run(15)
                continue
            reply, done = b"", False
            while not done:
                if not kb.run(until=lambda k: len(k.uart_tx) > seen, limit_ms=timeout * 1000):
                    raise TimeoutError(f"no reply to {cmd:#x}/{subcmd:#x}")
                for _, data in kb.uart_tx[seen:]:
                    packet = studio.parse_liana_packet(data)
                    if packet and packet["dst"] == 2 and packet["subcmd"] == subcmd:
                        reply, done = reply + packet["payload"], packet["is_last"]
                seen = len(kb.uart_tx)
        return reply, packet


def flash_image():
    """External Flash with the curated light list."""
    image = bytearray(b"\xff" * 0x12000)
    lights = studio.build_light_playlist_blob(studio.RGB_EFFECTS)
    image[0x10000:0x10000 + len(lights)] = lights
    return bytes(image)


def reports(kb, since=0):
    return [(t, d[10:18]) for t, d in kb.uart_tx[since:] if len(d) == 18 and d[8:10] == b"\x10\x04"]


def boot(image, rgb=False, keys=None):
    """Start the keyboard. keys changes single keys: {(layer, index): code}."""
    kb = Keyboard(image, spi_flash=flash_image())
    kb.run(400)
    if keys:
        device = Device(kb)
        layers = {layer: device.read_layer(layer) for layer, _ in keys}
        for (layer, index), code in keys.items():
            layers[layer][index] = code
        device.write_layers_and_commit(layers)
        kb.run(300)
    if rgb:
        effect = next(fx for fx in studio.RGB_EFFECTS if fx["id"] == rgb)
        Device(kb).preview_light(effect["id"], effect["palette"])
        kb.run(100)
    elif kb.byte(0x20002734):  # the light list turns RGB on at the first boot
        Device(kb).light_toggle()
        kb.run(100)
    return kb


def check_clean(kb, what):
    assert not kb.violations, (what, kb.violations.most_common(3))


def typing_script(rng, strokes, overlap=5):
    """(time ms, press, key) with realistic rollover. Keys settle 30 ms or more."""
    events, free, now = [], {k: 0 for k in LETTERS}, 5.0
    down = []
    for _ in range(strokes):
        now += rng.choice((3, 8, 20, 45, 90)) * (0.7 + rng.random())
        down = [t for t in down if t > now]
        key = rng.choice([k for k in LETTERS if free[k] < now])
        if len(down) < overlap:
            up = now + rng.uniform(32, 120)
            events += [(now, True, key), (up, False, key)]
            free[key] = up + 45
            down.append(up)
    events.sort()
    # Two events closer than 2 ms could be seen by one scan, in either order.
    spaced, last = [], -9.0
    for t, press, key in events:
        last = max(t, last + 2.0)
        spaced.append((last, press, key))
    return spaced


def play(kb, events):
    start, seen = kb.now, len(kb.uart_tx)
    for t, press, key in events:
        kb.run(max(0, start + t * MS - kb.now) / MS)
        (kb.press if press else kb.release)(*studio.KEY_MATRIX_POS[key])
    kb.run(150)
    return [r for _, r in reports(kb, seen)]


def _extract_key_edges(reps):
    """Extract ordered (press_seq, release_seq, per_key_edges) from 8-byte HID reports."""
    prev, presses, releases = set(), [], []
    for r in reps:
        cur = {b for b in r[2:8] if b}
        for k in sorted(cur - prev):
            presses.append(k)
        for k in sorted(prev - cur):
            releases.append(k)
        prev = cur
    return presses, releases, prev


def test_typing_matches_stock(image):
    total = 0
    for seed in range(4):
        events = typing_script(random.Random(seed), 40)
        want, got = (play(boot(fw, rgb=seed % 2), events) for fw in (STOCK, image))
        # Press order, release order, total edge count, and all-released final state MUST match stock 3.08 100%!
        # (Under asym_eager_defer_pk, a release followed within <5 ms by another key's press shifts that release
        # by +5 ms while delivering the new press eagerly at 0 ms; simultaneous edges on different keys pack cleanly.)
        w_p, w_r, w_end = _extract_key_edges(want)
        g_p, g_r, g_end = _extract_key_edges(got)
        assert w_p == g_p and w_r == g_r and w_end == set() and g_end == set(), (seed, w_p[:8], g_p[:8])
        assert len(g_p) + len(g_r) == len(events)
        total += len(g_p) + len(g_r)
    return f"{total} key edges: 100% press/release order identical to stock 3.08, up to 5 keys down"


def test_contact_bounce(image):
    rng, kb = random.Random(1), boot(image)
    for _ in range(60):
        key = studio.KEY_MATRIX_POS[rng.choice(LETTERS)]
        seen = len(kb.uart_tx)
        for final in (kb.press, kb.release):
            end = kb.now + rng.uniform(0.2, 5) * MS
            while kb.now < end:
                rng.choice((kb.press, kb.release))(*key)
                kb.run(rng.uniform(0.02, 0.9))
            final(*key)
            kb.run(rng.uniform(35, 60))
        got = [r for _, r in reports(kb, seen)]
        assert len(got) == 2 and any(got[0]) and not any(got[1]), [r.hex() for r in got]
    check_clean(kb, "bounce")
    return "60 presses with up to 5 ms of contact bounce, each exactly one press and one release"


def test_no_key_lost_around_sleep(image):
    """Sweep the press across the whole way into deep sleep."""
    kb, asleep, taps = boot(image), 0, 0
    delay = 20.0
    while delay < 150:
        kb.run(delay)
        asleep += kb.sleeping and bool(kb.scr() & 4)
        key, seen = studio.KEY_MATRIX_POS[LETTERS[taps % len(LETTERS)]], len(kb.uart_tx)
        hold = (4, 12, 40)[taps % 3]
        kb.press(*key)
        kb.run(hold)
        kb.release(*key)
        kb.run(until=lambda k: len(reports(k, seen)) >= 2, limit_ms=700)
        got = [r for _, r in reports(kb, seen)]
        assert len(got) == 2 and any(got[0]) and not any(got[1]), (delay, hold, [r.hex() for r in got])
        delay += 0.41
        taps += 1
    assert 0 < asleep < taps
    check_clean(kb, "sleep sweep")
    return f"{taps} taps of 4, 12 and 40 ms from 20 to 150 ms after the last key, {asleep} of them in deep sleep"


def test_settings_and_keymap_over_ble(image):
    kb = boot(image)
    device = Device(kb)
    assert device.write_ble_sleep_secs(37) == 37
    keys = {layer: device.read_layer(layer) for layer in (0, 10)}
    keys[0][LETTERS[0]], keys[10][5] = 0xF01D, 0xF004
    device.write_layers_and_commit(keys)
    kb.run(600)
    assert struct.unpack_from("<H", kb.spi, 11)[0] == 37
    again = Keyboard(image, spi_flash=bytes(kb.spi))
    again.run(400)
    device = Device(again)
    assert device.read_ble_sleep_secs() == 37
    assert device.read_layer(0) == keys[0] and device.read_layer(10) == keys[10]
    for k in (kb, again):
        check_clean(k, "config")
    return "sleep time and two layers written through the real Flash driver, intact after a cold boot"


def test_tap_and_macro_timers(image):
    kb = boot(image, keys={(0, SPACE): 0xA0C2, (3, SPACE): 0xF02C})  # hold = FN2, tap = Space
    device, results = Device(kb), []
    device.write_macros([{"name": "abc", "steps": [
        {"op": "down", "code": 0xF004}, {"op": "delay", "ms": 25}, {"op": "up", "code": 0xF004},
        {"op": "delay", "ms": 40}, {"op": "down", "code": 0xF005}, {"op": "delay", "ms": 5},
        {"op": "up", "code": 0xF005}]}], [{"layer": 0, "key_index": 13, "macro_id": 0}])
    kb.run(300)
    for _ in range(3):
        for key, hold in ((SPACE, 40), (13, 30)):
            seen = len(kb.uart_tx)
            kb.press(*studio.KEY_MATRIX_POS[key])
            kb.run(hold)
            kb.release(*studio.KEY_MATRIX_POS[key])
            kb.run(700)  # far enough for the timers to be switched off again
            results.append([(t, r[2]) for t, r in reports(kb, seen)])
    for tap, macro in zip(results[::2], results[1::2]):
        assert [k for _, k in tap] == [0x2C, 0], tap
        assert 10 <= (tap[1][0] - tap[0][0]) / MS <= 15, "TAP pulse length"
        assert [k for _, k in macro] == [4, 0, 5, 0], macro
        gaps = [(b[0] - a[0]) / MS for a, b in zip(macro, macro[1:])]
        assert all(abs(gap - want) < 3 for gap, want in zip(gaps, (25, 40, 5))), gaps
    check_clean(kb, "timers")
    return "TAP pulse and macro delays keep their length with the timer clocks off in between"


def test_gamepad_sensor(image):
    kb = boot(image, keys={(0, 13): 0xA002})
    toggle = studio.KEY_MATRIX_POS[13]

    def tap(pos):
        kb.press(*pos)
        kb.run(40)
        kb.release(*pos)
    idle = kb.accesses["I2C1"]
    kb.run(300)
    assert kb.accesses["I2C1"] == idle and kb.imu[0x20] >> 4 == 0, "sensor must be powered down"
    for _ in range(3):
        before = kb.accesses["I2C1"]
        tap(toggle)
        kb.run(300)
        assert kb.accesses["I2C1"] - before > 300 and kb.imu[0x20] >> 4, "sensor must be polled"
        kb.imu[0x29] = random.Random(3).randrange(256)
        tap(toggle)
        kb.run(300)
        assert kb.imu[0x20] >> 4 == 0
        seen = len(kb.uart_tx)
        tap(studio.KEY_MATRIX_POS[LETTERS[3]])
        kb.run(60)
        assert len(reports(kb, seen)) == 2, "typing after gamepad mode"
    assert "I2C1" not in kb._clocks()
    check_clean(kb, "gamepad")
    return "accelerometer runs only in gamepad mode, its bus clock follows"


def test_lighting(image):
    for effect in (1, 20, 25, 6):
        kb = boot(image, rgb=effect)
        kb.led_frames.clear()
        kb.run(1000)
        assert all(len(d) == 218 and d[0] == 0xA2 for _, d in kb.led_frames)
        count = len(kb.led_frames)
        assert count <= 2 if effect == 1 else 24 <= count <= 51, (effect, count)
        for key in LETTERS[:6]:
            kb.press(*studio.KEY_MATRIX_POS[key])
            kb.run(50)
            kb.release(*studio.KEY_MATRIX_POS[key])
            kb.run(40)
        check_clean(kb, f"effect {effect}")
    return "static and animated effects reach the LED driver at the same rate with its clock off in between"


def test_light_timeout(image):
    kb = boot(image, rgb=1)
    Device(kb).write_ble_sleep_secs(10)
    kb.press(2, 1)
    kb.run(50)
    kb.release(2, 1)
    start = kb.now
    assert kb.run(until=lambda k: k.sleeping and bool(k.scr() & 4), limit_ms=12_000)
    took = (kb.now - start) / MS
    assert 9_900 < took < 10_300, took
    assert not kb._out("B", 13), "LED supply must be off"
    seen = len(kb.uart_tx)
    kb.press(2, 3)
    kb.run(40)
    kb.release(2, 3)
    kb.run(60)
    assert len(reports(kb, seen)) == 2 and kb._out("B", 13), "wake"
    check_clean(kb, "timeout")
    return f"lights on, 10 s timeout: deep sleep after {took / 1000:.2f} s, key and lights back on wake"


def measure(image):
    """Share of time in each state, clocks that stay on, and latency."""
    out, rng = {}, random.Random(7)

    def sample(name, kb):
        summary = kb.summary()
        awake = summary["run"] + summary["sleep"]
        on = {n: t / awake for n, t in summary["clocks"].items()} if awake else {}
        out[name] = dict(summary, on=on)

    kb = boot(image)
    kb.press(2, 1)
    kb.run(20)
    kb.reset_stats()
    kb.run(300)
    sample("one key held", kb)
    kb.release(2, 1)
    kb.run(300)
    kb.reset_stats()
    for i in range(20):
        pos = studio.KEY_MATRIX_POS[LETTERS[i * 5 % len(LETTERS)]]
        kb.press(*pos)
        kb.run(60)
        kb.release(*pos)
        kb.run(40)
    sample("typing, 10 keys/s", kb)
    kb = boot(image, rgb=1)
    kb.reset_stats()
    kb.run(1000)
    sample("static light, idle", kb)

    def latency(held, count=40):
        kb, presses, releases = boot(image), [], []
        for pos in held:
            kb.press(*pos)
        for _ in range(count):
            kb.run(rng.uniform(60, 80) if held else rng.uniform(150, 170))
            pos = studio.KEY_MATRIX_POS[rng.choice([k for k in LETTERS if studio.KEY_MATRIX_POS[k] not in held])]
            for act, bucket in ((kb.press, presses), (kb.release, releases)):
                seen, start = len(kb.uart_tx), kb.now
                act(*pos)
                kb.run(until=lambda k: reports(k, seen), limit_ms=100)
                end, _ = reports(kb, seen)[0]
                bucket.append((end - start) / MS - 18 * 10 / 115.2)  # until the first UART bit
                kb.run(rng.uniform(32, 40))
        return presses, releases
    out["latency at rest (press)"], out["latency at rest (release)"] = latency([])
    out["latency held (press)"], out["latency held (release)"] = latency([(2, 1)])
    return out


def milliamps(sample):
    """MCU supply current at 3.3 V from the typical values of the data sheet.

    48 MHz: run 20 or 10.1 mA, sleep 12 or 2 mA, with all or no peripheral
    clocks. Deep sleep 1 is 34 uA. Clocks count with equal weight, which is
    an assumption: Holtek does not publish a figure per peripheral.
    """
    share = sum(sample["on"].values()) / 30
    return (sample["run"] * (10.1 + 9.9 * share) + sample["sleep"] * (2 + 10 * share) + sample["deep"] * 0.034)


def report(images):
    rows = {name: measure(image) for name, image in images.items()}
    names = list(rows)
    print(f"{'':34}" + "".join(f"{n:>14}" for n in names))
    for key in rows[names[0]]:
        if key.startswith("latency"):
            for label, pick in (("average", lambda v: sum(v) / len(v)), ("worst", max)):
                print(f"{key + ', ' + label + ' ms':34}" + "".join(f"{pick(rows[n][key]):14.2f}" for n in names))
            continue
        for label, pick in (
            ("CPU running", lambda s: f"{s['run']:.2%}"),
            ("peripheral clocks on", lambda s: f"{sum(s['on'].values()):.1f}"),
            ("estimated MCU mA", lambda s: f"{milliamps(s):.1f}"),
        ):
            print(f"{key + ', ' + label:34}" + "".join(f"{pick(rows[n][key]):>14}" for n in names))
    return rows


def test_usb_wired_and_hotplug(image):
    """USB wired boot (0xF170 osDelay), 4 kHz USB scan, and USB <-> BLE hot-swap."""
    kb = Keyboard(image, ble=False, usb=True, spi_flash=flash_image())
    kb.run(700)  # covers the 500 ms USB re-enum delay (now osDelay, not busy-wait!)
    assert kb.summary()["run"] < 0.15, f"USB boot spun CPU: {kb.summary()}"
    kb.reset_stats()
    kb.run(200)
    assert kb.summary()["run"] < 0.05, kb.summary()  # includes boot RGB effect at 25 fps
    assert (kb.regs[0x40088024] & 0x465) == 0x465, hex(kb.regs[0x40088024])
    # Key held in USB wired mode -> SCTM0 runs at 4 kHz (CRR == 11999)
    kb.press(*studio.KEY_MATRIX_POS[LETTERS[0]])
    kb.run(60)
    assert kb.regs[0x40034088] == 11999, f"USB mode SCTM0 CRR expected 11999, got {kb.regs[0x40034088]}"
    kb.release(*studio.KEY_MATRIX_POS[LETTERS[0]])
    kb.run(80)
    # Hot-unplug USB and enable BLE -> USB PHY PDWN/LPMODE + USBEN=0 + 2 kHz BLE scan!
    kb.set_ble(True)
    kb.set_usb(False)
    kb.run(250)
    assert (kb.regs[0x40088024] & 0x400) == 0, "USBEN not gated OFF after hot-unplug"
    assert (kb.regs[0x400A8000] & 0x0C) == 0x0C, "USB PHY not in PDWN|LPMODE after hot-unplug"
    seen = len(kb.uart_tx)
    kb.press(*studio.KEY_MATRIX_POS[LETTERS[2]])
    kb.run(50)
    assert kb.regs[0x40034088] == 23999, f"BLE mode SCTM0 CRR expected 23999, got {kb.regs[0x40034088]}"
    kb.release(*studio.KEY_MATRIX_POS[LETTERS[2]])
    kb.run(60)
    assert len(reports(kb, seen)) == 2, "BLE typing failed after USB hot-unplug"
    # Hot-plug USB back -> restores USBEN|0x65 and clears PDWN|LPMODE with zero clock violations
    kb.set_usb(True)
    kb.run(650)
    assert (kb.regs[0x40088024] & 0x465) == 0x465, "USB clocks not restored after hot-plug"
    assert (kb.regs[0x400A8000] & 0x0C) == 0, "USB PHY still powered down after hot-plug"
    check_clean(kb, "usb_hotplug")
    return "USB wired boot WFIs during 500 ms enum, 4 kHz USB / 2 kHz BLE scan & clean USB<->BLE hot-swap"


def test_dual_role_bt_and_gamepad_stress(image):
    """Dual-role rollover vs 200 ms hold, BT 3 s pairing hold, and rapid Gamepad I2C1 stress."""
    kb = boot(image, keys={(0, SPACE): 0xA0C2, (3, SPACE): 0xF02C, (0, 13): 0xA002})
    Device(kb).write_tap_timeout_ms(200)
    kb.run(100)
    # 1) Rapid Spacebar rollover (Space down -> W down -> Space up -> W up @ 50 ms): ZERO FN2 misfire!
    w_pos = studio.KEY_MATRIX_POS[16]  # 'W' = HID 0x1A
    sp_pos = studio.KEY_MATRIX_POS[SPACE]
    seen = len(kb.uart_tx)
    kb.press(*sp_pos); kb.run(25)
    kb.press(*w_pos); kb.run(25)
    kb.release(*sp_pos); kb.run(25)
    kb.release(*w_pos); kb.run(80)
    seq = [r[2] for _, r in reports(kb, seen)]
    assert 0x2C in seq and 0x1A in seq and kb.byte(0x200026FA) == 0, f"Rollover misfired: {seq}"
    # 2) Intentional Space hold past 200 ms -> promotes to Layer 2 via needs_tick!
    kb.press(*sp_pos)
    kb.run(180)
    assert kb.byte(0x200026FA) == 0, "Promoted too early before 200 ms tap timeout"
    kb.run(50)
    assert kb.byte(0x200026FA) == 2, f"Failed to promote to FN2 Layer 2 at 230 ms: layer={kb.byte(0x200026FA)}"
    # 3) Hold FN2 + '1' (BT1) for 3.2 s -> emits BLE pairing command frame (cmd 0x40 / subcmd 0x01 or 0x17)!
    k1_pos = studio.KEY_MATRIX_POS[1]
    seen = len(kb.uart_tx)
    kb.press(*k1_pos)
    kb.run(3200)
    kb.release(*k1_pos)
    kb.release(*sp_pos)
    kb.run(100)
    bt_frames = [d.hex() for _, d in kb.uart_tx[seen:] if d[8] == 0x40]
    assert bt_frames, f"BT pairing hold did not fire after 3.2 s: {[d.hex() for _, d in kb.uart_tx[seen:]]}"
    # 4) Rapid Gamepad toggle stress across staggered sub-ms I2C1 phases: zero I2C1 deadlock!
    toggle = studio.KEY_MATRIX_POS[13]
    for delay_ms in (11.3, 14.7, 17.1, 22.4, 31.8):
        kb.press(*toggle); kb.run(35); kb.release(*toggle)
        kb.run(delay_ms)
        kb.press(*toggle); kb.run(35); kb.release(*toggle)
        kb.run(80)
        assert kb.imu[0x20] >> 4 == 0, f"IMU stayed awake after toggle at {delay_ms} ms"
    assert "I2C1" not in kb._clocks()
    # 5) Liana cmd 0x81/0x02 (RTC read) AFTER idle gated BKPREN=0 -> zero clock violation!
    assert "RTC/PWRCU" not in kb._clocks()
    rtc_reply, _ = Device(kb).transact(0x81, 0x02, b"")
    assert len(rtc_reply) == 4, f"Unexpected RTC reply: {rtc_reply.hex()}"
    kb.run(40)
    assert "RTC/PWRCU" not in kb._clocks(), "BKPREN stayed on after idle"
    # 6) Liana cmd 0x50/0x05 (enable GamePad) & 0xD0/0x04 (XYZ read) with GamePad ON & OFF -> zero I2C1 race!
    dev = Device(kb)
    resp, _ = dev.transact(0x50, 0x05, b"\x01")
    assert resp == b"\x00"
    kb.run(50)
    assert kb.imu[0x20] >> 4 != 0, "cmd 0x50/05 failed to wake IMU via GamePad gate"
    xyz_on, _ = dev.transact(0xD0, 0x04, b"")
    assert len(xyz_on) == 6, f"cmd 0xD0/04 while ON failed: {xyz_on.hex()}"
    # Disable GamePad via 0xA002 key (0x00B136 in stock is enable-only) -> cleanly powers down IMU!
    kb.press(*toggle); kb.run(35); kb.release(*toggle)
    kb.run(80)
    assert kb.imu[0x20] >> 4 == 0, "Gamepad toggle OFF after cmd 0x50/05 left IMU awake"
    xyz_off, _ = dev.transact(0xD0, 0x04, b"")
    assert len(xyz_off) == 6, f"cmd 0xD0/04 while OFF failed: {xyz_off.hex()}"
    kb.run(40)
    assert kb.imu[0x20] >> 4 == 0 and "I2C1" not in kb._clocks()
    check_clean(kb, "dual_role_bt_gamepad_stress")
    return "rollover, 200 ms FN2 hold, 3.2 s BT pairing, RTC BKPREN & Gamepad/0x50 I2C1 all clean"


def test_ble_hid_priority_and_zero_loss(image):
    """Counterexample #1: Full BLE vendor ring + 600 ms PDMA CH3 stall NEVER drops Backspace UP,
    and HID reports preempt queued vendor frames to eliminate the 2.11 ms collision tail."""
    kb = boot(image, keys={(0, 27): 0xF02A})  # Backspace at user's physical (row=1 PC1, col=13 PD2)
    bs_pos = studio.KEY_MATRIX_POS[27]        # (1, 13)
    # 1) Stall PDMA CH3 for 600 ms while flooding vendor ringbuf & pressing/releasing Backspace + 5 other keys!
    seen = len(kb.uart_tx)
    kb.pdma3_stall_cycles = 600 * MS
    # Trigger a BLE status frame to occupy PDMA CH3, then fill vendor ringbuf with 12 vendor frames (216 B)
    kb.press(*bs_pos)
    kb.run(20)
    # Inject 12 fake 11-byte vendor frames into the 256-B UART1 ringbuf (0x20001610)
    rb_buf = kb.word(0x20001610)
    vendor_frame = bytes.fromhex("7b1053000300007d010203")
    blob = vendor_frame * 12
    kb.uc.mem_write(rb_buf, blob)
    kb.uc.mem_write(0x20001614, struct.pack("<HH", 0, len(blob)))
    # While PDMA CH3 is STILL stalled (exceeding old 500 ms drop ceiling!), tap 5 letters and release Backspace!
    for k in LETTERS[:5]:
        pos = studio.KEY_MATRIX_POS[k]
        kb.press(*pos); kb.run(25); kb.release(*pos); kb.run(25)
    kb.release(*bs_pos)
    kb.run(30)
    # Release PDMA CH3 stall and let Thread Uart drain EVERY pending HID + vendor frame!
    kb.pdma3_stall_cycles = 0
    kb.run(750)
    tx_after = kb.uart_tx[seen:]
    hid_indices = [i for i, (_, d) in enumerate(tx_after) if len(d) == 18 and d[8:10] == b"\x10\x04"]
    vnd_indices = [i for i, (_, d) in enumerate(tx_after) if d == vendor_frame]
    assert hid_indices and vnd_indices, (len(hid_indices), len(vnd_indices))
    # Every queued HID report MUST preempt the queued vendor frames!
    assert max(hid_indices) < min(vnd_indices), f"Vendor frame jumped ahead of HID: hid={hid_indices}, vnd={vnd_indices}"
    # Final HID report MUST be authoritative ALL-UP (ZERO stuck Backspace!)
    final_hid = tx_after[hid_indices[-1]][1][10:18]
    assert final_hid == bytes(8), f"Stuck key after 600 ms BLE UART stall: {final_hid.hex()}"
    # 2) Verify DeepSleep1 wake press latency is NOT polluted by queued vendor status frames (<0.7 ms)!
    kb.run(200)
    seen = len(kb.uart_tx)
    start = kb.now
    kb.press(*bs_pos)
    assert kb.run(until=lambda k: reports(k, seen), limit_ms=100)
    end, rep = reports(kb, seen)[0]
    lat_ms = (end - start) / MS - 18 * 10 / 115.2
    assert rep[2] == 0x2A and lat_ms < 0.7, f"Backspace wake latency regressed: {lat_ms:.2f} ms"
    kb.release(*bs_pos); kb.run(100)
    check_clean(kb, "ble_hid_zero_loss")
    return f"600 ms BLE stall + full vendor ring: ALL-UP delivered ahead of {len(vnd_indices)} vendor frames, wake={lat_ms:.2f} ms"


def test_chatter_immunity_and_analog_rc(image):
    """Counterexample #2 + Grok 4.7 Analog RC: immune to 61 us..4 ms false-open chatter,
    100% survival on 100 taps/s rapid taps, and clean on 2.5 us rise / 10 us fall RC."""
    # Part A: False-open chatter (61 us, 500 us, 1.5 ms, 3.0 ms, 4.0 ms) + 4.0 ms break-bounce on Backspace (1, 13)
    kb = boot(image, keys={(0, 27): 0xF02A})
    bs = studio.KEY_MATRIX_POS[27]
    seen = len(kb.uart_tx)
    kb.press(*bs)
    kb.run(25)
    for glitch_ms in (0.061, 0.5, 1.5, 3.0, 4.0):
        kb.release(*bs)
        kb.run(glitch_ms)
        kb.press(*bs)
        kb.run(20)
    kb.release(*bs)
    kb.run(1.5); kb.press(*bs); kb.run(1.0); kb.release(*bs)  # break-bounce
    kb.run(40)
    got = [r for _, r in reports(kb, seen)]
    assert len(got) == 2 and got[0][2] == 0x2A and got[1] == bytes(8), [r.hex() for r in got]
    # Part B: 100 taps/sec rapid double-taps (10 ms hold / 10 ms gap x 10) -> ALL 20 reports survive!
    seen = len(kb.uart_tx)
    for _ in range(10):
        kb.press(*bs); kb.run(10)
        kb.release(*bs); kb.run(10)
    kb.run(40)
    rapid = [r for _, r in reports(kb, seen)]
    assert len(rapid) == 20, f"Rapid 10 ms/10 ms Backspace taps dropped: got {len(rapid)}/20 reports"
    assert all(rapid[2 * i][2] == 0x2A and rapid[2 * i + 1] == bytes(8) for i in range(10))
    check_clean(kb, "chatter_rapid")
    # Part C: Real analog RC (2.5 us rise -> broke v7.0 @ 2.0 us; 10.0 us fall -> ghosted Tab on v6.1/v7.0!)
    rc_kb = Keyboard(image, spi_flash=flash_image(), row_rise_us=2.5, row_fall_us=10.0)
    rc_kb.run(400)
    if rc_kb.byte(0x20002734):
        Device(rc_kb).light_toggle(); rc_kb.run(100)
    seen = len(rc_kb.uart_tx)
    for _ in range(5):
        rc_kb.press(*bs); rc_kb.run(30)
        rc_kb.release(*bs); rc_kb.run(30)
    rc_kb.run(40)
    rc_reps = [r for _, r in reports(rc_kb, seen)]
    assert len(rc_reps) == 10, f"Analog RC (2.5 us rise / 10 us fall) dropped or ghosted keys: {[r.hex() for r in rc_reps]}"
    # Factory key 27 is 0xF031 (Backslash); ensure ZERO Tab (0x2B) ghosts!
    assert all(rc_reps[2 * i][2] == 0x31 and rc_reps[2 * i + 1] == bytes(8) for i in range(5)), [r.hex() for r in rc_reps]
    check_clean(rc_kb, "analog_rc")
    return "0.061..4.0 ms false-open chatter immune, 10/10 rapid 10 ms taps & 2.5 us rise / 10 us fall RC zero-ghost"


def test_usb_ep1_zero_drop_release(image):
    """Counterexample #3: Releasing Backspace 0.65 ms after pressing another key while USB EP1 IN
    is busy (1 ms frame) NEVER drops the Backspace-UP report."""
    kb = Keyboard(image, ble=False, usb=True, spi_flash=flash_image())
    kb.run(700)
    # Put USB device controller into CONFIGURED state (0xC9F8 == 6) with EP1 IN configured (max=64, buf=0x80)
    usbd_ctx = kb.word(0x200029E4)
    kb.uc.mem_write(usbd_ctx + 0x32, b"\x06")
    kb.regs[0x400A8004] |= (1 << 9)                  # USB_IER |= EP1IE
    kb.regs[0x400A8028 + 0x04] = 0x12                # EP1IER = IDTXIE | ODRXIE
    kb.regs[0x400A8028 + 0x10] = (64 << 10) | 0x80   # EP1CFGR: max_pkt=64, sram_off=0x80
    kb.enabled.add(29)                               # NVIC USB IRQ 29
    bs = studio.KEY_MATRIX_POS[27]   # (1, 13) -> 0x31
    ka = studio.KEY_MATRIX_POS[29]   # (2, 1)  -> 'A' 0x04
    kb.usb_tx.clear()
    # Press Backspace -> delivered immediately on EP1 IN
    kb.press(*bs); kb.run(25)
    assert any(ep == 1 and d[3] == 0x31 for _, ep, d in kb.usb_tx), kb.usb_tx
    # Release Backspace starts 5.00 ms defer-release; 4.35 ms later press 'A' so EP1 IN becomes BUSY
    # right at +4.35 ms, and Backspace-UP confirms 0.65 ms later INSIDE the 1.00 ms EP1 busy window!
    kb.usb_tx.clear()
    kb.release(*bs)
    kb.run(4.35)
    kb.press(*ka)
    kb.run(25)
    kb.release(*ka)
    kb.run(25)
    ep1_reports = [d for _, ep, d in kb.usb_tx if ep == 1]
    # Must contain the authoritative report where 0x31 is RELEASED (only 0x04 down) and final ALL-UP!
    assert any(0x04 in d[3:9] and 0x31 not in d[3:9] for d in ep1_reports), [d.hex() for d in ep1_reports]
    assert ep1_reports[-1][1:9] == bytes(8), f"USB EP1 stuck key: {ep1_reports[-1].hex()}"
    check_clean(kb, "usb_ep1_zero_drop")
    return f"USB EP1 IN 0.65 ms back-to-back release delivered via EP1 ISR ({len(ep1_reports)} reports, zero drop)"


def test_v80_concurrency_and_edge_hardening(image):
    """All 5 GPT-6.2 Sol adversarial counterexamples: FIFO overflow flush, runtime keymap save
    while holding Backspace, discharge abort during re-press, 14-col 17 us RC overload, and USB Suspend->Resume."""
    from patch_ap2d_11layers import KEY_FIFO_BUF, KEY_FIFO_HDR
    bs = studio.KEY_MATRIX_POS[27]  # (1, 13)
    # 1) FIFO overflow + resync flush -> zero stale KEY_DOWN
    kb1 = boot(image, keys={(0, 27): 0xF02A})
    s1 = len(kb1.uart_tx)
    kb1.press(*bs); kb1.run(25)
    kb1.uc.mem_write(KEY_FIFO_BUF, bytes([0x80 | (1 << 4) | 13] * 32))
    kb1.uc.mem_write(KEY_FIFO_HDR, bytes([1, 0, 0, 0]))
    kb1.release(*bs); kb1.run(60)
    assert kb1.byte(0x200019B4) == 0 and reports(kb1, s1)[-1][1] == bytes(8)
    check_clean(kb1, "fifo_overflow_flush")
    # 2) Runtime Layer 10 keymap save while holding Backspace -> zero stuck key
    kb2 = boot(image, keys={(0, 27): 0xF02A})
    d2 = Device(kb2); l10 = d2.read_layer(10); s2 = len(kb2.uart_tx)
    kb2.press(*bs); kb2.run(40)
    l10[29] = 0xF005; d2.write_layers_and_commit({10: l10}); kb2.run(45)
    kb2.release(*bs); kb2.run(100)
    assert kb2.byte(0x200019B4) == 0 and reports(kb2, s2)[-1][1] == bytes(8)
    check_clean(kb2, "keymap_save_held")
    # 3) Discharge abort during open->re-press -> zero false release
    class _StuckRowKB(Keyboard):
        stuck = False
        def _inputs(self, port):
            out = super()._inputs(port)
            return (out | 4) if (self.stuck and port == "C") else out
    kb3 = _StuckRowKB(image, spi_flash=flash_image())
    kb3.run(510)
    s3 = len(kb3.uart_tx)
    kb3.press(*bs); kb3.run(28); kb3.release(*bs); kb3.run(3.5); kb3.press(*bs)
    kb3.stuck = True; kb3.run(2.0); kb3.stuck = False; kb3.run(40)
    assert len(reports(kb3, s3)) == 1
    kb3.release(*bs); kb3.run(30)
    assert len(reports(kb3, s3)) == 2 and reports(kb3, s3)[1][1] == bytes(8)
    check_clean(kb3, "discharge_abort_skip")
    # 4) 14-column mashed + 17 us fall RC @ USB 4 kHz -> zero ISR livelock, BS UP delivered while chord held
    kb4 = Keyboard(image, ble=False, usb=True, spi_flash=flash_image(), row_rise_us=2.5, row_fall_us=17.0)
    kb4.run(700)
    u4 = kb4.word(0x200029E4)
    kb4.uc.mem_write(u4 + 0x32, b"\x06")
    kb4.regs[0x400A8004] |= (1 << 9); kb4.regs[0x400A8028 + 0x04] = 0x12
    kb4.regs[0x400A8028 + 0x10] = (64 << 10) | 0x80; kb4.enabled.add(29)
    kb4.press(*bs); kb4.run(23)
    chord = [next((r, c) for r, c in studio.KEY_MATRIX_POS if c == i and (r, c) != bs) for i in range(14)]
    for key in chord: kb4.press(*key)
    kb4.run(25); kb4.release(*bs); kb4.run(120)
    assert 0x31 not in [d for _, ep, d in kb4.usb_tx if ep == 1][-1][3:9]
    for key in chord: kb4.release(*key)
    kb4.run(40)
    assert [d for _, ep, d in kb4.usb_tx if ep == 1][-1][1:9] == bytes(8)
    check_clean(kb4, "14col_17us_livelock")
    # 5) USB Suspend key-up + all 7 exact single-instruction (stop_pc + emu_stop) Resume/Reset races!
    from unicorn import UC_HOOK_CODE
    from unicorn.arm_const import UC_ARM_REG_PRIMASK
    from patch_ap2d_11layers import USB_EP1_HDR, build_patch_code
    _, patch_labels = build_patch_code()
    uhs_atomic_pc = patch_labels["uhs_atomic"]
    for stop_pc, isr_bit, want_state, want_up in (
        (None,                8, 6, True),   # normal Suspend -> Resume
        (0x00009200,          8, 6, True),   # Resume IRQ right before BL patch_usb_hid_send (emu_stop)
        (uhs_atomic_pc,       8, 6, True),   # Resume IRQ inside patch_usb_hid_send before cpsid (emu_stop)
        (uhs_atomic_pc + 6,   8, 6, True),   # Resume IRQ inside cpsid critical section (pends until msr)
        (0x00009200,          4, 4, False),  # Bus Reset IRQ right before BL patch_usb_hid_send (emu_stop)
        (uhs_atomic_pc,       4, 4, False),  # Bus Reset IRQ inside patch_usb_hid_send before cpsid (emu_stop)
        (uhs_atomic_pc + 6,   4, 4, False),  # Bus Reset IRQ inside cpsid critical section (pends until msr)
    ):
        kb5 = Keyboard(image, ble=False, usb=True, spi_flash=flash_image())
        kb5.run(700)
        u5 = kb5.word(0x200029E4)
        kb5.uc.mem_write(u5 + 0x32, b"\x06"); kb5.regs[0x400A8008] = 0
        kb5.regs[0x400A8004] |= (1 << 9) | 0x0C; kb5.regs[0x400A8028 + 0x04] = 0x12
        kb5.regs[0x400A8028 + 0x10] = (64 << 10) | 0x80; kb5.enabled.add(29)
        kb5.usb_tx.clear()
        if stop_pc is None:
            kb5.press(*bs); kb5.run(25)
            kb5.uc.mem_write(u5 + 0x32, bytes([3, 6]))
            kb5.release(*bs); kb5.run(25)
            kb5.regs[0x400A8008] = isr_bit; kb5.irq("USB"); kb5.run(25)
        else:
            armed, fired = [False], [False]
            def _race_cb(uc, address, size, user_data, _sp=stop_pc, _ib=isr_bit, _a=armed, _f=fired, _k=kb5):
                if _a[0] and not _f[0] and address == _sp:
                    _f[0] = True
                    _k.regs[0x400A8008] = _ib
                    _k.irq("USB")
                    if uc.reg_read(UC_ARM_REG_PRIMASK) == 0:
                        _k.stop_pc = address
                        uc.emu_stop()
            # Register hook BEFORE kb5.press() so Unicorn JIT includes hook in 0x9200 TB!
            hh = kb5.uc.hook_add(UC_HOOK_CODE, _race_cb, begin=stop_pc, end=stop_pc + 2)
            kb5.press(*bs); kb5.run(25)
            kb5.uc.mem_write(u5 + 0x32, bytes([3, 6]))
            armed[0] = True
            kb5.release(*bs); kb5.run(35)
            kb5.uc.hook_del(hh)
            assert fired[0], f"Race hook never hit 0x{stop_pc:06X}"
        ep1_5 = [d for _, ep, d in kb5.usb_tx if ep == 1]
        assert kb5.byte(u5 + 0x32) == want_state, (stop_pc, kb5.byte(u5 + 0x32), want_state)
        assert kb5.byte(USB_EP1_HDR) == 0, (stop_pc, bytes(kb5.uc.mem_read(USB_EP1_HDR, 2)).hex())
        if want_up:
            assert len(ep1_5) == 2 and ep1_5[0][3] == 0x31 and ep1_5[1][1:9] == bytes(8), [d.hex() for d in ep1_5]
        else:
            assert len(ep1_5) == 1 and ep1_5[0][3] == 0x31, [d.hex() for d in ep1_5]
        check_clean(kb5, "usb_suspend_resume_flush")
    return "FIFO overflow flush, held-key save, abort-skip, 14-col 17 us RC & all 7 USB Suspend/Resume/Reset races ALL clean"


def test_budget(image):
    rows = measure(image)
    assert rows["one key held"]["run"] < 0.06, rows["one key held"]["run"]
    assert rows["typing, 10 keys/s"]["run"] < 0.06
    for name in ("one key held", "typing, 10 keys/s", "static light, idle"):
        extra = {n: t for n, t in rows[name]["on"].items() if n not in ALWAYS_ON and t > 0.05}
        allowed = {"SCTM0"} if name != "static light, idle" else set()
        assert set(extra) <= allowed, (name, extra)
    assert max(rows["latency at rest (press)"]) < 0.45, max(rows["latency at rest (press)"])
    assert max(rows["latency held (press)"]) < 0.85, max(rows["latency held (press)"])
    assert 4.5 <= min(rows["latency at rest (release)"]) and max(rows["latency at rest (release)"]) <= 6.2
    return (
        f"CPU <6%, PDMA gated while held, press worst={max(rows['latency at rest (press)']):.2f} ms rest / "
        f"{max(rows['latency held (press)']):.2f} ms held, release={sum(rows['latency at rest (release)'])/len(rows['latency at rest (release)']):.2f} ms"
    )


TESTS = [value for name, value in list(globals().items()) if name.startswith("test_")]


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so assertions execute")
    args = argparse.ArgumentParser()
    args.add_argument("--report", action="store_true")
    args.add_argument("--baseline", type=Path)
    args.add_argument("--image", type=Path, default=PATCHED)
    args.add_argument("--only", default="")
    args = args.parse_args()
    if args.report:
        images = {"stock 3.08": STOCK}
        if args.baseline:
            images[args.baseline.stem] = args.baseline
        report({**images, "this build": args.image})
        raise SystemExit
    selected = [t for t in TESTS if args.only in t.__name__]
    for number, test in enumerate(selected, 1):
        print(f"[PASS {number}/{len(selected)}] {test(args.image)}", flush=True)
