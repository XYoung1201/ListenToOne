#!/usr/bin/env python3
"""Stream the ReSpeaker voice channel to the master Pi as RTP (L16, mono, 16 kHz).

The master's PipeWire turns the stream into a normal microphone (node "weather_mic").
Capture goes through the shared ALSA dsnoop PCM, so screen-sound-keeper can read the
same mic at the same time. Standard library only.

Watchdog: the ReSpeaker sometimes hangs at the USB/firmware level. arecord then just
blocks (no data, no error, no exit), so systemd sees a healthy service while the master
gets nothing, and only a reboot used to help. Now, when no audio arrives for
WMS_STALL_SECONDS, or the audio is digital silence (all samples exactly 0) for
WMS_SILENT_SECONDS, the stream stops, the ReSpeaker gets a USB port reset (usbreset),
the units in WMS_RESTART_UNITS (screen-sound-keeper) are restarted, and we exit with an
error so systemd starts us again.
"""

from __future__ import annotations

import ipaddress
import os
import random
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from array import array
from collections.abc import Mapping
from dataclasses import dataclass

RTP_VERSION_BYTE = 0x80  # V=2, no padding, no extension, no CSRC
DSCP_EF = 0xB8  # Expedited Forwarding: Wi-Fi WMM puts it in the voice queue
USB_ID_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9@_.\-]+\.service$")
EXIT_STALLED = 3


class CaptureStalled(Exception):
    """The microphone stopped delivering usable audio."""


@dataclass(frozen=True)
class Settings:
    device: str
    capture_channels: int
    voice_channel: int
    rate: int
    packet_ms: int
    host: str
    port: int
    payload_type: int
    stall_seconds: float = 5.0
    silent_seconds: float = 10.0
    usb_id: str = "2886:0018"
    restart_units: tuple[str, ...] = ("screen-sound-keeper.service",)

    @property
    def samples_per_packet(self) -> int:
        return self.rate * self.packet_ms // 1000

    @property
    def capture_chunk_bytes(self) -> int:
        return self.samples_per_packet * self.capture_channels * 2

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> "Settings":
        def integer(name: str, default: int) -> int:
            try:
                return int(environ.get(name, str(default)))
            except ValueError as error:
                raise ValueError(f"{name} must be an integer") from error

        def number(name: str, default: float) -> float:
            try:
                return float(environ.get(name, str(default)))
            except ValueError as error:
                raise ValueError(f"{name} must be a number") from error

        settings = cls(
            device=environ.get("WMS_DEVICE", "respeaker_shared"),
            capture_channels=integer("WMS_CAPTURE_CHANNELS", 6),
            voice_channel=integer("WMS_VOICE_CHANNEL", 0),
            rate=integer("WMS_RATE", 16000),
            packet_ms=integer("WMS_PACKET_MS", 20),
            host=environ.get("WMS_HOST", "10.0.0.16"),
            port=integer("WMS_PORT", 5004),
            payload_type=integer("WMS_PAYLOAD_TYPE", 96),
            stall_seconds=number("WMS_STALL_SECONDS", 5.0),
            silent_seconds=number("WMS_SILENT_SECONDS", 10.0),
            usb_id=environ.get("WMS_USB_ID", "2886:0018").strip(),
            restart_units=tuple(environ.get("WMS_RESTART_UNITS", "screen-sound-keeper.service").split()),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not self.device or self.device.startswith("-") or any(c.isspace() for c in self.device):
            raise ValueError("WMS_DEVICE must be a plain ALSA PCM name")
        if self.capture_channels < 1:
            raise ValueError("WMS_CAPTURE_CHANNELS must be positive")
        if not 0 <= self.voice_channel < self.capture_channels:
            raise ValueError("WMS_VOICE_CHANNEL must be within WMS_CAPTURE_CHANNELS")
        if self.rate not in (8000, 16000, 32000, 44100, 48000):
            raise ValueError("WMS_RATE must be a standard sample rate")
        if not 5 <= self.packet_ms <= 60 or (self.rate * self.packet_ms) % 1000:
            raise ValueError("WMS_PACKET_MS must be 5-60 and give whole samples")
        ipaddress.ip_address(self.host)  # raises ValueError for anything but an IP literal
        if not 1 <= self.port <= 65535:
            raise ValueError("WMS_PORT must be a valid UDP port")
        if not 96 <= self.payload_type <= 127:
            raise ValueError("WMS_PAYLOAD_TYPE must be a dynamic RTP payload type (96-127)")
        if self.stall_seconds < 1:
            raise ValueError("WMS_STALL_SECONDS must be at least 1")
        if self.silent_seconds < 0:
            raise ValueError("WMS_SILENT_SECONDS must be 0 (off) or positive")
        if self.usb_id and not USB_ID_RE.match(self.usb_id):
            raise ValueError("WMS_USB_ID must look like 2886:0018 (or be empty to disable)")
        for unit in self.restart_units:
            if not UNIT_RE.match(unit):
                raise ValueError(f"WMS_RESTART_UNITS: bad unit name {unit!r}")


def build_capture_command(settings: Settings) -> list[str]:
    return [
        "arecord", "-q", "-D", settings.device, "-t", "raw", "-f", "S16_LE",
        "-r", str(settings.rate), "-c", str(settings.capture_channels),
        f"--period-time={settings.packet_ms * 1000}", "--buffer-time=400000",
    ]


def voice_payload(chunk: bytes, channels: int, channel: int) -> bytes:
    """Pick one channel from interleaved S16_LE frames and return it as big-endian L16."""
    samples = array("h")
    samples.frombytes(chunk)
    mono = samples[channel::channels]
    if sys.byteorder == "little":
        mono.byteswap()
    return mono.tobytes()


class RtpPacketizer:
    def __init__(self, payload_type: int, samples_per_packet: int,
                 ssrc: int, sequence: int, timestamp: int) -> None:
        self.payload_type = payload_type
        self.samples_per_packet = samples_per_packet
        self.ssrc = ssrc & 0xFFFFFFFF
        self.sequence = sequence & 0xFFFF
        self.timestamp = timestamp & 0xFFFFFFFF
        self._first = True

    @classmethod
    def random(cls, payload_type: int, samples_per_packet: int) -> "RtpPacketizer":
        rng = random.SystemRandom()
        return cls(payload_type, samples_per_packet,
                   rng.getrandbits(32), rng.getrandbits(16), rng.getrandbits(32))

    def packet(self, payload: bytes) -> bytes:
        marker = 0x80 if self._first else 0
        self._first = False
        header = struct.pack("!BBHII", RTP_VERSION_BYTE, marker | self.payload_type,
                             self.sequence, self.timestamp, self.ssrc)
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (self.timestamp + self.samples_per_packet) & 0xFFFFFFFF
        return header + payload


def read_exact(stream, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def read_exact_fd(fd: int, size: int, timeout: float) -> bytes:
    """Like read_exact on a raw fd, but raise CaptureStalled if no byte arrives for `timeout` s.

    Returns fewer than `size` bytes only at EOF (arecord exited).
    """
    data = bytearray()
    while len(data) < size:
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            raise CaptureStalled(f"no audio for {timeout:g}s")
        chunk = os.read(fd, size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


class SilenceWatch:
    """Counts how long the capture has been digital silence (every sample exactly 0).

    A live microphone always has some noise, so long exact-zero audio means the device
    or driver is wedged even though data keeps flowing.
    """

    def __init__(self, limit_seconds: float, packet_seconds: float) -> None:
        self.limit_packets = int(limit_seconds / packet_seconds) if limit_seconds > 0 else 0
        self.zero_packets = 0

    def feed(self, chunk: bytes) -> bool:
        """Return True when the silence limit has been reached."""
        if not self.limit_packets:
            return False
        if chunk.count(0) == len(chunk):
            self.zero_packets += 1
        else:
            self.zero_packets = 0
        return self.zero_packets >= self.limit_packets


def find_usb_device(usb_id: str, root: str = "/sys/bus/usb/devices") -> str | None:
    """Return the sysfs name (like '1-1.3') of the first device with this vendor:product."""
    vendor, product = (part.lower() for part in usb_id.split(":"))
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return None
    for entry in entries:
        if ":" in entry:  # interfaces, not devices
            continue
        try:
            with open(os.path.join(root, entry, "idVendor")) as f:
                v = f.read().strip().lower()
            with open(os.path.join(root, entry, "idProduct")) as f:
                p = f.read().strip().lower()
        except OSError:
            continue
        if (v, p) == (vendor, product):
            return entry
    return None


def recover(settings: Settings, run=subprocess.run) -> None:
    """USB-reset the mic and restart the other programs that read it."""
    if settings.usb_id:
        if find_usb_device(settings.usb_id) is None:
            log(f"event=usb_missing usb_id={settings.usb_id}")
        else:
            try:
                result = run(["sudo", "-n", "/usr/bin/usbreset", settings.usb_id],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
                output = result.stdout.decode("utf-8", "replace").strip().replace("\n", " | ")
                log(f"event=usb_reset usb_id={settings.usb_id} returncode={result.returncode} "
                    f"output={output!r}")
            except (OSError, subprocess.SubprocessError) as error:
                log(f"event=usb_reset_error error={error}")
            time.sleep(2)  # let it re-enumerate before anyone opens it again
    for unit in settings.restart_units:
        try:
            run(["systemctl", "--user", "--no-block", "restart", unit],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            log(f"event=restart_unit unit={unit}")
        except (OSError, subprocess.SubprocessError) as error:
            log(f"event=restart_unit_error unit={unit} error={error}")


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run(settings: Settings) -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, DSCP_EF)
    except OSError:
        pass
    target = (settings.host, settings.port)
    packetizer = RtpPacketizer.random(settings.payload_type, settings.samples_per_packet)
    silence = SilenceWatch(settings.silent_seconds, settings.packet_ms / 1000)
    process = subprocess.Popen(build_capture_command(settings), stdout=subprocess.PIPE)
    fd = process.stdout.fileno()

    def stop(signum, _frame):
        process.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"event=start device={settings.device} target={settings.host}:{settings.port} "
        f"rate={settings.rate} packet_ms={settings.packet_ms} stall_s={settings.stall_seconds:g} "
        f"silent_s={settings.silent_seconds:g}")

    sent = 0
    send_errors = 0
    stalled: str | None = None
    last_report = time.monotonic()
    try:
        while True:
            try:
                chunk = read_exact_fd(fd, settings.capture_chunk_bytes, settings.stall_seconds)
            except CaptureStalled as error:
                stalled = str(error)
                break
            if len(chunk) < settings.capture_chunk_bytes:
                break
            if silence.feed(chunk):
                stalled = f"digital silence for {settings.silent_seconds:g}s"
                break
            datagram = packetizer.packet(
                voice_payload(chunk, settings.capture_channels, settings.voice_channel))
            try:
                sock.sendto(datagram, target)
                sent += 1
            except OSError as error:  # master down or Wi-Fi gone: keep capturing, retry next packet
                send_errors += 1
                if send_errors == 1 or send_errors % 500 == 0:
                    log(f"event=send_error count={send_errors} error={error}")
            now = time.monotonic()
            if now - last_report >= 3600:
                log(f"event=stats sent={sent} send_errors={send_errors}")
                last_report = now
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(3)
            except subprocess.TimeoutExpired:  # arecord stuck in the driver
                process.kill()
        returncode = process.wait()
        process.stdout.close()
        sock.close()

    if stalled:
        log(f"event=capture_stall reason={stalled!r} sent={sent}")
        recover(settings)
        return EXIT_STALLED
    log(f"event=capture_ended returncode={returncode} sent={sent}")
    # SIGTERM from systemd ends arecord with -15: a clean stop. Anything else is a failure
    # (device unplugged, PCM busy) and systemd restarts us.
    return 0 if returncode in (0, -signal.SIGTERM) else 1


def main() -> int:
    try:
        settings = Settings.from_environ(os.environ)
    except ValueError as error:
        log(f"event=config_error error={error}")
        return 2
    return run(settings)


if __name__ == "__main__":
    sys.exit(main())
