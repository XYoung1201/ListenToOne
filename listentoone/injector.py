"""模拟键盘/鼠标输入。

- PynputInjector：X11 桌面下使用，绝对坐标精确。
- UinputInjector：通过 /dev/uinput 创建虚拟键盘、绝对坐标鼠标和相对鼠标，
  在 Wayland（树莓派 OS Bookworm 默认）和 X11 下都可用。需要 /dev/uinput 写权限（install.sh 会配置）。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time

from . import keys

log = logging.getLogger(__name__)
VIRTUAL_NAME = "ListenToOne virtual"


def session_type() -> str:
    t = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if t in ("wayland", "x11"):
        return t
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "tty"


def detect_screen_size() -> tuple[int, int]:
    for cmd in (["wlr-randr"], ["xrandr", "--current"]):
        if shutil.which(cmd[0]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
                import re
                if cmd[0] == "wlr-randr":
                    m = re.search(r"(\d+)x(\d+) px[^\n]*current", out)
                else:
                    m = re.search(r"current (\d+) x (\d+)", out)
                if m:
                    return int(m.group(1)), int(m.group(2))
            except Exception:  # noqa: BLE001
                pass
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        w, h = r.winfo_screenwidth(), r.winfo_screenheight()
        r.destroy()
        return w, h
    except Exception:  # noqa: BLE001
        return 1920, 1080


BUTTONS = ("left", "right", "middle")


class BaseInjector:
    def key_down(self, name: str): raise NotImplementedError
    def key_up(self, name: str): raise NotImplementedError
    def move(self, x: int, y: int): raise NotImplementedError
    def move_rel(self, dx: int, dy: int): raise NotImplementedError
    def button_down(self, button: str = "left"): raise NotImplementedError
    def button_up(self, button: str = "left"): raise NotImplementedError
    def scroll(self, dy: int, dx: int = 0): raise NotImplementedError
    def position(self) -> tuple[int, int] | None: return None
    def close(self): pass

    # ---- 通用组合
    def tap(self, name: str, delay: float = 0.02):
        self.key_down(name)
        time.sleep(delay)
        self.key_up(name)

    def hotkey(self, combo, delay: float = 0.02):
        names = keys.parse_combo(combo)
        for n in names:
            self.key_down(n)
            time.sleep(delay)
        for n in reversed(names):
            self.key_up(n)
            time.sleep(delay)

    def click(self, button: str = "left", count: int = 1, x=None, y=None):
        if x is not None and y is not None:
            self.move(int(x), int(y))
            time.sleep(0.05)
        for _ in range(max(1, int(count))):
            self.button_down(button)
            time.sleep(0.03)
            self.button_up(button)
            time.sleep(0.06)

    def type_text(self, text: str, interval: float = 0.01):
        """ASCII 逐键输入；含中文等字符时优先 wtype/xdotool，否则走剪贴板粘贴。"""
        if all(32 <= ord(c) < 127 or c in "\n\t" for c in text):
            for c in text:
                self._type_ascii(c)
                time.sleep(interval)
            return
        if self._type_unicode_external(text):
            return
        if paste_via_clipboard(text):
            time.sleep(0.1)
            self.hotkey("ctrl+v")
            return
        log.error("无法输入非 ASCII 文本（请安装 wtype 或 wl-clipboard / xclip）")

    def _type_ascii(self, c: str):
        if c == "\n":
            return self.tap("enter")
        if c == "\t":
            return self.tap("tab")
        if c == " ":
            return self.tap("space")
        if c.isupper():
            return self.hotkey(["shift_l", c.lower()], 0.005)
        if c in keys.SHIFTED:
            return self.hotkey(["shift_l", keys.SHIFTED[c]], 0.005)
        self.tap(c, 0.005)

    def _type_unicode_external(self, text: str) -> bool:
        st = session_type()
        cmd = None
        if st == "wayland" and _xwayland_window_focused():
            # wtype 自定义键表对 Xwayland 窗口无效（会打出乱码），X11 窗口用 xdotool
            cmd = ["xdotool", "type", "--delay", "10", text]
        elif st == "wayland" and shutil.which("wtype"):
            # wtype 按出现顺序给字符分配键码，第一个字符总是分到 evdev 键码 1（Esc）。
            # Chromium 看到 code=Escape 的按键不会输入文字，于是第一个字被吞
            # （影视搜索框实测“庆余年第二季”→“余年第二季”，按键记录为 key=庆 code=Escape）。
            # 先“松开”一个用不到的 F24 占掉键码 1（只有 keyup，不触发任何操作），正文从键码 2 开始。
            # “--” 防止以 - 开头的文本被当成参数。
            cmd = ["wtype", "-p", "F24", "--", text]
        elif st == "x11" and shutil.which("xdotool"):
            cmd = ["xdotool", "type", "--delay", "10", text]
        if cmd:
            try:
                subprocess.run(cmd, timeout=30, check=True)
                return True
            except Exception as e:  # noqa: BLE001
                log.debug("外部输入命令失败: %s", e)
        return False

    def release_all(self):
        for n in keys.MODIFIER_NAMES:
            try:
                self.key_up(n)
            except Exception:  # noqa: BLE001
                pass


def _xwayland_window_focused() -> bool:
    """Wayland 下当前焦点是否是 Xwayland（X11）窗口。原生 Wayland 窗口获得焦点时
    Xwayland 里没有焦点窗口，xdotool getwindowfocus 会失败。"""
    if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
        return False
    try:
        return subprocess.run(["xdotool", "getwindowfocus"], capture_output=True,
                              timeout=2).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def paste_via_clipboard(text: str) -> bool:
    st = session_type()
    candidates = []
    if st == "wayland" and shutil.which("wl-copy"):
        candidates.append(["wl-copy"])
    if shutil.which("xclip"):
        candidates.append(["xclip", "-selection", "clipboard"])
    if shutil.which("xsel"):
        candidates.append(["xsel", "-ib"])
    for cmd in candidates:
        try:
            subprocess.run(cmd, input=text.encode("utf-8"), timeout=5, check=True)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


# ------------------------------------------------------------------ pynput
class PynputInjector(BaseInjector):
    def __init__(self):
        from pynput import keyboard, mouse
        self.kb = keyboard.Controller()
        self.ms = mouse.Controller()
        self._Button = mouse.Button

    def key_down(self, name):
        self.kb.press(keys.to_pynput(name))

    def key_up(self, name):
        self.kb.release(keys.to_pynput(name))

    def move(self, x, y):
        self.ms.position = (int(x), int(y))

    def move_rel(self, dx, dy):
        self.ms.move(int(dx), int(dy))

    def _btn(self, b):
        return getattr(self._Button, b if b in BUTTONS else "left")

    def button_down(self, button="left"):
        self.ms.press(self._btn(button))

    def button_up(self, button="left"):
        self.ms.release(self._btn(button))

    def scroll(self, dy, dx=0):
        self.ms.scroll(int(dx), int(dy))

    def position(self):
        return tuple(int(v) for v in self.ms.position)

    def type_text(self, text, interval=0.01):
        try:
            self.kb.type(text)
        except Exception:  # noqa: BLE001
            super().type_text(text, interval)


# ------------------------------------------------------------------ uinput
class UinputInjector(BaseInjector):
    def __init__(self, screen_w: int = 0, screen_h: int = 0):
        from evdev import AbsInfo, UInput, ecodes as e
        self.e = e
        if not screen_w or not screen_h:
            screen_w, screen_h = detect_screen_size()
        self.w, self.h = int(screen_w), int(screen_h)
        self.kbd = UInput({e.EV_KEY: keys.evdev_all_codes()}, name=f"{VIRTUAL_NAME} keyboard")
        btns = [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE]
        self.abs = UInput({
            e.EV_KEY: btns,
            e.EV_ABS: [(e.ABS_X, AbsInfo(0, 0, self.w - 1, 0, 0, 0)),
                       (e.ABS_Y, AbsInfo(0, 0, self.h - 1, 0, 0, 0))],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL],
        }, name=f"{VIRTUAL_NAME} tablet")
        self.rel = UInput({e.EV_KEY: btns, e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL]},
                          name=f"{VIRTUAL_NAME} mouse")
        self._pos: tuple[int, int] | None = None
        time.sleep(0.6)  # 给合成器时间识别新设备
        log.info("uinput 虚拟设备已创建，屏幕 %dx%d", self.w, self.h)

    def _key(self, name, value):
        code = keys.to_evdev(name)
        if code is None:
            raise ValueError(f"未知按键: {name}")
        self.kbd.write(self.e.EV_KEY, code, value)
        self.kbd.syn()

    def key_down(self, name):
        self._key(name, 1)

    def key_up(self, name):
        self._key(name, 0)

    def move(self, x, y):
        x = max(0, min(self.w - 1, int(x)))
        y = max(0, min(self.h - 1, int(y)))
        self.abs.write(self.e.EV_ABS, self.e.ABS_X, x)
        self.abs.write(self.e.EV_ABS, self.e.ABS_Y, y)
        self.abs.syn()
        self._pos = (x, y)

    def move_rel(self, dx, dy):
        self.rel.write(self.e.EV_REL, self.e.REL_X, int(dx))
        self.rel.write(self.e.EV_REL, self.e.REL_Y, int(dy))
        self.rel.syn()
        self._pos = None

    def _btn_code(self, b):
        return {"left": self.e.BTN_LEFT, "right": self.e.BTN_RIGHT,
                "middle": self.e.BTN_MIDDLE}.get(b, self.e.BTN_LEFT)

    def _dev(self):
        return self.abs if self._pos is not None else self.rel

    def button_down(self, button="left"):
        d = self._dev()
        d.write(self.e.EV_KEY, self._btn_code(button), 1)
        d.syn()

    def button_up(self, button="left"):
        d = self._dev()
        d.write(self.e.EV_KEY, self._btn_code(button), 0)
        d.syn()

    def scroll(self, dy, dx=0):
        d = self._dev()
        if dy:
            d.write(self.e.EV_REL, self.e.REL_WHEEL, int(dy))
        if dx:
            d.write(self.e.EV_REL, self.e.REL_HWHEEL, int(dx))
        d.syn()

    def position(self):
        return self._pos

    def close(self):
        for d in (self.kbd, self.abs, self.rel):
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass


def create_injector(settings: dict) -> BaseInjector:
    choice = (settings.get("input_backend") or "auto").lower()
    if choice == "auto":
        choice = "pynput" if session_type() == "x11" else "uinput"
    if choice == "pynput":
        try:
            return PynputInjector()
        except Exception as e:  # noqa: BLE001
            log.warning("pynput 不可用（%s），改用 uinput", e)
    return UinputInjector(settings.get("screen_width", 0), settings.get("screen_height", 0))
