"""基于 Vosk 的离线中文语音识别。

每段语音会跑两遍：
  1. 自由识别：得到听到的任意文字；
  2. 语法约束识别：只允许输出候选项（及别名）之一，准确率更高。
两者结果都交给 matcher 打分，取较好者。
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)


def _clean(text: str) -> str:
    text = text.replace("[unk]", "")
    # Vosk 中文结果以空格分词，去掉汉字之间的空格
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text).strip()


def grammar_phrase(text: str, in_vocab=None, max_len: int = 8) -> str:
    """把短语切成模型词表里的词，供约束语法使用。

    不提供 in_vocab 时切成单字（中文）/单词（英文）。
    提供 in_vocab(word)->bool 时按词表做正向最大匹配：Vosk 中文模型里很多字
    只作为词的一部分存在（例如有“浏览器”却没有单字“浏”），逐字切分会被丢掉。
    """
    tokens = []
    for part in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9']+", text):
        if not re.match(r"[\u4e00-\u9fff]", part):
            w = part.lower()
            if in_vocab is None or in_vocab(w):
                tokens.append(w)
            continue
        if in_vocab is None:
            tokens.extend(part)
            continue
        i = 0
        while i < len(part):
            for n in range(min(max_len, len(part) - i), 0, -1):
                w = part[i:i + n]
                if in_vocab(w):
                    tokens.append(w)
                    i += n
                    break
            else:
                i += 1  # 词表里没有这个字，跳过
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
        self._vocab_cache: dict[str, bool] = {}

    def _in_vocab(self, word: str) -> bool:
        hit = self._vocab_cache.get(word)
        if hit is None:
            try:
                hit = self.model.vosk_model_find_word(word) >= 0
            except Exception:  # noqa: BLE001  旧版 vosk 没有该接口：按单字处理
                hit = len(word) == 1 or word.isascii()
            self._vocab_cache[word] = hit
        return hit

    def _run(self, rec, audio: np.ndarray) -> dict:
        rec.SetWords(True)
        data = audio.astype(np.int16).tobytes()
        step = 8000
        for i in range(0, len(data), step):
            rec.AcceptWaveform(data[i:i + step])
        return self._final(rec)

    @staticmethod
    def _final(rec) -> dict:
        res = json.loads(rec.FinalResult())
        words = res.get("result", [])
        conf = float(np.mean([w.get("conf", 1.0) for w in words])) if words else 0.0
        return {"text": _clean(res.get("text", "")), "conf": conf}

    def live(self) -> LiveDecoder:
        """边录边识别的自由识别器：松开按键时只剩最后一点音频要解码。"""
        return LiveDecoder(self._vosk.KaldiRecognizer(self.model, self.sr), self._final)

    def recognize(self, audio: np.ndarray, phrases: list[str] | None = None,
                  live: LiveDecoder | None = None) -> dict:
        """返回 {'free': str, 'grammar': str, 'grammar_conf': float}

        live: 录音期间已在喂数据的 LiveDecoder；提供时自由识别直接取它的结果。
        """
        out = {"free": "", "grammar": "", "grammar_conf": 0.0}
        if audio.size < self.sr * 0.15:
            if live:
                live.cancel()
            return out
        g = []
        if phrases:
            g = sorted({t for t in (grammar_phrase(p, self._in_vocab) for p in phrases) if t})

        def grammar_pass():
            try:
                rec = self._vosk.KaldiRecognizer(self.model, self.sr,
                                                 json.dumps(g + ["[unk]"], ensure_ascii=False))
                r = self._run(rec, audio)
                out["grammar"], out["grammar_conf"] = r["text"], r["conf"]
            except Exception as e:  # noqa: BLE001  大模型不支持动态语法
                log.debug("语法识别不可用: %s", e)

        th = None
        if g:
            th = threading.Thread(target=grammar_pass, daemon=True)
            th.start()
        if live is not None:
            out["free"] = live.finish()["text"]
        else:
            out["free"] = self._run(self._vosk.KaldiRecognizer(self.model, self.sr), audio)["text"]
        if th:
            th.join()
        return out


class LiveDecoder:
    """在后台线程里把录音块喂给 Vosk，不阻塞录音回调。"""

    def __init__(self, rec, final):
        rec.SetWords(True)
        self._rec = rec
        self._final = final
        self._q: queue.Queue = queue.Queue()
        self._result: dict | None = None
        self._done = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def feed(self, chunk: np.ndarray) -> None:
        self._q.put(chunk.astype(np.int16).tobytes())

    def _loop(self):
        try:
            while True:
                data = self._q.get()
                if data is None:
                    self._result = self._final(self._rec)
                    return
                if data is False:
                    return
                self._rec.AcceptWaveform(data)
        except Exception as e:  # noqa: BLE001
            log.warning("实时识别出错: %s", e)
        finally:
            self._done.set()

    def finish(self, timeout: float = 15) -> dict:
        self._q.put(None)
        self._done.wait(timeout)
        return self._result or {"text": "", "conf": 0.0}

    def cancel(self) -> None:
        self._q.put(False)
