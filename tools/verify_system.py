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


def test_typing_matches_stock(image):
    total = 0
    for seed in range(4):
        events = typing_script(random.Random(seed), 40)
        want, got = (play(boot(fw, rgb=seed % 2), events) for fw in (STOCK, image))
        assert want == got, (seed, [(i, a.hex(), b.hex()) for i, (a, b) in enumerate(zip(want, got)) if a != b][:3])
        assert len(got) == len(events), (len(got), len(events))
        total += len(got)
    return f"{total} HID reports identical to stock 3.08, up to 5 keys down"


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
        kb, values = boot(image), []
        for pos in held:
            kb.press(*pos)
        for _ in range(count):
            kb.run(rng.uniform(60, 80) if held else rng.uniform(150, 170))
            pos = studio.KEY_MATRIX_POS[rng.choice([k for k in LETTERS if studio.KEY_MATRIX_POS[k] not in held])]
            for act in (kb.press, kb.release):
                seen, start = len(kb.uart_tx), kb.now
                act(*pos)
                kb.run(until=lambda k: reports(k, seen), limit_ms=100)
                end, _ = reports(kb, seen)[0]
                values.append((end - start) / MS - 18 * 10 / 115.2)  # until the first UART bit
                kb.run(rng.uniform(32, 40))
        return values
    out["latency at rest"] = latency([])
    out["latency with a key held"] = latency([(2, 1)])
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


def test_budget(image):
    rows = measure(image)
    assert rows["one key held"]["run"] < 0.06, rows["one key held"]["run"]
    assert rows["typing, 10 keys/s"]["run"] < 0.06
    for name in ("one key held", "typing, 10 keys/s", "static light, idle"):
        extra = {n: t for n, t in rows[name]["on"].items() if n not in ALWAYS_ON and t > 0.05}
        allowed = {"SCTM0"} if name != "static light, idle" else set()
        assert set(extra) <= allowed, (name, extra)
    assert max(rows["latency at rest"]) < 0.9 and max(rows["latency with a key held"]) < 1.2
    return "CPU below 6 % with a key down, no unused clock on, every key within 1.2 ms of the UART"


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
