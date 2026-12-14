#!/usr/bin/env python3
"""Testy bt-kvm-watch (bez sprzętu): python3 -m unittest -v test_bt_kvm_watch"""
import importlib.util
import os
import tempfile
from unittest import mock
import unittest

_spec = importlib.util.spec_from_file_location(
    "bt_kvm_watch", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bt-kvm-watch.py"))
kvm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kvm)

KB = "F6:1D:A8:0A:3C:2D"
HERE, OTHER = 0x1B, 0x0F


def make_edid(vendor="DEL", model="DELL P2720DC", serial="C9LTKF3", numeric_serial=842291532):
    e = bytearray(128)
    e[:8] = kvm.EDID_HEADER
    word = sum((ord(c) - 64) << s for c, s in zip(vendor, (10, 5, 0)))
    e[8], e[9] = word >> 8, word & 0xFF
    e[12:16] = numeric_serial.to_bytes(4, "little")
    for off, tag, text in ((72, 0xFF, serial), (90, 0xFC, model)):
        if text:
            e[off:off + 5] = bytes([0, 0, 0, tag, 0])
            e[off + 5:off + 18] = (text.encode() + b"\n").ljust(13, b" ")
    return bytes(e)


def make_config(**overrides):
    values = {"KEYBOARD_MAC": KB, "MONITOR_SERIAL": "C9LTKF3",
              "INPUT_HERE": "0x1b", "INPUT_OTHER": "0x0f", "VERIFY_DELAY": "0"}
    values.update(overrides)
    return kvm.parse_config(values)


def vcp_reply(value, code=0x60, result=0):
    body = bytes([0x6E, 0x88, 0x02, result, code, 0x00, 0x00, 0x12, value >> 8, value & 0xFF])
    return body + bytes([kvm._xor(0x50, body)])


class ConfigTest(unittest.TestCase):
    def test_valid(self):
        cfg = make_config(KEYBOARD_MAC="f6:1d:a8:0a:3c:2d")
        self.assertEqual(cfg.keyboards, {KB})
        self.assertEqual((cfg.input_here, cfg.input_other), (0x1B, 0x0F))
        self.assertEqual(cfg.away_reasons, {"timeout", "remote", "unknown"})

    def test_errors(self):
        for bad in ({"KEYBOARD_MAC": ""}, {"KEYBOARD_MAC": "zz"}, {"INPUT_HERE": "dp"},
                    {"INPUT_HERE": "0x100"}, {"INPUT_OTHER": "0x1b"},
                    {"MONITOR_SERIAL": "", "MONITOR_MODEL": ""}, {"DISCONNECT_GRACE": "x"},
                    {"LOG_LEVEL": "loud"}):
            with self.subTest(bad=bad), self.assertRaises(kvm.ConfigError):
                make_config(**bad)

    def test_file_and_env_override(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write("# komentarz\nKEYBOARD_MAC=\"%s\"\nMONITOR_MODEL='DELL P2720DC'\n"
                    "INPUT_HERE=0x1b\nINPUT_OTHER=0x0f\n\n" % KB)
        try:
            cfg = kvm.load_config(f.name, environ={"INPUT_OTHER": "0x11", "PATH": "/bin"})
        finally:
            os.unlink(f.name)
        self.assertEqual(cfg.monitor_model, "DELL P2720DC")
        self.assertEqual(cfg.input_other, 0x11)

    def test_missing_file(self):
        with self.assertRaises(kvm.ConfigError):
            kvm.load_config("/nonexistent/bt-kvm-watch.conf", environ={})


class EdidTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(kvm.parse_edid(make_edid()), ("DEL", "DELL P2720DC", "C9LTKF3"))

    def test_numeric_serial_fallback(self):
        self.assertEqual(kvm.parse_edid(make_edid(serial=""))[2], "842291532")

    def test_garbage(self):
        self.assertIsNone(kvm.parse_edid(b""))
        self.assertIsNone(kvm.parse_edid(bytes(128)))

    def test_connected_monitors(self):
        with tempfile.TemporaryDirectory() as drm:
            def connector(name, status, edid, bus=None, ddc_link=False):
                d = os.path.join(drm, name)
                os.makedirs(d)
                with open(os.path.join(d, "status"), "w") as f:
                    f.write(status + "\n")
                with open(os.path.join(d, "edid"), "wb") as f:
                    f.write(edid)
                if bus is not None:
                    os.makedirs(os.path.join(d, f"i2c-{bus}"))
                    if ddc_link:
                        os.symlink(os.path.join(d, f"i2c-{bus}"), os.path.join(d, "ddc"))

            connector("card1-DP-2", "connected", make_edid(), bus=14, ddc_link=True)
            connector("card1-HDMI-A-1", "connected", make_edid(model="OFFICE", serial="X1"), bus=4)
            connector("card1-DP-1", "disconnected", make_edid(serial="GONE"), bus=13)
            connector("card1-eDP-1", "connected", b"")

            mons = kvm.connected_monitors(drm)
            self.assertEqual([(m.connector, m.bus) for m in mons],
                             [("card1-DP-2", 14), ("card1-HDMI-A-1", 4)])
            self.assertEqual(kvm.find_home_monitor(make_config(), drm).bus, 14)
            self.assertIsNone(kvm.find_home_monitor(make_config(MONITOR_SERIAL="GONE"), drm))
            self.assertIsNone(kvm.find_home_monitor(
                make_config(MONITOR_MODEL="DELL U2720Q"), drm))  # serial pasuje, model nie


class DdcProtocolTest(unittest.TestCase):
    def test_get_vcp_request(self):
        # klasyczny przykład ze specyfikacji DDC/CI: odczyt jasności
        self.assertEqual(kvm.ddc_message([0x01, 0x10]), bytes.fromhex("51 82 01 10 ac"))

    def test_set_vcp_request(self):
        msg = kvm.ddc_message([0x03, 0x60, 0x00, 0x0F])
        self.assertEqual(msg[:6], bytes.fromhex("51 84 03 60 00 0f"))
        self.assertEqual(kvm._xor(0x6E, msg), 0)  # suma kontrolna się zeruje

    def test_parse_reply(self):
        self.assertEqual(kvm.parse_vcp_reply(vcp_reply(0x0F), 0x60), 0x0F)
        self.assertEqual(kvm.parse_vcp_reply(vcp_reply(0x011B), 0x60) & 0xFF, 0x1B)

    def test_parse_reply_errors(self):
        bad_sum = bytearray(vcp_reply(0x0F))
        bad_sum[10] ^= 1
        for reply in (bytes.fromhex("6e 80 be"), bytes(bad_sum), vcp_reply(0x0F, result=1),
                      vcp_reply(0x0F, code=0x10), b"\xff" * 11, b""):
            with self.subTest(reply=reply.hex()), self.assertRaises(kvm.DDCError):
                kvm.parse_vcp_reply(reply, 0x60)

    def test_i2c_transport(self):
        io, sleeps = [], []
        with mock.patch.object(kvm.os, "open", return_value=99) as op, \
                mock.patch.object(kvm.os, "close"), \
                mock.patch.object(kvm.fcntl, "ioctl", side_effect=lambda *a: io.append(("ioctl",) + a)), \
                mock.patch.object(kvm.os, "write", side_effect=lambda fd, b: io.append(("write", b))), \
                mock.patch.object(kvm.os, "read", return_value=vcp_reply(0x0F)), \
                mock.patch.object(kvm.time, "sleep", side_effect=sleeps.append):
            ddc = kvm.DDC(14)
            self.assertEqual(ddc.get_vcp(0x60), 0x0F)
            ddc.set_vcp(0x60, 0x1B)
        op.assert_called_with("/dev/i2c-14", os.O_RDWR | os.O_CLOEXEC)
        self.assertEqual(io, [("ioctl", 99, 0x0703, 0x37), ("write", kvm.ddc_message([0x01, 0x60])),
                              ("ioctl", 99, 0x0703, 0x37), ("write", bytes.fromhex("51 84 03 60 00 1b c3"))])
        self.assertEqual(sleeps[0], kvm.DDC.REPLY_WAIT)
        self.assertGreater(sleeps[1], 0.04)  # odstęp między get a set

    def test_retries_then_success(self):
        replies = [OSError(121, "Remote I/O error"), bytes.fromhex("6e 80 be"), vcp_reply(0x1B)]

        class FlakyDDC(kvm.DDC):
            RETRY_WAIT = 0

            def _transfer(self, payload, reply_len=0):
                r = replies.pop(0)
                if isinstance(r, Exception):
                    raise r
                return r

        self.assertEqual(FlakyDDC(14).get_vcp(0x60), 0x1B)

    def test_permission_error_is_not_retried(self):
        calls = []

        class NoAccess(kvm.DDC):
            def _transfer(self, payload, reply_len=0):
                calls.append(payload)
                raise PermissionError(13, "Permission denied")

        with self.assertRaisesRegex(kvm.DDCError, "brak dostępu"):
            NoAccess(14).set_vcp(0x60, 0x0F)
        self.assertEqual(len(calls), 1)


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.timers = {}
        self.next_id = 1

    def __call__(self):
        return self.now

    def call_later(self, delay, func):
        tid = self.next_id
        self.next_id += 1
        self.timers[tid] = (self.now + delay, func)
        return tid

    def cancel(self, tid):
        self.timers.pop(tid, None)

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = [(t, tid) for tid, (t, _) in self.timers.items() if t <= end]
            if not due:
                break
            t, tid = min(due)
            self.now = t
            self.timers.pop(tid)[1]()
        self.now = end


class FakeMonitorDDC:
    def __init__(self, current=HERE):
        self.current = current
        self.sets = []
        self.fail_get = False

    def __call__(self, bus):  # make_ddc(bus)
        return self

    def get_vcp(self, code):
        if self.fail_get:
            raise kvm.DDCError("timeout")
        return self.current

    def set_vcp(self, code, value):
        self.sets.append(value)
        self.current = value


class SwitcherTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.ddc = FakeMonitorDDC(current=HERE)
        self.monitor = kvm.Monitor("card1-DP-2", 14, "DEL", "DELL P2720DC", "C9LTKF3")
        self.sw = self.make(make_config())
        self.sw.reset_state({KB: True})

    def make(self, cfg):
        return kvm.Switcher(cfg, self.clock.call_later, self.clock.cancel,
                            find_monitor=lambda: self.monitor, make_ddc=self.ddc,
                            clock=self.clock)

    def leave(self, reason="org.bluez.Reason.Timeout", wait=1.0):
        if reason:
            self.sw.disconnect_reason(KB, reason)
        self.sw.keyboard_changed(KB, False)
        self.clock.advance(wait)

    def come_back(self):
        self.sw.keyboard_changed(KB, True)

    def test_switch_away_and_back(self):
        self.leave()
        self.assertEqual(self.ddc.sets, [OTHER])
        self.come_back()
        self.assertEqual(self.ddc.sets, [OTHER, HERE])

    def test_switch_away_waits_for_grace(self):
        self.leave(wait=0.4)
        self.assertEqual(self.ddc.sets, [])
        self.clock.advance(0.2)
        self.assertEqual(self.ddc.sets, [OTHER])

    def test_quick_reconnect_does_not_flip(self):
        self.leave(wait=0.2)
        self.come_back()
        self.clock.advance(5)
        self.assertEqual(self.ddc.sets, [])  # monitor już był na HERE

    def test_no_redundant_switch(self):
        self.come_back()
        self.assertEqual(self.ddc.sets, [])

    def test_local_and_suspend_reasons_ignored(self):
        for reason in ("org.bluez.Reason.Local", "org.bluez.Reason.Suspend",
                       "org.bluez.Reason.Authentication"):
            with self.subTest(reason=reason):
                self.come_back()
                self.leave(reason)
                self.assertEqual(self.ddc.sets, [])

    def test_away_reasons_configurable(self):
        self.sw = self.make(make_config(AWAY_REASONS="timeout"))
        self.sw.reset_state({KB: True})
        self.leave("org.bluez.Reason.Remote")
        self.assertEqual(self.ddc.sets, [])
        self.come_back()
        self.leave("org.bluez.Reason.Timeout")
        self.assertEqual(self.ddc.sets, [OTHER])

    def test_missing_reason_counts_as_unknown(self):
        self.leave(reason=None)
        self.assertEqual(self.ddc.sets, [OTHER])

    def test_suspend(self):
        self.sw.prepare_for_sleep(True)
        self.leave("org.bluez.Reason.Timeout")
        self.sw.prepare_for_sleep(False)
        self.clock.advance(5)
        self.assertEqual(self.ddc.sets, [])

    def test_sleep_signal_cancels_pending(self):
        self.sw.keyboard_changed(KB, False)
        self.sw.prepare_for_sleep(True)
        self.clock.advance(5)
        self.assertEqual(self.ddc.sets, [])

    def test_adapter_off(self):
        self.sw.adapter_powered(False)
        self.leave()
        self.assertEqual(self.ddc.sets, [])

    def test_no_home_monitor_means_no_ddc(self):
        self.monitor = None
        self.ddc.fail_get = True  # gdyby ktoś jednak sięgnął do DDC
        self.leave()
        self.come_back()
        self.assertEqual(self.ddc.sets, [])

    def test_unknown_device_ignored(self):
        self.sw.keyboard_changed("C2:F6:6B:A0:90:2F", False)
        self.clock.advance(5)
        self.assertEqual(self.ddc.sets, [])

    def test_unreadable_input_still_switches(self):
        self.ddc.fail_get = True
        self.leave()
        self.assertEqual(self.ddc.sets, [OTHER])

    def test_flap_guard(self):
        for _ in range(4):
            self.leave()
            self.come_back()
        self.assertEqual(len(self.ddc.sets), kvm.FLAP_MAX)
        self.assertEqual(self.ddc.current, HERE)   # zatrzymał się tutaj, nie "tam"
        self.leave()
        self.assertEqual(len(self.ddc.sets), kvm.FLAP_MAX)  # nadal pauza
        self.ddc.current = OTHER  # ktoś przełączył z OSD
        self.come_back()
        self.assertEqual(self.ddc.sets[-1], HERE)  # powrót dozwolony mimo pauzy
        self.clock.advance(kvm.FLAP_PAUSE + 1)
        self.leave()
        self.assertEqual(self.ddc.sets[-1], OTHER)

    def test_dry_run(self):
        self.sw = self.make(make_config(DRY_RUN="1"))
        self.sw.reset_state({KB: True})
        self.leave()
        self.come_back()
        self.assertEqual(self.ddc.sets, [])

    def test_verify_warns_when_monitor_returns(self):
        self.sw = self.make(make_config(VERIFY_DELAY="2"))
        self.sw.reset_state({KB: True})
        self.leave()
        self.ddc.current = HERE  # monitor sam wrócił (brak sygnału na drugim wejściu)
        with self.assertLogs("bt-kvm-watch", "WARNING") as logs:
            self.clock.advance(3)
        self.assertIn("wrócił", logs.output[0])

    def test_verify_cancelled_by_return(self):
        self.sw = self.make(make_config(VERIFY_DELAY="2"))
        self.sw.reset_state({KB: True})
        self.leave()
        self.come_back()
        self.assertEqual(self.clock.timers, {})


class DbusHelpersTest(unittest.TestCase):
    def test_mac_from_path(self):
        self.assertEqual(kvm.mac_from_path("/org/bluez/hci0/dev_F6_1D_A8_0A_3C_2D"), KB)
        self.assertIsNone(kvm.mac_from_path("/org/bluez/hci0/dev_F6_1D_A8_0A_3C_2D/service000b"))
        self.assertIsNone(kvm.mac_from_path("/org/freedesktop/UPower"))
        self.assertIsNone(kvm.mac_from_path(None))


if __name__ == "__main__":
    unittest.main()
