"""全局键盘/鼠标事件源 + 按住说话（Push-to-talk）+ 宏录制。

事件统一为 dict：
    {"e": "key_down"/"key_up", "key": name}
    {"e": "btn_down"/"btn_up", "button": "left", "x": int|None, "y": int|None}
    {"e": "move", "x": int, "y": int}          # 绝对坐标（X11/pynput）
    {"e": "rmove", "dx": int, "dy": int}       # 相对移动（evdev）
    {"e": "scroll", "dx": int, "dy": int}
"""
from __future__ import annotations

import logging
import select
import threading
import time
from typing import Callable

from . import keys
from .injector import VIRTUAL_NAME, session_type

log = logging.getLogger(__name__)
Callback = Callable[[dict], None]


class InputSource:
    def start(self, cb: Callback): raise NotImplementedError
    def stop(self): pass


class PynputSource(InputSource):
    def __init__(self, with_mouse_motion: bool = False):
        self.with_motion = with_mouse_motion
        self._kl = self._ml = None
        self._down: set[str] = set()

    def start(self, cb):
        from pynput import keyboard, mouse

        def on_press(k, *_):
            n = keys.from_pynput(k) or "unknown"
            if n in self._down:
                return  # 自动连发
            self._down.add(n)
            cb({"e": "key_down", "key": n})

        def on_release(k, *_):
            n = keys.from_pynput(k) or "unknown"
            self._down.discard(n)
            cb({"e": "key_up", "key": n})

        def on_click(x, y, button, pressed, *_):
            cb({"e": "btn_down" if pressed else "btn_up", "button": button.name,
                "x": int(x), "y": int(y)})

        def on_scroll(x, y, dx, dy, *_):
            cb({"e": "scroll", "dx": int(dx), "dy": int(dy), "x": int(x), "y": int(y)})

        def on_move(x, y, *_):
            cb({"e": "move", "x": int(x), "y": int(y)})

        self._kl = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._ml = mouse.Listener(on_click=on_click, on_scroll=on_scroll,
                                  on_move=on_move if self.with_motion else None)
        self._kl.start()
        self._ml.start()

    def stop(self):
        for l in (self._kl, self._ml):
            if l:
                l.stop()


class EvdevSource(InputSource):
    """直接读取 /dev/input/event*，Wayland 与无桌面环境都能用（用户需在 input 组）。"""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._devs = {}

    def _scan(self):
        import evdev
        from evdev import ecodes as e
        seen = set()
        for path in evdev.list_devices():
            seen.add(path)
            if path in self._devs:
                continue
            try:
                d = evdev.InputDevice(path)
            except OSError:
                continue
            if d.name.startswith(VIRTUAL_NAME):
                d.close()
                continue
            caps = d.capabilities()
            if e.EV_KEY in caps or e.EV_REL in caps:
                self._devs[path] = d
                log.debug("监听设备: %s (%s)", d.name, path)
            else:
                d.close()
        for path in list(self._devs):
            if path not in seen:
                self._devs.pop(path).close()
        if not self._devs:
            log.warning("没有可读的输入设备，请确认当前用户在 input 组（sudo usermod -aG input $USER 后重新登录）")

    def start(self, cb):
        self._thread = threading.Thread(target=self._loop, args=(cb,), daemon=True)
        self._thread.start()

    def _loop(self, cb):
        from evdev import ecodes as e
        btn_map = {e.BTN_LEFT: "left", e.BTN_RIGHT: "right", e.BTN_MIDDLE: "middle"}
        last_scan = 0.0
        while not self._stop.is_set():
            if time.time() - last_scan > 3:
                self._scan()
                last_scan = time.time()
            if not self._devs:
                time.sleep(1)
                continue
            fds = {d.fd: (p, d) for p, d in self._devs.items()}
            try:
                r, _, _ = select.select(list(fds), [], [], 1.0)
            except (OSError, ValueError):
                last_scan = 0
                continue
            for fd in r:
                path, dev = fds[fd]
                try:
                    events = list(dev.read())
                except OSError:
                    self._devs.pop(path, None)
                    continue
                for ev in events:
                    if ev.type == e.EV_KEY:
                        if ev.value == 2:
                            continue
                        down = ev.value == 1
                        if ev.code in btn_map:
                            cb({"e": "btn_down" if down else "btn_up", "button": btn_map[ev.code],
                                "x": None, "y": None})
                        elif ev.code >= 0x100:  # 其他鼠标/手柄按钮
                            cb({"e": "btn_down" if down else "btn_up", "button": "other",
                                "x": None, "y": None})
                        else:
                            name = keys.from_evdev(ev.code) or f"code_{ev.code}"
                            cb({"e": "key_down" if down else "key_up", "key": name})
                    elif ev.type == e.EV_REL:
                        if ev.code == e.REL_X:
                            cb({"e": "rmove", "dx": ev.value, "dy": 0})
                        elif ev.code == e.REL_Y:
                            cb({"e": "rmove", "dx": 0, "dy": ev.value})
                        elif ev.code == e.REL_WHEEL:
                            cb({"e": "scroll", "dx": 0, "dy": ev.value})
                        elif ev.code == e.REL_HWHEEL:
                            cb({"e": "scroll", "dx": ev.value, "dy": 0})

    def stop(self):
        self._stop.set()
        for d in self._devs.values():
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass


def create_source(settings: dict, with_motion: bool = False) -> InputSource:
    choice = (settings.get("listen_backend") or "auto").lower()
    if choice == "auto":
        choice = "pynput" if session_type() == "x11" else "evdev"
    if choice == "pynput":
        try:
            src = PynputSource(with_motion)
            import pynput  # noqa: F401
            return src
        except Exception as e:  # noqa: BLE001
            log.warning("pynput 不可用（%s），改用 evdev", e)
    return EvdevSource()


# ------------------------------------------------------------------ 按住说话
class PushToTalk:
    """按住触发键开始录音，松开结束。

    期间如果按了其他键或鼠标（如 Ctrl+C、Ctrl+单击），本次作废，不影响正常快捷键。
    按住时间短于 min_hold 也作废。
    """

    def __init__(self, source: InputSource, trigger: str, min_hold: float,
                 on_start: Callable[[], None], on_ready: Callable[[], None],
                 on_stop: Callable[[bool], None]):
        self.source = source
        self.trigger = trigger
        self.min_hold = min_hold
        self.on_start, self.on_ready, self.on_stop = on_start, on_ready, on_stop
        self.suppressed = threading.Event()  # 执行动作期间忽略输入
        self._active = False
        self._clean = True
        self._t0 = 0.0
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def start(self):
        self.source.start(self._on_event)

    def _on_event(self, ev: dict):
        if self.suppressed.is_set():
            return
        kind = ev["e"]
        with self._lock:
            if kind == "key_down" and keys.trigger_matches(self.trigger, ev["key"]):
                if not self._active:
                    self._active, self._clean, self._t0 = True, True, time.time()
                    self.on_start()
                    self._timer = threading.Timer(self.min_hold, self._ready)
                    self._timer.daemon = True
                    self._timer.start()
                return
            if kind == "key_up" and keys.trigger_matches(self.trigger, ev["key"]):
                if self._active:
                    self._active = False
                    if self._timer:
                        self._timer.cancel()
                    valid = self._clean and (time.time() - self._t0) >= self.min_hold
                    threading.Thread(target=self.on_stop, args=(valid,), daemon=True).start()
                return
            if self._active and kind in ("key_down", "btn_down", "scroll"):
                self._clean = False

    def _ready(self):
        with self._lock:
            ok = self._active and self._clean
        if ok:
            self.on_ready()


# ------------------------------------------------------------------ 宏录制
class MacroRecorder:
    """录制键鼠操作，按 Esc 结束（Esc 本身不录入）。"""

    def __init__(self, settings: dict, stop_key: str = "esc", move_interval: float = 0.03):
        self.src = create_source(settings, with_motion=True)
        self.stop_key = stop_key
        self.move_interval = move_interval
        self.events: list[dict] = []
        self.done = threading.Event()
        self._t0 = 0.0
        self._last_move = 0.0
        self._pending_rel = [0, 0]

    def _flush_rel(self, t):
        if self._pending_rel != [0, 0]:
            self.events.append({"t": round(t, 3), "e": "rmove",
                                "dx": self._pending_rel[0], "dy": self._pending_rel[1]})
            self._pending_rel = [0, 0]

    def _cb(self, ev):
        if self.done.is_set():
            return
        t = time.time() - self._t0
        if ev["e"] == "key_down" and ev.get("key") == self.stop_key:
            self._flush_rel(t)
            self.done.set()
            return
        if ev["e"] == "key_up" and ev.get("key") == self.stop_key:
            return
        if ev["e"] == "move":
            if t - self._last_move < self.move_interval:
                return
            self._last_move = t
        if ev["e"] == "rmove":
            self._pending_rel[0] += ev["dx"]
            self._pending_rel[1] += ev["dy"]
            if t - self._last_move >= self.move_interval:
                self._last_move = t
                self._flush_rel(t)
            return
        self._flush_rel(t)
        e2 = {k: v for k, v in ev.items() if v is not None}
        e2["t"] = round(t, 3)
        self.events.append(e2)

    def record(self, timeout: float = 300) -> list[dict]:
        self._t0 = time.time()
        self.src.start(self._cb)
        self.done.wait(timeout)
        self.done.set()
        self.src.stop()
        return self.events
