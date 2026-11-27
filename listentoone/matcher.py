"""把识别结果与候选项匹配：拼音模糊匹配 + 录音样本 DTW 比对。"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import numpy as np

from . import audio as audio_mod

log = logging.getLogger(__name__)

try:
    from rapidfuzz import fuzz as _fuzz

    def _ratio(a: str, b: str) -> float:
        return _fuzz.ratio(a, b) / 100.0

    def _partial(a: str, b: str) -> float:
        return _fuzz.partial_ratio(a, b) / 100.0
except ImportError:  # pragma: no cover
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b).ratio()

    def _partial(a: str, b: str) -> float:
        if len(a) > len(b):
            a, b = b, a
        if not a:
            return 0.0
        best = 0.0
        for i in range(0, len(b) - len(a) + 1):
            best = max(best, SequenceMatcher(None, a, b[i:i + len(a)]).ratio())
        return best


def to_pinyin(text: str) -> list[str]:
    """'打开 Chrome 2' -> ['da', 'kai', 'chrome', '2']"""
    from pypinyin import Style, lazy_pinyin
    out: list[str] = []
    for tok in lazy_pinyin(text, style=Style.NORMAL, errors=lambda s: list(s)):
        tok = tok.strip().lower()
        for t in re.findall(r"[a-z0-9]+", tok):
            out.append(t)
    return out


def pinyin_string(text: str) -> str:
    return " ".join(to_pinyin(text))


_FUZZY_RULES = [
    (re.compile(r"^zh"), "z"), (re.compile(r"^ch"), "c"), (re.compile(r"^sh"), "s"),
    (re.compile(r"^l(?=[aeiouv])"), "n"), (re.compile(r"^f(?=[aeiou])"), "h"),
    (re.compile(r"^r(?=[aeiou])"), "l"),
    (re.compile(r"ing$"), "in"), (re.compile(r"eng$"), "en"), (re.compile(r"ang$"), "an"),
]


def fuzzy_syllable(s: str) -> str:
    for pat, rep in _FUZZY_RULES:
        s = pat.sub(rep, s)
    return s


def normalize_syllables(syls: list[str], fuzzy: bool) -> str:
    if fuzzy:
        syls = [fuzzy_syllable(s) for s in syls]
    return " ".join(syls)


def option_phrases(option: dict) -> list[str]:
    phrases = [option.get("name", "")]
    phrases += [a for a in option.get("aliases", []) if a]
    return [p for p in phrases if p.strip()]


def option_pinyins(option: dict) -> list[list[str]]:
    """候选项的全部拼音形式：手填拼音（可修正多音字）、名称、别名。"""
    res = []
    manual = option.get("pinyin", "")
    if manual and manual.strip():
        for alt in re.split(r"[|,，;；]", manual):
            syl = re.findall(r"[a-z0-9]+", alt.lower())
            if syl:
                res.append(syl)
    for p in option_phrases(option):
        res.append(to_pinyin(p))
    return [r for r in res if r]


_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h",
             "j", "q", "x", "r", "z", "c", "s", "y", "w")
_SIMILAR_INITIALS = [{"b", "p"}, {"d", "t"}, {"g", "k"}, {"j", "q", "x"}, {"z", "c", "s"},
                     {"zh", "ch", "sh"}, {"y", ""}, {"w", ""}]


def _split(s: str) -> tuple[str, str]:
    for ini in _INITIALS:
        if s.startswith(ini) and len(s) > len(ini):
            return ini, s[len(ini):]
    return "", s


def syllable_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ia, fa = _split(a)
    ib, fb = _split(b)
    if ia == ib:
        i_sim = 1.0
    elif any(ia in g and ib in g for g in _SIMILAR_INITIALS):
        i_sim = 0.5
    else:
        i_sim = 0.0
    f_sim = 1.0 if fa == fb else _ratio(fa, fb) * 0.8
    return 0.4 * i_sim + 0.6 * f_sim


def _align(heard: list[str], target: list[str], semi_global: bool) -> float:
    """音节级加权编辑距离。semi_global=True 时 heard 两端多出的音节不计代价。"""
    n, m = len(heard), len(target)
    D = np.zeros((n + 1, m + 1))
    D[0, :] = np.arange(m + 1)
    D[:, 0] = 0 if semi_global else np.arange(n + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            sub = D[i - 1, j - 1] + (1.0 - syllable_similarity(heard[i - 1], target[j - 1]))
            D[i, j] = min(sub, D[i - 1, j] + 1.0, D[i, j - 1] + 1.0)
    dist = D[1:, m].min() if semi_global else D[n, m]
    denom = m if semi_global else max(n, m)
    return max(0.0, 1.0 - dist / max(denom, 1))


def text_similarity(heard: list[str], target: list[str], fuzzy: bool = True) -> float:
    if not heard or not target:
        return 0.0
    if fuzzy:
        heard = [fuzzy_syllable(x) for x in heard]
        target = [fuzzy_syllable(x) for x in target]
    score = _align(heard, target, semi_global=False)
    # 说了多余的字，例如“帮我打开浏览器”：目标出现在中间即可，但稍打折扣
    if len(heard) > len(target):
        extra = len(heard) - len(target)
        penalty = 0.92 if extra <= 2 else (0.85 if extra <= 4 else 0.75)
        score = max(score, penalty * _align(heard, target, semi_global=True))
    return float(min(1.0, score))


# ---------------------------------------------------------------- 样本比对
class SampleBank:
    """缓存每个录音样本的 MFCC 特征。"""

    def __init__(self):
        self._cache: dict[str, tuple[float, np.ndarray]] = {}

    def feature(self, path) -> np.ndarray | None:
        import os
        p = str(path)
        try:
            mt = os.path.getmtime(p)
        except OSError:
            return None
        hit = self._cache.get(p)
        if hit and hit[0] == mt:
            return hit[1]
        try:
            f = audio_mod.features(audio_mod.load_wav_16k(p))
        except Exception as e:  # noqa: BLE001
            log.warning("读取样本失败 %s: %s", p, e)
            return None
        self._cache[p] = (mt, f)
        return f


def audio_scores(query: np.ndarray, options: list[dict], bank: SampleBank, cfg) -> dict[str, float]:
    """返回 {option_id: 0~1 的相似度}；没有样本的选项不出现在结果中。"""
    if query.size < 1600:
        return {}
    qf = audio_mod.features(query)
    dists: dict[str, float] = {}
    for o in options:
        best = None
        for rel in o.get("samples", []):
            f = bank.feature(cfg.sample_path(rel))
            if f is None:
                continue
            d = audio_mod.dtw_distance(qf, f)
            best = d if best is None else min(best, d)
        if best is not None:
            dists[o["id"]] = best
    if not dists:
        return {}
    d_min = min(dists.values())
    out = {}
    for oid, d in dists.items():
        # 绝对项：同一个词的平均余弦距离一般 < 0.35；相对项：和最佳样本差距越大越低
        absolute = float(np.clip(1.0 - (d - 0.25) / 0.45, 0.0, 1.0))
        relative = float(np.exp(-4.0 * (d / max(d_min, 1e-6) - 1.0)))
        out[oid] = absolute * (0.5 + 0.5 * relative)
    return out


# ---------------------------------------------------------------- 综合
@dataclass
class Match:
    option: dict
    score: float
    text_score: float
    audio_score: float | None
    detail: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.option.get("name", "")


def rank(options: list[dict], heard: dict, query_audio: np.ndarray | None, cfg,
         bank: SampleBank | None = None) -> list[Match]:
    """heard: Recognizer.recognize() 的结果，或 {'free': '文字'}"""
    s = cfg.settings
    fuzzy = bool(s.get("fuzzy_pinyin", True))
    wt = float(s.get("text_weight", 0.6))
    wa = float(s.get("audio_weight", 0.4))
    free = heard.get("free", "") or ""
    gram = heard.get("grammar", "") or ""
    gconf = float(heard.get("grammar_conf", 0.0) or 0.0)
    free_py = to_pinyin(free)
    gram_py = to_pinyin(gram)

    a_scores = {}
    if query_audio is not None and wa > 0:
        a_scores = audio_scores(query_audio, options, bank or SampleBank(), cfg)

    results = []
    for o in options:
        t_free = max((text_similarity(free_py, py, fuzzy) for py in option_pinyins(o)), default=0.0)
        t_gram = max((text_similarity(gram_py, py, fuzzy) for py in option_pinyins(o)), default=0.0)
        t_gram *= 0.6 + 0.4 * gconf
        t = max(t_free, t_gram)
        a = a_scores.get(o["id"])
        if not free and not gram:
            score = 0.9 * a if a is not None else 0.0
        elif a is None:
            score = t
        else:
            # 录音样本用来在文字含糊时拉开差距；文字已很确定时不被样本拖低太多
            score = max((wt * t + wa * a) / max(wt + wa, 1e-6), 0.9 * t)
        results.append(Match(o, score, t, a, {"free": t_free, "grammar": t_gram}))
    results.sort(key=lambda m: m.score, reverse=True)
    return results
