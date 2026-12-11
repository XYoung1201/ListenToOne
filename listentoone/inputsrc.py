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


def _is_gamepad_button(code: int) -> bool:
    """BTN_JOYSTICK/BTN_GAMEPAD 0x120–0x13f、BTN_DPAD 0x220–0x223、BTN_TRIGGER_HAPPY 0x2c0–0x2e7。"""
    return 0x120 <= code <= 0x13F or 0x220 <= code <= 0x223 or 0x2C0 <= code <= 0x2E7


class EvdevSource(InputSource):
    """直接读取 /dev/input/event*，Wayland 与无桌面环境都能用（用户需在 input 组）。"""

    # 多久重新扫描一次 /dev/input。USB 键盘重新枚举、PadDesk 虚拟键盘重建时，
    # 新设备要等下一次扫描才会被监听，间隔太长会让刚接回来的键盘“按了没反应”。
    RESCAN = 1.0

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
                log.info("输入设备接入: %s (%s)", d.name, path)
            else:
                d.close()
        for path in list(self._devs):
            if path not in seen:
                d = self._devs.pop(path)
                log.warning("输入设备断开: %s (%s)", d.name, path)
                d.close()
        if not self._devs:
            log.warning("没有可读的输入设备，请确认当前用户在 input 组（sudo usermod -aG input $USER 后重新登录）")

    def start(self, cb):
        self._thread = threading.Thread(target=self._run, args=(cb,), daemon=True, name="evdev")
        self._thread.start()

    def _run(self, cb):
        while not self._stop.is_set():
            try:
                self._loop(cb)
            except Exception:  # noqa: BLE001
                log.exception("输入监听线程出错，1 秒后重启")
                for d in list(self._devs.values()):
                    try:
                        d.close()
                    except Exception:  # noqa: BLE001
                        pass
                self._devs.clear()
                time.sleep(1)

    def _loop(self, raw_cb):
        from evdev import ecodes as e

        def cb(ev):
            # 回调里出一次异常不能把整个监听线程带走（否则之后怎么按都没反应，日志也不再有任何记录）
            try:
                raw_cb(ev)
            except Exception:  # noqa: BLE001
                log.exception("处理输入事件出错（已忽略，继续监听）")
        btn_map = {e.BTN_LEFT: "left", e.BTN_RIGHT: "right", e.BTN_MIDDLE: "middle"}
        last_scan = 0.0
        while not self._stop.is_set():
            if time.time() - last_scan > self.RESCAN:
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
                except OSError as err:
                    log.warning("读取输入设备 %s 失败（%s），可能是 USB/蓝牙断开了，稍后重新扫描",
                                dev.name, err)
                    self._devs.pop(path, None)
                    last_scan = 0
                    continue
                for ev in events:
                    if ev.type == e.EV_KEY:
                        if ev.value == 2:
                            continue
                        down = ev.value == 1
                        if ev.code in btn_map:
                            cb({"e": "btn_down" if down else "btn_up", "button": btn_map[ev.code],
                                "x": None, "y": None, "dev": dev.name})
                        elif _is_gamepad_button(ev.code):
                            # 手柄按钮（Switch Pro 的 R/X/ZR 等）。PadDesk 把手柄键映射成 Ctrl/Alt 时，
                            # 原始手柄按钮也会出现在这里，不能当成“Ctrl+单击”去作废这次按住。
                            cb({"e": "pad_down" if down else "pad_up", "button": f"pad_0x{ev.code:x}",
                                "dev": dev.name})
                        elif ev.code >= 0x100:  # 其他鼠标按钮
                            cb({"e": "btn_down" if down else "btn_up", "button": f"other_0x{ev.code:x}",
                                "x": None, "y": None, "dev": dev.name})
                        else:
                            name = keys.from_evdev(ev.code) or f"code_{ev.code}"
                            cb({"e": "key_down" if down else "key_up", "key": name, "dev": dev.name})
                    elif ev.type == e.EV_REL:
                        if ev.code == e.REL_X:
                            cb({"e": "rmove", "dx": ev.value, "dy": 0})
                        elif ev.code == e.REL_Y:
                            cb({"e": "rmove", "dx": 0, "dy": ev.value})
                        elif ev.code == e.REL_WHEEL:
                            cb({"e": "scroll", "dx": 0, "dy": ev.value, "dev": dev.name})
                        elif ev.code == e.REL_HWHEEL:
                            cb({"e": "scroll", "dx": ev.value, "dy": 0, "dev": dev.name})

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


class _Suppression(threading.Event):
    """threading.Event，set() 时记下时刻，clear() 时回调 PushToTalk._resume。"""

    def __init__(self, on_clear):
        super().__init__()
        self._on_clear = on_clear
        self.owner_set_at = 0.0

    def set(self):
        self.owner_set_at = time.time()
        super().set()

    def clear(self):
        was_set = self.is_set()
        super().clear()
        if was_set:
            try:
                self._on_clear()
            except Exception:  # noqa: BLE001
                log.exception("恢复按住说话失败")


def _key_label(name: str) -> str:
    """日志里只写修饰键/功能键的名字，普通字符键一律写“其他键”，不把打字内容记进日志。"""
    if name in keys.MODIFIER_NAMES or len(name) > 1 and not name.startswith("code_"):
        return name
    return "其他键" if len(name) == 1 else name


# ------------------------------------------------------------------ 按住说话
class PushToTalk:
    """按住触发键开始录音，松开结束。

    - 单独按住触发键（默认 Ctrl）：指令模式，mode="command"；
    - 同时按住第二个键（默认 Alt，先按后按都行）：听写模式，mode="dictation"；
    - 期间如果按了其他键或鼠标（如 Ctrl+C、Ctrl+Alt+T、Ctrl+单击），本次作废，不影响正常快捷键；
    - 按住时间短于 min_hold 也作废。

    on_ready(mode) 在按住满 min_hold 时调用（用于提示音），on_stop(valid, mode) 在松开时调用。
    """

    STALE_HELD = 8.0

    def __init__(self, source: InputSource, trigger: str, min_hold: float,
                 on_start: Callable[[], None], on_ready: Callable[..., None],
                 on_stop: Callable[..., None], dictation_key: str | None = "alt"):
        self.source = source
        self.trigger = trigger
        self.min_hold = min_hold
        self.dictation_key = dictation_key
        self.on_start, self.on_ready, self.on_stop = on_start, on_ready, on_stop
        # 执行动作/输入听写文字期间忽略输入；结束时如果 Ctrl 还按着，补上这次按键（见 _resume）
        self.suppressed = _Suppression(self._resume)
        self.held: dict[str, float] = {}     # 当前物理按住的键 -> 按下时刻
        self._active = False
        self._clean = True
        self._why = ""                       # 本次为什么作废（写日志用）
        self._dictation = False
        self._t0 = 0.0
        self._dev = ""                       # 触发键来自哪个设备（写日志用）
        self._ignored_at = 0.0               # 屏蔽期间按下触发键的时刻
        self.on_short: Callable[[str], None] | None = None   # 点按太短时（提示用户要按住）
        self.stats = {"events": 0, "presses": 0, "ready": 0}
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def start(self):
        self.source.start(self._on_event)

    def _is_dict_key(self, name: str) -> bool:
        return bool(self.dictation_key) and keys.trigger_matches(self.dictation_key, name)

    @property
    def mode(self) -> str:
        return "dictation" if self._dictation else "command"

    def wait_keys_released(self, timeout: float = 3.0) -> None:
        """等用户松开所有修饰键（听写结果要在 Alt 松开后再输入，否则会变成 Alt+字母）。"""
        end = time.time() + timeout
        while time.time() < end and any(k in keys.MODIFIER_NAMES for k in self.held):
            time.sleep(0.03)

    def _on_event(self, ev: dict):
        kind = ev["e"]
        now = time.time()
        self.stats["events"] += 1
        if kind == "key_down":
            self.held.setdefault(ev["key"], now)
        elif kind == "key_up":
            self.held.pop(ev["key"], None)
        is_trigger = kind in ("key_down", "key_up") and keys.trigger_matches(self.trigger, ev["key"])
        if self.suppressed.is_set():
            if is_trigger and kind == "key_down":
                self._ignored_at = now
                log.info("正在执行动作/输入文字，%s 的按下先记着，结束时还按着就补上", self.trigger)
            elif is_trigger and self._ignored_at and not self._active:
                log.info("%s 在执行动作/输入文字期间按下又松开了（%.2f 秒），这次没有触发",
                         self.trigger, now - self._ignored_at)
                self._ignored_at = 0.0
            return
        with self._lock:
            if kind == "key_down" and is_trigger:
                if not self._active:
                    self._active, self._clean, self._t0, self._why = True, True, now, ""
                    self._dev = ev.get("dev") or ""
                    # 无线键盘偶尔丢“松开”事件，那个键就会一直算作按着，之后每次按 Ctrl
                    # 都被当成组合键而作废。按住超过 STALE_HELD 秒没动静的键当作已松开。
                    for k, t in list(self.held.items()):
                        if now - t > self.STALE_HELD and not keys.trigger_matches(self.trigger, k):
                            log.info("忽略可能卡住的按键 %s（已“按住” %.0f 秒，多半是松开事件丢了）",
                                     _key_label(k), now - t)
                            self.held.pop(k, None)
                    self._dictation = any(self._is_dict_key(k) for k in self.held)
                    # 先按着别的键再按 Ctrl（比如 Shift+Ctrl），不算说话
                    others = [k for k in self.held
                              if not keys.trigger_matches(self.trigger, k) and not self._is_dict_key(k)]
                    if others:
                        self._clean = False
                        self._why = "按下时还按着 " + "、".join(_key_label(k) for k in others)
                    self._begin()
                return
            if kind == "key_up" and is_trigger:
                if self._active:
                    self._active = False
                    if self._timer:
                        self._timer.cancel()
                    dur = now - self._t0
                    valid = self._clean and dur >= self.min_hold
                    if self._clean and not valid:
                        log.info("%s 只按了 %.2f 秒，短于 %.2f 秒（min_hold），不算%s", self.trigger,
                                 dur, self.min_hold, f"（来自 {self._dev}）" if self._dev else "")
                        if self._dictation and self.on_short:
                            # Ctrl+Alt 点按一下：多半是想听写但没按住，给个提示音
                            threading.Thread(target=self.on_short, args=(self.mode,), daemon=True).start()
                    threading.Thread(target=self._stop, args=(valid, self.mode), daemon=True).start()
                return
            if self._active and kind in ("key_down", "key_up") and self._is_dict_key(ev["key"]):
                if kind == "key_down":
                    self._dictation = True
                return  # 听写键的按下/松开都不影响本次录音
            if self._active and kind in ("key_down", "btn_down", "scroll"):
                if self._clean:
                    what = (_key_label(ev["key"]) if kind == "key_down"
                            else f"鼠标按钮 {ev.get('button')}" if kind == "btn_down" else "滚轮")
                    self._why = f"按住期间有 {what}" + (f"（来自 {ev['dev']}）" if ev.get("dev") else "")
                self._clean = False

    def _resume(self):
        """屏蔽刚结束时调用。

        听写文字是一个字一个字打出来的，用户看到字出来就马上按下一次 Ctrl+Alt，
        这时往往还在屏蔽期，Ctrl 的“按下”被忽略；等屏蔽结束 Ctrl 虽然还按着，却不会再有
        “按下”事件，于是怎么按着都没反应，只能松开重按。现在屏蔽结束时如果 Ctrl 仍按着、
        且是在屏蔽期间按下的，就当作此刻刚按下。
        """
        with self._lock:
            if self._active:
                return
            pressed = [t for k, t in self.held.items() if keys.trigger_matches(self.trigger, k)]
            if not pressed or max(pressed) < self.suppressed.owner_set_at:
                return  # 没按着，或者屏蔽前就按着了（那是触发这次动作的那一下）
            now = time.time()
            self._active, self._clean, self._t0, self._why = True, True, now, ""
            self._dictation = any(self._is_dict_key(k) for k in self.held)
            others = [k for k in self.held
                      if not keys.trigger_matches(self.trigger, k) and not self._is_dict_key(k)]
            if others:
                self._clean = False
                self._why = "按下时还按着 " + "、".join(_key_label(k) for k in others)
            self._ignored_at = 0.0
            log.info("上一段执行/输入刚结束时 %s 已按着，补上这次按键", self.trigger)
            self._begin()

    def _begin(self):
        """开始一次按住（调用方持有 self._lock）。"""
        self.stats["presses"] += 1
        t = time.time()
        try:
            self.on_start()
        except Exception:  # noqa: BLE001
            log.exception("开始录音失败")
        cost = time.time() - t
        if cost > 0.15:
            log.warning("开始录音用了 %.2f 秒（正常应在 0.05 秒内），这段时间按键事件会排队", cost)
        self._timer = threading.Timer(max(0.0, self.min_hold - cost), self._ready)
        self._timer.daemon = True
        self._timer.start()

    def _stop(self, valid: bool, mode: str):
        self.on_stop(valid, mode)

    def _ready(self):
        with self._lock:
            ok = self._active and self._clean
            mode = self.mode
            why = self._why if self._active and not self._clean else ""
            late = time.time() - self._t0 - self.min_hold
        if ok:
            if late > 0.25:
                log.warning("提示音比预期晚了 %.2f 秒（系统繁忙？）", late)
            self.stats["ready"] += 1
            self.on_ready(mode)
        elif why:
            log.info("按住了 %s 但本次作废，不录音：%s", self.trigger, why)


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
