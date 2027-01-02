"""Offline tests for the BLE timer controls. No device, socket or browser required."""
import contextlib
import io
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import ap2d_studio as studio


class SleepSettingsTest(unittest.TestCase):
    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        # Use real high-level device methods. Only replace the HID transport.
        self.dev = studio.AnnePro2DDevice.__new__(studio.AnnePro2DDevice)
        self.dev.fd = None
        self.dev.mod_version = None
        self.dev.transact = Mock()
        device = {"path": "test", "accessible": True}
        self.pick = self.start_patch(patch.object(studio, "pick_device", return_value=(device, [device])))
        self.open = self.start_patch(patch.object(studio, "AnnePro2DDevice", return_value=self.dev))

    def request(self, body=None):
        handler = studio.make_http_handler(None, None)
        method = "GET" if body is None else "POST"
        data = b"" if body is None else json.dumps(body).encode()
        header = f"{method} /api/settings HTTP/1.0\r\nContent-Length: {len(data)}\r\n\r\n"
        socket = Mock()
        socket.makefile.return_value = io.BytesIO(header.encode() + data)
        handler(socket, ("localhost", 0), None)
        response = b"".join(item.args[0] for item in socket.sendall.call_args_list)
        headers, payload = response.split(b"\r\n\r\n")
        return int(headers.split()[1]), json.loads(payload)

    def test_get_settings_and_offline_defaults(self):
        self.dev.transact.side_effect = [(b"\x19", None), (b"\x58\x02", None), (b"\x58\x02", None)]
        self.assertEqual(self.request(), (200, {"connected": True, "tap_timeout_ms": 250, "ble_sleep_secs": 600,
                                                "mod_version": None}))
        self.pick.return_value = (None, [])
        self.assertEqual(self.request(), (200, {"connected": False, "tap_timeout_ms": 200, "ble_sleep_secs": 60}))
        self.assertEqual(self.request({"ble_sleep_secs": 30})[0], 400)
        self.open.assert_called_once()

    def test_sleep_write_and_readback_do_not_write_tap(self):
        for secs in (10, 30, 37, 60, 656, 3600):
            with self.subTest(secs=secs):
                data = struct.pack("<H", secs)
                self.dev.transact.reset_mock()
                self.dev.transact.side_effect = [(data, None), (data + b"AP2D\x08\x00", None)]
                self.assertEqual(self.request({"ble_sleep_secs": secs}), (200, {"status": "ok", "ble_sleep_secs": secs,
                                                                                "mod_version": "v8.0"}))
                self.assertEqual(self.dev.transact.call_args_list, [
                    call(0x01, 0x0F, data, timeout=2.0, version=0x12),
                    call(0x81, 0x0F, b"AP2V", timeout=1.5),
                ])

    def test_version_probe_falls_back_and_rejects_damaged_reply(self):
        secs = b"\x0a\0"
        for replies, version in (([b"AP2D\x08\x00"], "v8.0"), ([b"AP2D\x07\x00"], "v7.0"), ([b"AP2D\x06\x01"], "v6.1"),
                                 ([b"AP2D\x06\x02"], "v6.2"), ([b"", b"AP2D\x06"], "v6"), ([b"", b""], None)):
            with self.subTest(version=version):
                self.dev.transact.reset_mock()
                self.dev.transact.side_effect = [(b"\x14", None)] + [(secs + tail, None) for tail in replies]
                status, settings = self.request()
                self.assertEqual(status, 200)
                self.assertEqual((settings["mod_version"], settings["ble_sleep_secs"]), (version, 10))
                self.assertEqual([item.args[2] for item in self.dev.transact.call_args_list[1:]],
                                 [b"AP2V", b"AP2D"][:len(replies)])
        for bad in (b"AP2D", b"AP2D\x06", b"AP2X\x06\x01", b"AP2D\x06\x01\0"):
            self.dev.transact.side_effect = [(secs + bad, None)]
            with self.assertRaises(OSError):
                self.dev.read_ble_sleep_secs()
            self.assertIsNone(self.dev.mod_version)
        self.dev.transact.side_effect = [(secs, None), (secs + b"AP2D\x06\x01", None)]
        with self.assertRaises(OSError):
            self.dev.read_ble_sleep_secs()

    def test_tap_write_does_not_write_sleep(self):
        self.dev.transact.return_value = (b"\0", None)
        self.assertEqual(self.request({"tap_timeout_ms": 210}), (200, {"status": "ok", "tap_timeout_ms": 210}))
        self.dev.transact.assert_called_once_with(0x10, 0x13, b"\x15", timeout=2.0, version=0x12)

    def test_invalid_settings_rejected_before_any_write(self):
        for bad in (-1, 0, 9, 3601, 65535, 10.1, "30", True, None, [], {}):
            self.assertEqual(self.request({"tap_timeout_ms": 270, "ble_sleep_secs": bad})[0], 400)
            with self.assertRaises(ValueError):
                self.dev.write_ble_sleep_secs(bad)
        for body in ({}, [], {"unknown": 30}):
            self.assertEqual(self.request(body)[0], 400)
        self.open.assert_not_called()
        self.dev.transact.assert_not_called()

    def test_missing_or_mismatched_reply_is_not_success(self):
        for bad in (b"", b"\x3c", b"\x3c\0\0", b"\xff\xff", b"\x1e\0"):
            self.dev.transact.side_effect = [(b"\x3c\0", None), (bad, None)]
            self.assertEqual(self.request({"ble_sleep_secs": 60})[0], 500)
        self.dev.transact.side_effect = [(b"\0", None)]
        self.assertEqual(self.request({"ble_sleep_secs": 60})[0], 500)
        self.dev.transact.side_effect = [(b"\x14", None), TimeoutError("offline")]
        status, data = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(data["tap_timeout_ms"], 200)
        self.assertIn("ble_sleep_secs_error", data)
        self.assertNotIn("ble_sleep_secs", data)

    def test_tap_read_failure_does_not_block_sleep(self):
        self.dev.transact.side_effect = [TimeoutError("tap unavailable"), (b"\x1e\0", None), (b"\x1e\0", None)]
        status, data = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(data["ble_sleep_secs"], 30)
        self.assertIn("tap_timeout_ms_error", data)

    def test_cli(self):
        reply = b"AP2D\x08\x00"
        self.dev.transact.side_effect = [(b"\xff\xff" + reply, None), (b"\x10\x0e", None), (b"\x10\x0e" + reply, None)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(studio.cmd_ble_sleep(SimpleNamespace(secs=None)), 0)
            self.assertEqual(studio.cmd_ble_sleep(SimpleNamespace(secs=3600)), 0)
        self.assertIn("60 s", out.getvalue())
        self.assertIn("3600 s", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(studio.cmd_ble_sleep(SimpleNamespace(secs=9)), 1)
        self.assertEqual(self.dev.transact.call_count, 3)

    def test_info_identifies_version_without_writing(self):
        device = dict(path="test", is_iap=False, is_vendor_comm=True, usage_page=0xFF00,
                      interface=1, bcdDevice="0200", accessible=True, name="AnnePro 2D")
        self.dev.transact.side_effect = [(bytes.fromhex("080300000d02"), None), (b"\x0a\0AP2D\x08\x00", None)]
        with patch.object(studio, "find_ap2d_devices", return_value=[device]), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(studio.cmd_info(SimpleNamespace()), 0)
        self.assertIn("10 s (v8.0 confirmed)", out.getvalue())
        self.assertEqual(self.dev.transact.call_args_list, [
            call(0x01, 0x03, b"", timeout=1.5),
            call(0x81, 0x0F, b"AP2V", timeout=1.5),
        ])


if __name__ == "__main__":
    unittest.main()
