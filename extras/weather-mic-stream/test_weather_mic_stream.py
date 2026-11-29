import io
import os
import struct
import subprocess
import tempfile
import time
import unittest
from array import array
from unittest import mock

import weather_mic_stream as wms


def interleaved(frames: list[list[int]]) -> bytes:
    return array("h", [value for frame in frames for value in frame]).tobytes()


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        settings = wms.Settings.from_environ({})
        self.assertEqual(settings.device, "respeaker_shared")
        self.assertEqual((settings.host, settings.port), ("10.0.0.16", 5004))
        self.assertEqual(settings.samples_per_packet, 320)
        self.assertEqual(settings.capture_chunk_bytes, 320 * 6 * 2)
        self.assertEqual(settings.usb_id, "2886:0018")
        self.assertEqual(settings.restart_units, ("screen-sound-keeper.service",))

    def test_rejects_bad_values(self):
        bad = [
            {"WMS_DEVICE": "-Dhw:0"},
            {"WMS_DEVICE": "hw:0 extra"},
            {"WMS_VOICE_CHANNEL": "6"},
            {"WMS_VOICE_CHANNEL": "-1"},
            {"WMS_CAPTURE_CHANNELS": "0"},
            {"WMS_RATE": "12345"},
            {"WMS_PACKET_MS": "3"},
            {"WMS_HOST": "master.local"},
            {"WMS_PORT": "70000"},
            {"WMS_PAYLOAD_TYPE": "11"},
            {"WMS_PORT": "abc"},
            {"WMS_STALL_SECONDS": "0"},
            {"WMS_SILENT_SECONDS": "-1"},
            {"WMS_USB_ID": "2886-0018"},
            {"WMS_RESTART_UNITS": "foo;rm.service"},
        ]
        for environ in bad:
            with self.subTest(environ=environ), self.assertRaises(ValueError):
                wms.Settings.from_environ(environ)

    def test_watchdog_can_be_disabled(self):
        s = wms.Settings.from_environ({"WMS_USB_ID": "", "WMS_RESTART_UNITS": "", "WMS_SILENT_SECONDS": "0"})
        self.assertEqual((s.usb_id, s.restart_units, s.silent_seconds), ("", (), 0.0))

    def test_capture_command(self):
        command = wms.build_capture_command(wms.Settings.from_environ({}))
        self.assertEqual(command[:4], ["arecord", "-q", "-D", "respeaker_shared"])
        self.assertIn("--period-time=20000", command)
        self.assertEqual(command[command.index("-c") + 1], "6")


class PayloadTest(unittest.TestCase):
    def test_picks_voice_channel_as_big_endian(self):
        chunk = interleaved([[1, 2, 3, 4, 5, 6], [-2, 20, 30, 40, 50, 60], [0x1234, 0, 0, 0, 0, 0]])
        payload = wms.voice_payload(chunk, 6, 0)
        self.assertEqual(struct.unpack("!3h", payload), (1, -2, 0x1234))
        self.assertEqual(struct.unpack("!3h", wms.voice_payload(chunk, 6, 5)), (6, 60, 0))


class RtpTest(unittest.TestCase):
    def test_header_fields_and_wraparound(self):
        packetizer = wms.RtpPacketizer(96, 320, ssrc=0xDEADBEEF, sequence=0xFFFF, timestamp=0xFFFFFF00)
        first = packetizer.packet(b"\x00\x01")
        second = packetizer.packet(b"\x00\x02")
        v, mpt, seq, ts, ssrc = struct.unpack("!BBHII", first[:12])
        self.assertEqual((v, mpt, seq, ts, ssrc), (0x80, 0x80 | 96, 0xFFFF, 0xFFFFFF00, 0xDEADBEEF))
        self.assertEqual(first[12:], b"\x00\x01")
        v, mpt, seq, ts, ssrc = struct.unpack("!BBHII", second[:12])
        self.assertEqual(mpt, 96)  # marker only on the first packet
        self.assertEqual(seq, 0)
        self.assertEqual(ts, (0xFFFFFF00 + 320) & 0xFFFFFFFF)


class ReadExactTest(unittest.TestCase):
    def test_joins_partial_reads_and_stops_at_eof(self):
        class Trickle(io.RawIOBase):
            def __init__(self, data):
                self.data = data

            def readable(self):
                return True

            def read(self, size=-1):
                step = min(3, size)
                chunk, self.data = self.data[:step], self.data[step:]
                return chunk

        self.assertEqual(wms.read_exact(Trickle(b"abcdefgh"), 7), b"abcdefg")
        self.assertEqual(wms.read_exact(Trickle(b"ab"), 7), b"ab")

    def test_fd_read_times_out_when_writer_goes_quiet(self):
        r, w = os.pipe()
        try:
            os.write(w, b"abc")
            t0 = time.monotonic()
            with self.assertRaises(wms.CaptureStalled):
                wms.read_exact_fd(r, 10, timeout=0.2)
            self.assertLess(time.monotonic() - t0, 2)
        finally:
            os.close(r)
            os.close(w)

    def test_fd_read_returns_short_at_eof(self):
        r, w = os.pipe()
        os.write(w, b"abcdefgh")
        os.close(w)
        try:
            self.assertEqual(wms.read_exact_fd(r, 5, timeout=1), b"abcde")
            self.assertEqual(wms.read_exact_fd(r, 5, timeout=1), b"fgh")
        finally:
            os.close(r)


class SilenceWatchTest(unittest.TestCase):
    def test_trips_only_after_continuous_exact_zero(self):
        watch = wms.SilenceWatch(0.1, 0.02)  # 5 packets
        zero, noise = bytes(8), b"\x01" + bytes(7)
        self.assertFalse(any(watch.feed(zero) for _ in range(4)))
        self.assertFalse(watch.feed(noise))  # any noise resets the count
        self.assertFalse(any(watch.feed(zero) for _ in range(4)))
        self.assertTrue(watch.feed(zero))

    def test_disabled(self):
        watch = wms.SilenceWatch(0, 0.02)
        self.assertFalse(any(watch.feed(bytes(8)) for _ in range(1000)))


class RecoverTest(unittest.TestCase):
    def make_sysfs(self, root, name, vendor, product):
        os.makedirs(os.path.join(root, name))
        for fname, value in (("idVendor", vendor), ("idProduct", product)):
            with open(os.path.join(root, name, fname), "w") as f:
                f.write(value + "\n")

    def test_find_usb_device_skips_interfaces_and_other_devices(self):
        with tempfile.TemporaryDirectory() as root:
            self.make_sysfs(root, "1-1", "2109", "3431")
            self.make_sysfs(root, "1-1.3", "2886", "0018")
            os.makedirs(os.path.join(root, "1-1.3:1.0"))
            self.assertEqual(wms.find_usb_device("2886:0018", root), "1-1.3")
            self.assertIsNone(wms.find_usb_device("1234:5678", root))

    def test_recover_resets_usb_then_restarts_units(self):
        calls = []

        def fake_run(cmd, **_kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Resetting ... ok")

        settings = wms.Settings.from_environ({})
        with mock.patch.object(wms, "find_usb_device", return_value="1-1.3"), \
                mock.patch.object(wms.time, "sleep"), mock.patch.object(wms, "log"):
            wms.recover(settings, run=fake_run)
        self.assertEqual(calls[0], ["sudo", "-n", "/usr/bin/usbreset", "2886:0018"])
        self.assertEqual(calls[1], ["systemctl", "--user", "--no-block", "restart",
                                    "screen-sound-keeper.service"])

    def test_recover_skips_reset_when_device_missing(self):
        calls = []
        settings = wms.Settings.from_environ({"WMS_RESTART_UNITS": ""})
        with mock.patch.object(wms, "find_usb_device", return_value=None), mock.patch.object(wms, "log"):
            wms.recover(settings, run=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(calls, [])


class RunWatchdogTest(unittest.TestCase):
    """End to end with a fake arecord that sends a little audio, then hangs."""

    def test_stalled_capture_triggers_recovery_and_error_exit(self):
        settings = wms.Settings.from_environ({"WMS_STALL_SECONDS": "1", "WMS_HOST": "127.0.0.1",
                                              "WMS_PORT": "59999"})
        chunk = settings.capture_chunk_bytes
        fake = ["python3", "-c",
                f"import sys,time; sys.stdout.buffer.write(b'\\x01'*{chunk * 3}); "
                "sys.stdout.flush(); time.sleep(60)"]
        with mock.patch.object(wms, "build_capture_command", return_value=fake), \
                mock.patch.object(wms, "recover") as recover, mock.patch.object(wms, "log"):
            t0 = time.monotonic()
            code = wms.run(settings)
        self.assertEqual(code, wms.EXIT_STALLED)
        recover.assert_called_once()
        self.assertLess(time.monotonic() - t0, 10)

    def test_clean_eof_is_not_a_stall(self):
        settings = wms.Settings.from_environ({"WMS_HOST": "127.0.0.1", "WMS_PORT": "59999"})
        with mock.patch.object(wms, "build_capture_command", return_value=["true"]), \
                mock.patch.object(wms, "recover") as recover, mock.patch.object(wms, "log"):
            self.assertEqual(wms.run(settings), 0)
        recover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
