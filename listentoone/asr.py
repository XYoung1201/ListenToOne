"""基于 Vosk 的离线中文语音识别。

每段语音会跑两遍：
  1. 自由识别：得到听到的任意文字；
  2. 语法约束识别：只允许输出候选项（及别名）之一，准确率更高。
两者结果都交给 matcher 打分，取较好者。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)


def _clean(text: str) -> str:
    text = text.replace("[unk]", "")
    # Vosk 中文结果以空格分词，去掉汉字之间的空格
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text).strip()


def grammar_phrase(text: str) -> str:
    """把短语切成单字（中文）/单词（英文），提高在模型词表中命中的概率。"""
    tokens = []
    for part in re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9']+", text):
        tokens.append(part.lower())
    return " ".join(tokens)


class Recognizer:
    def __init__(self, model_path: str, sample_rate: int = 16000):
        p = Path(model_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(
                f"找不到 Vosk 模型: {p}\n请运行 install.sh，或从 https://alphacephei.com/vosk/models "
                f"下载 vosk-model-small-cn-0.22 并在设置中填写 model_path")
        import vosk
        vosk.SetLogLevel(-1)
        log.info("加载 Vosk 模型: %s", p)
        self.model = vosk.Model(str(p))
        self.sr = sample_rate
        self._vosk = vosk

    def _run(self, rec, audio: np.ndarray) -> dict:
        rec.SetWords(True)
        data = audio.astype(np.int16).tobytes()
        step = 8000
        for i in range(0, len(data), step):
            rec.AcceptWaveform(data[i:i + step])
        res = json.loads(rec.FinalResult())
        words = res.get("result", [])
        conf = float(np.mean([w.get("conf", 1.0) for w in words])) if words else 0.0
        return {"text": _clean(res.get("text", "")), "conf": conf}

    def recognize(self, audio: np.ndarray, phrases: list[str] | None = None) -> dict:
        """返回 {'free': str, 'grammar': str, 'grammar_conf': float}"""
        out = {"free": "", "grammar": "", "grammar_conf": 0.0}
        if audio.size < self.sr * 0.15:
            return out
        out["free"] = self._run(self._vosk.KaldiRecognizer(self.model, self.sr), audio)["text"]
        if phrases:
            g = sorted({grammar_phrase(p) for p in phrases if grammar_phrase(p)})
            if g:
                try:
                    rec = self._vosk.KaldiRecognizer(self.model, self.sr,
                                                     json.dumps(g + ["[unk]"], ensure_ascii=False))
                    r = self._run(rec, audio)
                    out["grammar"], out["grammar_conf"] = r["text"], r["conf"]
                except Exception as e:  # noqa: BLE001  大模型不支持动态语法
                    log.debug("语法识别不可用: %s", e)
        return out
