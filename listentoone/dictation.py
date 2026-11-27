"""听写（按住 Ctrl+Alt 说话 -> 文字输入到当前窗口）。

使用 sherpa-onnx + SenseVoice-Small（int8）离线模型：中英日韩粤，自带标点和数字规整
（“三点” -> “3点”）。树莓派 5 上 4 线程识别 10 秒语音约 0.4 秒，常驻内存约 400 MB。
模型由 install.sh 下载到 ~/.local/share/listentoone/models/。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SENSE_VOICE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
MODEL_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{SENSE_VOICE}.tar.bz2"


class Dictation:
    """后台加载模型；load 完成前调用 transcribe 会等待。"""

    def __init__(self, model_dir: str, threads: int = 4, language: str = "auto"):
        self.model_dir = Path(model_dir).expanduser()
        self.threads = max(1, int(threads))
        self.language = language or "auto"
        self._rec = None
        self.error: str | None = None
        self._ready = threading.Event()
        self._lock = threading.Lock()  # 一个 OfflineRecognizer 同时只解码一路
        threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        try:
            model = self.model_dir / "model.int8.onnx"
            if not model.exists():
                model = self.model_dir / "model.onnx"
            tokens = self.model_dir / "tokens.txt"
            if not model.exists() or not tokens.exists():
                raise FileNotFoundError(f"找不到听写模型 {self.model_dir}（重新运行 install.sh，或从 {MODEL_URL} "
                                        "下载解压后在设置里填写 dictation_model）")
            import sherpa_onnx
            t = time.time()
            self._rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model), tokens=str(tokens), num_threads=self.threads,
                language=self.language, use_itn=True)
            log.info("听写模型已加载（%.1fs）: %s", time.time() - t, self.model_dir.name)
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            log.error("听写不可用: %s", e)
        finally:
            self._ready.set()

    @property
    def available(self) -> bool:
        return self._rec is not None

    def transcribe(self, clip: np.ndarray, sr: int = 16000) -> str:
        self._ready.wait(60)
        if self._rec is None:
            raise RuntimeError(self.error or "听写模型未加载")
        if clip.size < sr * 0.2:
            return ""
        a = clip.astype(np.float32) / 32768.0
        with self._lock:
            s = self._rec.create_stream()
            s.accept_waveform(sr, a)
            self._rec.decode_stream(s)
            return s.result.text.strip()
