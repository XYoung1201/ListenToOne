"""配置文件读写。

默认位置：~/.config/listentoone/config.json
录音样本：~/.config/listentoone/samples/*.wav
"""
from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("LISTENTOONE_HOME",
                                 Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "listentoone"))
CONFIG_FILE = CONFIG_DIR / "config.json"
SAMPLES_DIR = CONFIG_DIR / "samples"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "listentoone"
MODELS_DIR = DATA_DIR / "models"

DEFAULT_SETTINGS = {
    # Vosk 模型目录（install.sh 会下载 vosk-model-small-cn-0.22）
    "model_path": str(MODELS_DIR / "vosk-model-small-cn-0.22"),
    # 按住哪个键说话：ctrl（左右均可）/ ctrl_l / ctrl_r / alt / super / f12 ...
    "trigger_key": "ctrl",
    # 按住超过这么久（秒）才算“说话”，用于和 Ctrl+C 这类快捷键区分
    "min_hold": 0.35,
    # 匹配得分低于此值则不执行（0~1）
    "min_score": 0.65,
    # 第一名至少要比第二名高出多少才执行，避免含糊时误触发
    "min_margin": 0.05,
    # 文字（拼音）得分与录音样本得分的权重
    "text_weight": 0.6,
    "audio_weight": 0.4,
    # 模糊拼音：zh/z、ch/c、sh/s、n/l、ing/in、eng/en、ang/an 视为相同
    "fuzzy_pinyin": True,
    # 使用候选项列表约束识别（显著提高命中率）
    "use_grammar": True,
    # 麦克风设备（sounddevice 的设备名或编号），null 表示系统默认
    "input_device": None,
    "sample_rate": 16000,
    # 监听按键的后端：auto / pynput（X11）/ evdev（Wayland 或无桌面）
    "listen_backend": "auto",
    # 模拟输入的后端：auto / pynput（X11）/ uinput（Wayland/X11 通用）
    "input_backend": "auto",
    # uinput 绝对坐标映射所用的屏幕尺寸，0 表示自动检测
    "screen_width": 0,
    "screen_height": 0,
    # 识别开始/结束时的提示音和桌面通知
    "beep": True,
    "notify": True,
    # 听写：按住 trigger_key + dictation_key（默认 Ctrl+Alt）说话，识别出的文字输入到当前窗口
    "dictation_enabled": True,
    "dictation_key": "alt",
    # 高精度识别模型（sherpa-onnx SenseVoice），install.sh 会下载
    "dictation_model": str(MODELS_DIR / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"),
    "dictation_threads": 4,
    # 识别语言：auto / zh / en / ja / ko / yue
    "dictation_language": "auto",
    # 投影仪 HDMI-CEC：树莓派 5 的 HDMI0=0、HDMI1=1；投影仪/电视的逻辑地址一般是 0
    "cec_device": 1,
    "cec_address": 0,
    # 服务启动时自动执行 cec-ctl --playback 注册（重启后必须重新注册）
    "cec_init": True,
    # 局域网网页编辑器（语音服务运行时开启）：http(s)://树莓派IP:端口/
    "web_enabled": True,
    "web_port": 8765,
    # 用 https（自签名证书）。浏览器只在 https 下允许网页录音
    "web_https": False,
    # 网页密码（用户名任意），留空则首次启动时自动生成
    "web_password": "",
}

EXAMPLE_OPTIONS = [
    {
        "name": "打开浏览器",
        "pinyin": "",
        "aliases": ["浏览器", "上网"],
        "samples": [],
        "enabled": True,
        "actions": [
            {"type": "open_url", "url": "https://www.bing.com"},
        ],
    },
    {
        "name": "打开终端",
        "pinyin": "",
        "aliases": ["终端", "命令行"],
        "samples": [],
        "enabled": True,
        "actions": [
            {"type": "run", "command": "lxterminal || x-terminal-emulator"},
        ],
    },
    {
        "name": "复制粘贴",
        "pinyin": "",
        "aliases": [],
        "samples": [],
        "enabled": True,
        "actions": [
            {"type": "hotkey", "keys": "ctrl+c"},
            {"type": "delay", "seconds": 0.2},
            {"type": "hotkey", "keys": "ctrl+v"},
        ],
    },
]


def new_option(name: str = "新选项") -> dict:
    return {"id": uuid.uuid4().hex[:8], "name": name, "pinyin": "", "aliases": [],
            "samples": [], "enabled": True, "actions": []}


class Config:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else CONFIG_FILE
        self.settings: dict = copy.deepcopy(DEFAULT_SETTINGS)
        self.options: list[dict] = []
        self._mtime = 0.0
        self._lock = threading.RLock()

    @property
    def samples_dir(self) -> Path:
        return self.path.parent / "samples"

    def load(self) -> "Config":
        with self._lock:
            if not self.path.exists():
                self.settings = copy.deepcopy(DEFAULT_SETTINGS)
                self.options = [dict(new_option(o["name"]), **copy.deepcopy(o)) for o in EXAMPLE_OPTIONS]
                self.save()
                return self
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.settings = copy.deepcopy(DEFAULT_SETTINGS)
            self.settings.update(data.get("settings", {}))
            self.options = []
            for o in data.get("options", []):
                base = new_option()
                base.update(o)
                if not base.get("id"):
                    base["id"] = uuid.uuid4().hex[:8]
                self.options.append(base)
            self._mtime = self.path.stat().st_mtime
            return self

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.samples_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"settings": self.settings, "options": self.options},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self._mtime = self.path.stat().st_mtime

    def changed_on_disk(self) -> bool:
        try:
            return self.path.stat().st_mtime != self._mtime
        except FileNotFoundError:
            return False

    def sample_path(self, rel: str) -> Path:
        p = Path(rel).expanduser()
        return p if p.is_absolute() else self.path.parent / p

    def new_sample_relpath(self, option: dict) -> str:
        self.samples_dir.mkdir(parents=True, exist_ok=True)
        return f"samples/{option['id']}_{uuid.uuid4().hex[:6]}.wav"

    def enabled_options(self) -> list[dict]:
        return [o for o in self.options if o.get("enabled", True) and o.get("name")]
