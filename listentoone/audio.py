"""麦克风录音、WAV 读写、提示音，以及用于样本比对的 MFCC + DTW。"""
from __future__ import annotations

import collections
import logging
import threading
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)
TARGET_SR = 16000


# ---------------------------------------------------------------- 录音
class Recorder:
    """持续打开麦克风流，start()/stop() 之间的音频被保留。

    带 0.3 秒“预录”缓冲，避免按下按键的同时开口导致第一个字被截掉。
    设备不支持 16 kHz 时，以设备默认采样率录制再重采样。
    """

    def __init__(self, device=None, samplerate: int = TARGET_SR, preroll: float = 0.3):
        import sounddevice as sd
        self._sd = sd
        self.device = device if device not in ("", None) else None
        self.target_sr = samplerate
        self._lock = threading.Lock()
        self._recording = False
        self._chunks: list[np.ndarray] = []
        self.level = 0.0
        self.stream = None
        self.sr = samplerate
        for sr in (samplerate, None):
            try:
                if sr is None:
                    info = sd.query_devices(self.device, "input")
                    sr = int(info["default_samplerate"])
                self.stream = sd.InputStream(samplerate=sr, channels=1, dtype="int16",
                                             device=self.device, blocksize=int(sr * 0.05),
                                             callback=self._callback)
                self.sr = sr
                break
            except Exception as e:  # noqa: BLE001
                log.warning("以 %s Hz 打开麦克风失败: %s", sr, e)
        if self.stream is None:
            raise RuntimeError("无法打开麦克风，请检查 input_device 设置（listentoone devices 查看设备）")
        self._pre = collections.deque(maxlen=max(1, int(preroll / 0.05)))
        self.stream.start()
        log.info("麦克风已打开: device=%s, %d Hz", self.device, self.sr)

    def _callback(self, indata, frames, time_info, status):  # noqa: ARG002
        data = indata[:, 0].copy()
        self.level = float(np.abs(data).mean()) / 32768.0
        with self._lock:
            if self._recording:
                self._chunks.append(data)
            else:
                self._pre.append(data)

    def start(self) -> None:
        with self._lock:
            self._chunks = list(self._pre)
            self._recording = True

    def stop(self) -> np.ndarray:
        with self._lock:
            self._recording = False
            chunks, self._chunks = self._chunks, []
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
        return resample(audio, self.sr, self.target_sr)

    def cancel(self) -> None:
        with self._lock:
            self._recording = False
            self._chunks = []

    @property
    def recording(self) -> bool:
        return self._recording

    def close(self) -> None:
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None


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


def play(audio: np.ndarray, sr: int = TARGET_SR, blocking: bool = False) -> None:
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


def beep_ok():
    play(np.concatenate([tone(660), tone(990)]), 22050)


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
