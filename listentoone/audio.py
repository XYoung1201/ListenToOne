"""麦克风录音、WAV 读写、提示音，以及用于样本比对的 MFCC + DTW。"""
from __future__ import annotations

import collections
import logging
import shutil
import subprocess
import threading
import time
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)
TARGET_SR = 16000


# ---------------------------------------------------------------- PipeWire / PulseAudio
PULSE_PREFIX = "pulse:"
_PULSE_OK: bool | None = None


def pulse_available() -> bool:
    """是否有可用的 PulseAudio / PipeWire-Pulse 服务（以及 parec/pacat 工具）。"""
    global _PULSE_OK
    if _PULSE_OK is None:
        _PULSE_OK = False
        if shutil.which("pactl") and shutil.which("parec") and shutil.which("pacat"):
            try:
                _PULSE_OK = subprocess.run(["pactl", "info"], capture_output=True,
                                           timeout=3).returncode == 0
            except Exception:  # noqa: BLE001
                _PULSE_OK = False
    return _PULSE_OK


def pulse_sources() -> list[tuple[str, str]]:
    """[(名称, 描述)]，不含扬声器的 monitor 源。"""
    if not pulse_available():
        return []
    try:
        out = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:  # noqa: BLE001
        return []
    res, name = [], None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Description:") and name:
            if not name.endswith(".monitor"):
                res.append((name, line.split(":", 1)[1].strip()))
            name = None
    return res


def pulse_default_source() -> str | None:
    if not pulse_available():
        return None
    try:
        out = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True,
                             timeout=3).stdout.strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def input_device_choices() -> list[str]:
    """供设置界面使用的麦克风列表：PortAudio 编号 + PipeWire/Pulse 源。"""
    out = []
    try:
        import sounddevice as sd
        out += [f"{i}: {d['name']}" for i, d in enumerate(sd.query_devices())
                if d["max_input_channels"] > 0]
    except Exception:  # noqa: BLE001
        pass
    out += [f"{PULSE_PREFIX}{n}  ({desc})" for n, desc in pulse_sources()]
    return out


def parse_device(val):
    """把设置里的 input_device 规范化：None / int / 'pulse:名称' / PortAudio 名称。"""
    if val in ("", None):
        return None
    if isinstance(val, int):
        return val
    val = str(val).strip()
    if val.startswith(PULSE_PREFIX):
        rest = val[len(PULSE_PREFIX):].split()
        return PULSE_PREFIX + (rest[0] if rest else "")
    if val.split(":")[0].isdigit():
        return int(val.split(":")[0])
    return val


# ---------------------------------------------------------------- 录音
class Recorder:
    """持续打开麦克风流，start()/stop() 之间的音频被保留。

    带 0.3 秒“预录”缓冲，避免按下按键的同时开口导致第一个字被截掉。
    设备不支持 16 kHz 时，以设备默认采样率录制再重采样。

    device:
      None          系统默认（先试 PortAudio，失败则用 PipeWire/Pulse 默认源）
      int / 名称    PortAudio 设备
      "pulse:名称"  PipeWire / PulseAudio 源（只写 "pulse:" 表示默认源）。
                    树莓派 OS 上蓝牙、网络、虚拟麦克风只在 PipeWire 里可见，
                    没装 pipewire-alsa 时 PortAudio 看不到它们。
    """

    BLOCK = 0.05

    def __init__(self, device=None, samplerate: int = TARGET_SR, preroll: float = 0.3):
        self.device = parse_device(device)
        self.target_sr = samplerate
        self._lock = threading.Lock()
        self._recording = False
        self._chunks: list[np.ndarray] = []
        self._handoff: list[np.ndarray] = []
        self._gen = 0
        self._listener = None
        self._pre = collections.deque(maxlen=max(1, int(preroll / self.BLOCK)))
        self.level = 0.0
        self.last_data = time.monotonic()    # 最近一次收到音频块的时刻
        self.reopens = 0
        self.stream = None
        self._proc: subprocess.Popen | None = None
        self._closed = False
        self._reopen_lock = threading.Lock()
        self.sr = samplerate
        self.backend = ""
        self._pulse_source: str | None = None
        if isinstance(self.device, str) and self.device.startswith(PULSE_PREFIX):
            self._pulse_source = self.device[len(PULSE_PREFIX):] or None
            self._open_pulse(self._pulse_source)
        else:
            err = self._open_portaudio()
            if self.stream is None:
                if self.device is None and pulse_available():
                    log.info("PortAudio 没有可用的默认麦克风，改用 PipeWire/Pulse 默认源")
                    self._open_pulse(None)
                    self._pulse_source = None
                else:
                    raise RuntimeError(f"无法打开麦克风（{err}），请检查 input_device 设置"
                                       "（listentoone devices 查看设备）")
        log.info("麦克风已打开: %s device=%s, %d Hz", self.backend, self.device, self.sr)
        threading.Thread(target=self._watchdog, daemon=True, name="mic-watchdog").start()

    # 麦克风流多久没有数据就重开。parec 进程退出（PipeWire 重启、网络麦克风源被重建）
    # 或者卡住不再出数据时，原来只能重启整个服务。
    STALL = 3.0

    def data_age(self) -> float:
        """距离上一次收到音频块过了多少秒。"""
        return time.monotonic() - self.last_data

    def _watchdog(self):
        backoff = self.STALL
        while not self._closed:
            time.sleep(1.0)
            age = self.data_age()
            if age < self.STALL:
                backoff = self.STALL
                continue
            if age < backoff:
                continue
            log.warning("麦克风 %.0f 秒没有送来数据（%s %s），重新打开", age, self.backend, self.device)
            try:
                self._reopen()
            except Exception as e:  # noqa: BLE001
                log.error("重新打开麦克风失败: %s", e)
            backoff = min(backoff * 2, 60.0)

    def _reopen(self):
        with self._reopen_lock:
            if self._closed:
                return
            self.reopens += 1
            if self.backend == "pulse":
                old, self._proc = self._proc, None
                if old is not None:
                    old.kill()
                self._open_pulse(self._pulse_source)
            else:
                if self.stream is not None:
                    try:
                        self.stream.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self.stream = None
                err = self._open_portaudio()
                if self.stream is None:
                    raise RuntimeError(err)
            log.info("麦克风已重新打开（第 %d 次）", self.reopens)

    def _open_portaudio(self):
        err = None
        try:
            import sounddevice as sd
        except Exception as e:  # noqa: BLE001
            return e
        for sr in (self.target_sr, None):
            try:
                if sr is None:
                    info = sd.query_devices(self.device, "input")
                    sr = int(info["default_samplerate"])
                stream = sd.InputStream(samplerate=sr, channels=1, dtype="int16",
                                        device=self.device, blocksize=int(sr * self.BLOCK),
                                        callback=self._callback)
                stream.start()
                self.stream, self.sr, self.backend = stream, sr, "portaudio"
                return None
            except Exception as e:  # noqa: BLE001
                err = e
                log.debug("PortAudio 以 %s Hz 打开麦克风失败: %s", sr, e)
        return err

    def _open_pulse(self, source: str | None):
        if not pulse_available():
            raise RuntimeError("找不到 PipeWire/PulseAudio 服务或 parec 命令"
                               "（sudo apt install pulseaudio-utils）")
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={self.target_sr}", "--channels=1",
               "--latency-msec=50", "--client-name=ListenToOne", "--stream-name=ListenToOne mic"]
        if source:
            cmd.append(f"--device={source}")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.2)
        if proc.poll() is not None:
            msg = proc.stderr.read().decode("utf-8", "replace").strip()
            raise RuntimeError(f"无法打开 PipeWire/Pulse 麦克风 {source or '(默认)'}: {msg}")
        self._proc = proc
        self.sr, self.backend = self.target_sr, "pulse"
        if source is None:
            self.device = PULSE_PREFIX + (pulse_default_source() or "")
        threading.Thread(target=self._pulse_loop, args=(proc,), daemon=True).start()

    def _pulse_loop(self, proc):
        nbytes = int(self.sr * self.BLOCK) * 2
        buf = b""
        while True:
            data = proc.stdout.read(nbytes - len(buf))
            if not data:
                break
            buf += data
            if len(buf) >= nbytes:
                self._push(np.frombuffer(buf, dtype=np.int16).copy())
                buf = b""
        if self._proc is proc and not self._closed:
            log.error("PipeWire/Pulse 录音进程意外退出（%s），看门狗会重新打开",
                      proc.stderr.read().decode("utf-8", "replace").strip())

    def _callback(self, indata, frames, time_info, status):  # noqa: ARG002
        self._push(indata[:, 0].copy())

    def _push(self, data: np.ndarray):
        self.last_data = time.monotonic()
        self.level = float(np.abs(data.astype(np.float32)).mean()) / 32768.0
        with self._lock:
            if self._recording:
                self._chunks.append(data)
                if self._listener:
                    self._listener(resample(data, self.sr, self.target_sr))
            else:
                self._pre.append(data)

    def start(self, listener=None) -> None:
        """listener(chunk) 会在录音期间收到每个音频块（target_sr，int16），含预录部分。"""
        with self._lock:
            self._gen += 1
            if self._recording:
                # 上一段还在收尾（见 stop 的 tail），把它交给收尾方，新的一段从它的末尾预录开始
                self._handoff = self._chunks
                self._chunks = list(self._chunks[-self._pre.maxlen:])
            else:
                self._chunks = list(self._pre)
            self._recording = True
            self._listener = listener
            if listener:
                for c in self._chunks:
                    listener(resample(c, self.sr, self.target_sr))

    def stop(self, tail: float = 0.0) -> np.ndarray:
        """结束录音。tail>0 时松键后再多收 tail 秒：网络麦克风（RTP 抖动缓冲 + Wi-Fi）
        的声音比按键晚 0.3–0.4 秒才到，立刻截断会把最后一两个字切掉。"""
        with self._lock:
            gen = self._gen
        end = time.monotonic() + max(0.0, tail)
        while time.monotonic() < end and self._gen == gen:
            time.sleep(0.02)
        with self._lock:
            if self._gen != gen:
                # 收尾期间又按下了：上一段在 start() 里交接到了 _handoff
                chunks, self._handoff = self._handoff, []
            else:
                self._recording = False
                self._listener = None
                chunks, self._chunks = self._chunks, []
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
        return resample(audio, self.sr, self.target_sr)

    def cancel(self) -> None:
        with self._lock:
            self._recording = False
            self._listener = None
            self._chunks = []

    @property
    def recording(self) -> bool:
        return self._recording

    def close(self) -> None:
        self._closed = True
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        if self._proc is not None:
            proc, self._proc = self._proc, None
            proc.terminate()
            try:
                proc.wait(2)
            except Exception:  # noqa: BLE001
                proc.kill()


def resample(audio: np.ndarray, sr_from: int, sr_to: int) -> np.ndarray:
    if sr_from == sr_to or audio.size == 0:
        return audio.astype(np.int16)
    n = int(round(audio.size * sr_to / sr_from))
    x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n, endpoint=False)
    return np.interp(x_new, x_old, audio.astype(np.float32)).astype(np.int16)


def save_wav(path: Path | str, audio: np.ndarray, sr: int = TARGET_SR) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(audio.astype(np.int16).tobytes())


def load_wav(path: Path | str) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("只支持 16 位 WAV")
    a = np.frombuffer(raw, dtype=np.int16)
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1).astype(np.int16)
    return a, sr


def load_wav_16k(path: Path | str) -> np.ndarray:
    a, sr = load_wav(path)
    return resample(a, sr, TARGET_SR)


def _default_sink_state() -> tuple[str, str]:
    """(默认输出设备名, 状态 RUNNING/IDLE/SUSPENDED)，查不到返回空字符串。"""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                              timeout=2).stdout.strip()
        out = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True,
                             timeout=2).stdout
    except Exception:  # noqa: BLE001
        return "", ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 5 and parts[1] == sink:
            return sink, parts[-1].strip()
    return sink, ""


def _default_sink_suspended() -> bool:
    return _default_sink_state()[1] == "SUSPENDED"


_last_sink = None


def _note_sink(sink: str, state: str, query_secs: float) -> None:
    """输出设备变了（比如 USB/蓝牙音箱断开、默认输出被切到 HDMI）就写一条日志。"""
    global _last_sink
    if sink != _last_sink:
        log.info("提示音输出设备: %s（%s）", sink or "（查不到默认输出）", state or "?")
        _last_sink = sink
    if not sink:
        log.warning("查不到默认输出设备，提示音可能放不出来（音箱断开了？）")
    if query_secs > 0.5:
        log.warning("查询输出设备状态用了 %.2f 秒，PipeWire 可能卡住了", query_secs)


def wake_padding(sink: str, state: str) -> float:
    """播放前要垫多少秒静音，免得短促的提示音被输出设备“吃掉”。

    - 设备休眠（SUSPENDED）：唤醒要几百毫秒。
    - 蓝牙音箱只要当前没在放声音（IDLE 也算）：PipeWire 要重新开始 A2DP 传输，
      音箱自己的功放也会在安静一阵后关掉，开头约半秒都会被吞掉。实测 IDLE 状态下
      80 ms 的“滴”经常完全听不到。
    """
    if state == "RUNNING":
        return 0.0
    if sink.startswith("bluez_"):
        return 0.6
    if state == "SUSPENDED":
        return 0.4
    return 0.0


def play(audio: np.ndarray, sr: int = TARGET_SR, blocking: bool = False) -> None:
    """播放 int16 单声道音频。有 PipeWire/Pulse 时走 pacat（跟随系统默认输出，
    比如蓝牙音箱），否则用 PortAudio。"""
    audio = np.asarray(audio, dtype=np.int16)
    if pulse_available():
        t0 = time.monotonic()
        sink, state = _default_sink_state()
        q = time.monotonic() - t0
        _note_sink(sink, state, q)
        pad = wake_padding(sink, state)
        if pad:
            audio = np.concatenate([np.zeros(int(sr * pad), np.int16), audio])
        try:
            p = subprocess.Popen(["pacat", "--playback", "--raw", "--format=s16le", f"--rate={sr}",
                                  "--channels=1", "--client-name=ListenToOne"],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE)

            def feed():
                try:
                    _, err = p.communicate(audio.tobytes(), timeout=60)
                    if p.returncode:
                        log.warning("提示音播放失败（输出 %s，pacat 退出码 %s）: %s", sink or "?",
                                    p.returncode, err.decode("utf-8", "replace").strip()[:200])
                except Exception as e:  # noqa: BLE001
                    log.warning("提示音播放超时/出错（输出 %s）: %s", sink or "?", e)
                    p.kill()
            if blocking:
                feed()
            else:
                threading.Thread(target=feed, daemon=True).start()
            return
        except Exception as e:  # noqa: BLE001
            log.debug("pacat 播放失败: %s", e)
    try:
        import sounddevice as sd
        sd.play(audio, sr, blocking=blocking)
    except Exception as e:  # noqa: BLE001
        log.debug("播放失败: %s", e)


def tone(freq: float, dur: float = 0.08, sr: int = 22050, vol: float = 0.25) -> np.ndarray:
    t = np.arange(int(sr * dur)) / sr
    env = np.minimum(1.0, np.minimum(t, dur - t) / 0.01)
    return (np.sin(2 * np.pi * freq * t) * env * vol * 32767).astype(np.int16)


def beep_start():
    play(tone(880), 22050)


def beep_dictate():
    play(np.concatenate([tone(1175, 0.06), np.zeros(600, np.int16), tone(1175, 0.06)]), 22050)


def beep_stop():
    """松开触发键（指令模式）：短促的低音“嘀”。"""
    play(tone(587, 0.06), 22050)


def beep_dictate_stop():
    """松开触发键（听写模式）：两声低音“嘀嘀”。"""
    play(np.concatenate([tone(784, 0.06), np.zeros(600, np.int16), tone(784, 0.06)]), 22050)


def beep_ok():
    play(np.concatenate([tone(660), tone(990)]), 22050)


def beep_short():
    """点按 Ctrl+Alt 太短：一声很轻的低音，提示要按住说话。"""
    play(tone(440, 0.04, vol=0.15), 22050)


def beep_fail():
    play(tone(330, 0.18), 22050)


# ---------------------------------------------------------------- 特征
def trim_silence(audio: np.ndarray, sr: int = TARGET_SR, frame_ms: int = 20,
                 rel_thresh: float = 0.08) -> np.ndarray:
    """按能量裁掉首尾静音。"""
    if audio.size == 0:
        return audio
    x = audio.astype(np.float32)
    n = int(sr * frame_ms / 1000)
    frames = len(x) // n
    if frames < 3:
        return audio
    e = np.sqrt((x[: frames * n].reshape(frames, n) ** 2).mean(axis=1))
    noise = np.percentile(e, 10)
    th = noise + rel_thresh * (e.max() - noise)
    idx = np.where(e > th)[0]
    if idx.size == 0:
        return audio
    a = max(0, idx[0] - 2) * n
    b = min(frames, idx[-1] + 3) * n
    return audio[a:b]


_MEL_CACHE: dict = {}


def _mel_filterbank(n_filters: int, n_fft: int, sr: int) -> np.ndarray:
    key = (n_filters, n_fft, sr)
    if key in _MEL_CACHE:
        return _MEL_CACHE[key]

    def hz2mel(h):
        return 2595 * np.log10(1 + h / 700.0)

    def mel2hz(m):
        return 700 * (10 ** (m / 2595.0) - 1)

    mels = np.linspace(hz2mel(60), hz2mel(sr / 2 * 0.95), n_filters + 2)
    bins = np.floor((n_fft + 1) * mel2hz(mels) / sr).astype(int)
    fb = np.zeros((n_filters, n_fft // 2 + 1))
    for i in range(1, n_filters + 1):
        l, c, r = bins[i - 1], bins[i], bins[i + 1]
        for k in range(l, c):
            fb[i - 1, k] = (k - l) / max(1, c - l)
        for k in range(c, r):
            fb[i - 1, k] = (r - k) / max(1, r - c)
    _MEL_CACHE[key] = fb
    return fb


def mfcc(audio: np.ndarray, sr: int = TARGET_SR, n_mfcc: int = 13, n_filters: int = 26,
         win_ms: float = 25, hop_ms: float = 15) -> np.ndarray:
    """纯 numpy 实现的 MFCC（含倒谱均值方差归一化），返回 (帧数, n_mfcc)。"""
    x = audio.astype(np.float32) / 32768.0
    if x.size < int(sr * win_ms / 1000):
        x = np.pad(x, (0, int(sr * win_ms / 1000) - x.size))
    x = np.append(x[0], x[1:] - 0.97 * x[:-1])
    win = int(sr * win_ms / 1000)
    hop = int(sr * hop_ms / 1000)
    n_frames = 1 + (len(x) - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(n_frames)[:, None]
    frames = x[idx] * np.hamming(win)
    n_fft = 512
    power = (np.abs(np.fft.rfft(frames, n_fft)) ** 2) / n_fft
    fb = _mel_filterbank(n_filters, n_fft, sr)
    feat = np.log(power @ fb.T + 1e-10)
    # DCT-II
    n = np.arange(n_filters)
    dct = np.cos(np.pi / n_filters * (n[None, :] + 0.5) * np.arange(n_mfcc)[:, None])
    c = feat @ dct.T
    c = c[:, 1:]  # 去掉 C0（能量），对音量不敏感
    c = (c - c.mean(axis=0)) / (c.std(axis=0) + 1e-6)
    return c


def features(audio: np.ndarray) -> np.ndarray:
    return mfcc(trim_silence(audio))


def dtw_distance(a: np.ndarray, b: np.ndarray, band: float = 0.35) -> float:
    """带 Sakoe-Chiba 约束的 DTW，帧间用余弦距离，返回按路径长度归一化的平均距离。"""
    n, m = len(a), len(b)
    if n == 0 or m == 0:
        return 1.0
    an = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
    bn = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-9)
    cost = 1.0 - an @ bn.T  # (n, m)，取值 0~2
    w = max(int(band * max(n, m)), abs(n - m) + 1)
    inf = np.inf
    D = np.full((n + 1, m + 1), inf)
    D[0, 0] = 0.0
    for i in range(1, n + 1):
        center = int(i * m / n)
        j0 = max(1, center - w)
        j1 = min(m, center + w)
        prev = D[i - 1]
        row = D[i]
        c = cost[i - 1]
        # 先用上一行求 min(对角, 正上)，再顺序处理左侧依赖
        diag_up = np.minimum(prev[j0 - 1:j1], prev[j0:j1 + 1])
        for k, j in enumerate(range(j0, j1 + 1)):
            best = diag_up[k] if diag_up[k] < row[j - 1] else row[j - 1]
            row[j] = c[j - 1] + best
    return float(D[n, m] / (n + m))
