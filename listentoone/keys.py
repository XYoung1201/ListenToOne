"""统一的按键命名，以及与 pynput / evdev 之间的映射。

动作和宏里统一使用这里定义的小写名称，例如：
    ctrl_l, ctrl_r, shift_l, alt_l, super_l, enter, esc, tab, space,
    backspace, delete, home, end, page_up, page_down, up, down, left, right,
    f1..f12, volume_up, volume_down, mute, play_pause, next, prev,
    a..z, 0..9, 以及 - = [ ] \\ ; ' , . / `
写组合键时可以用别名：ctrl、shift、alt、super/win。
"""
from __future__ import annotations

import string

ALIASES = {
    "ctrl": "ctrl_l", "control": "ctrl_l", "ctl": "ctrl_l",
    "shift": "shift_l",
    "alt": "alt_l", "option": "alt_l", "altgr": "alt_r", "alt_gr": "alt_r",
    "super": "super_l", "win": "super_l", "meta": "super_l", "cmd": "super_l",
    "windows": "super_l",
    "return": "enter", "escape": "esc", "del": "delete", "ins": "insert",
    "pgup": "page_up", "pageup": "page_up", "pgdn": "page_down", "pagedown": "page_down",
    "bksp": "backspace", "spacebar": "space", "printscreen": "print_screen",
    "prtsc": "print_screen", "capslock": "caps_lock", "vol_up": "volume_up",
    "vol_down": "volume_down", "playpause": "play_pause",
    "plus": "=", "minus": "-", "comma": ",", "period": ".", "dot": ".", "slash": "/",
}

# 名称 -> evdev 的 KEY_* 常量名
_EVDEV_SPECIAL = {
    "ctrl_l": "KEY_LEFTCTRL", "ctrl_r": "KEY_RIGHTCTRL",
    "shift_l": "KEY_LEFTSHIFT", "shift_r": "KEY_RIGHTSHIFT",
    "alt_l": "KEY_LEFTALT", "alt_r": "KEY_RIGHTALT",
    "super_l": "KEY_LEFTMETA", "super_r": "KEY_RIGHTMETA",
    "enter": "KEY_ENTER", "esc": "KEY_ESC", "tab": "KEY_TAB", "space": "KEY_SPACE",
    "backspace": "KEY_BACKSPACE", "delete": "KEY_DELETE", "insert": "KEY_INSERT",
    "home": "KEY_HOME", "end": "KEY_END", "page_up": "KEY_PAGEUP",
    "page_down": "KEY_PAGEDOWN", "up": "KEY_UP", "down": "KEY_DOWN",
    "left": "KEY_LEFT", "right": "KEY_RIGHT", "caps_lock": "KEY_CAPSLOCK",
    "print_screen": "KEY_SYSRQ", "menu": "KEY_COMPOSE",
    "volume_up": "KEY_VOLUMEUP", "volume_down": "KEY_VOLUMEDOWN", "mute": "KEY_MUTE",
    "play_pause": "KEY_PLAYPAUSE", "next": "KEY_NEXTSONG", "prev": "KEY_PREVIOUSSONG",
    "-": "KEY_MINUS", "=": "KEY_EQUAL", "[": "KEY_LEFTBRACE", "]": "KEY_RIGHTBRACE",
    "\\": "KEY_BACKSLASH", ";": "KEY_SEMICOLON", "'": "KEY_APOSTROPHE",
    ",": "KEY_COMMA", ".": "KEY_DOT", "/": "KEY_SLASH", "`": "KEY_GRAVE",
}
for _i in range(1, 13):
    _EVDEV_SPECIAL[f"f{_i}"] = f"KEY_F{_i}"
for _c in string.ascii_lowercase:
    _EVDEV_SPECIAL[_c] = f"KEY_{_c.upper()}"
for _c in string.digits:
    _EVDEV_SPECIAL[_c] = f"KEY_{_c}"

# 名称 -> pynput.keyboard.Key 的属性名
_PYNPUT_SPECIAL = {
    "ctrl_l": "ctrl_l", "ctrl_r": "ctrl_r", "shift_l": "shift_l", "shift_r": "shift_r",
    "alt_l": "alt_l", "alt_r": "alt_r", "super_l": "cmd_l", "super_r": "cmd_r",
    "enter": "enter", "esc": "esc", "tab": "tab", "space": "space",
    "backspace": "backspace", "delete": "delete", "insert": "insert", "home": "home",
    "end": "end", "page_up": "page_up", "page_down": "page_down", "up": "up",
    "down": "down", "left": "left", "right": "right", "caps_lock": "caps_lock",
    "print_screen": "print_screen", "menu": "menu",
    "volume_up": "media_volume_up", "volume_down": "media_volume_down",
    "mute": "media_volume_mute", "play_pause": "media_play_pause",
    "next": "media_next", "prev": "media_previous",
}
for _i in range(1, 13):
    _PYNPUT_SPECIAL[f"f{_i}"] = f"f{_i}"
_PYNPUT_REVERSE = {v: k for k, v in _PYNPUT_SPECIAL.items()}
_PYNPUT_REVERSE.update({"ctrl": "ctrl_l", "shift": "shift_l", "alt": "alt_l",
                        "cmd": "super_l", "alt_gr": "alt_r"})

# 美式键盘上需要 Shift 的符号 -> 基础键
SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
    "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
    ":": ";", '"': "'", "<": ",", ">": ".", "?": "/", "~": "`",
}

ALL_KEYS = sorted(_EVDEV_SPECIAL.keys())
MODIFIER_NAMES = {"ctrl_l", "ctrl_r", "shift_l", "shift_r", "alt_l", "alt_r",
                  "super_l", "super_r"}


def normalize(name: str) -> str:
    """把用户写的按键名转换为统一名称。"""
    if name is None:
        return ""
    raw = str(name)
    if raw == " ":
        return "space"
    n = raw.strip()
    if len(n) == 1:
        c = n.lower()
        return SHIFTED.get(c, c) if c in SHIFTED else c
    n = n.lower().replace(" ", "_")
    return ALIASES.get(n, n)


def parse_combo(combo) -> list[str]:
    """'ctrl+alt+t' / ['ctrl','t'] -> ['ctrl_l','alt_l','t']"""
    if isinstance(combo, (list, tuple)):
        parts = list(combo)
    else:
        s = str(combo).strip()
        if s.endswith("++"):
            parts = s[:-2].split("+") + ["="]
        else:
            parts = s.split("+")
    out = []
    for p in parts:
        if str(p).strip() == "" and p != " ":
            continue
        out.append(normalize(p))
    return out


def is_known(name: str) -> bool:
    return normalize(name) in _EVDEV_SPECIAL


def trigger_matches(trigger: str, name: str) -> bool:
    """trigger 为 'ctrl' 时左右 Ctrl 都算；为 'ctrl_r' 时只认右 Ctrl。"""
    t = (trigger or "ctrl").strip().lower()
    generic = {"ctrl": ("ctrl_l", "ctrl_r"), "shift": ("shift_l", "shift_r"),
               "alt": ("alt_l", "alt_r"), "super": ("super_l", "super_r")}
    if t in generic:
        return name in generic[t]
    return normalize(t) == name


# ---------------- evdev ----------------
def to_evdev(name: str) -> int | None:
    from evdev import ecodes
    attr = _EVDEV_SPECIAL.get(normalize(name))
    return getattr(ecodes, attr, None) if attr else None


_evdev_rev_cache: dict[int, str] | None = None


def from_evdev(code: int) -> str | None:
    global _evdev_rev_cache
    if _evdev_rev_cache is None:
        from evdev import ecodes
        _evdev_rev_cache = {}
        for name, attr in _EVDEV_SPECIAL.items():
            v = getattr(ecodes, attr, None)
            if v is not None:
                _evdev_rev_cache[v] = name
    return _evdev_rev_cache.get(code)


def evdev_all_codes() -> list[int]:
    from evdev import ecodes
    return [getattr(ecodes, a) for a in _EVDEV_SPECIAL.values() if hasattr(ecodes, a)]


# ---------------- pynput ----------------
def to_pynput(name: str):
    from pynput.keyboard import Key, KeyCode
    n = normalize(name)
    attr = _PYNPUT_SPECIAL.get(n)
    if attr and hasattr(Key, attr):
        return getattr(Key, attr)
    if len(n) == 1:
        return KeyCode.from_char(n)
    raise ValueError(f"未知按键: {name}")


def from_pynput(key) -> str | None:
    from pynput.keyboard import Key, KeyCode
    if isinstance(key, Key):
        return _PYNPUT_REVERSE.get(key.name, key.name)
    if isinstance(key, KeyCode):
        ch = key.char
        if ch and len(ch) == 1 and ch.isprintable():
            c = ch.lower()
            return SHIFTED.get(c, c)
        vk = getattr(key, "vk", None)
        if vk is not None and 32 < vk < 127:
            c = chr(vk).lower()
            return SHIFTED.get(c, c)
    return None
