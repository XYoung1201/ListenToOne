"""动作定义与执行。

每个候选项有一个按顺序执行的动作列表，支持的类型：

  open_url    {"url": "https://..."}                 用默认浏览器打开网页
  open        {"target": "/path/文件或目录"}          用默认程序打开文件/目录
  run         {"command": "chromium-browser --kiosk", "wait": false}   运行程序/Shell 命令
  hotkey      {"keys": "ctrl+alt+t"}                  按组合键（单键也可以，如 "enter"）
  key_down    {"key": "shift"}                        按下不放
  key_up      {"key": "shift"}                        松开
  type_text   {"text": "你好 hello"}                  输入文字
  mouse_move  {"x": 100, "y": 200}                    移动鼠标到屏幕绝对坐标
  click       {"button": "left", "count": 1, "x": 100, "y": 200}   点击（x/y 可省略=当前位置）
  scroll      {"dy": -3, "dx": 0}                     滚轮（正数向上）
  delay       {"seconds": 0.5}                        等待
  macro       {"events": [...], "speed": 1.0}         回放录制的键鼠宏
  projector   {"power": "on"}                         投影仪电源（HDMI-CEC）：on / off / toggle / status
  ir          {"device": "ciwo", "code": "pc_power", "repeat": 1}   博联 RM 发射红外码（码名或 hex）
"""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import time
import webbrowser

from . import broadlink, cec, keys

log = logging.getLogger(__name__)

ACTION_TYPES = {
    "open_url": ("打开网页", {"url": "https://"}),
    "open": ("打开文件/目录", {"target": ""}),
    "run": ("运行程序/命令", {"command": "", "wait": False}),
    "hotkey": ("组合键", {"keys": "ctrl+c"}),
    "key_down": ("按下按键", {"key": "shift"}),
    "key_up": ("松开按键", {"key": "shift"}),
    "type_text": ("输入文字", {"text": ""}),
    "mouse_move": ("移动鼠标", {"x": 0, "y": 0}),
    "click": ("鼠标点击", {"button": "left", "count": 1, "x": None, "y": None}),
    "scroll": ("滚轮", {"dy": -3, "dx": 0}),
    "delay": ("等待", {"seconds": 0.5}),
    "macro": ("键鼠宏", {"events": [], "speed": 1.0}),
    "projector": ("投影仪电源", {"power": "on"}),
    "ir": ("红外遥控（博联）", {"device": "ciwo", "code": "pc_power", "repeat": 1}),
}

# 内置预设：网页编辑器/图形界面里一键添加
PRESETS = [
    {"name": "打开投影仪", "aliases": ["开投影仪", "打开投影"], "actions": [{"type": "projector", "power": "on"}]},
    {"name": "关闭投影仪", "aliases": ["关投影仪", "关闭投影"], "actions": [{"type": "projector", "power": "off"}]},
    {"name": "投影仪状态", "aliases": ["投影仪开着吗"], "actions": [{"type": "projector", "power": "status"}]},
    {"name": "打开工作站", "aliases": ["开工作站", "打开电脑", "开电脑"],
     "actions": [{"type": "ir", "device": "ciwo", "code": "pc_power", "repeat": 1}]},
]


def describe(a: dict) -> str:
    t = a.get("type", "?")
    label = ACTION_TYPES.get(t, (t,))[0]
    if t == "open_url":
        return f"{label}: {a.get('url', '')}"
    if t == "open":
        return f"{label}: {a.get('target', '')}"
    if t == "run":
        return f"{label}: {a.get('command', '')}"
    if t == "hotkey":
        k = a.get("keys", "")
        return f"{label}: {'+'.join(k) if isinstance(k, list) else k}"
    if t in ("key_down", "key_up"):
        return f"{label}: {a.get('key', '')}"
    if t == "type_text":
        txt = a.get("text", "")
        return f"{label}: {txt[:30]}{'…' if len(txt) > 30 else ''}"
    if t == "mouse_move":
        return f"{label}: ({a.get('x')}, {a.get('y')})"
    if t == "click":
        pos = f" @({a.get('x')}, {a.get('y')})" if a.get("x") is not None else ""
        return f"{label}: {a.get('button', 'left')} ×{a.get('count', 1)}{pos}"
    if t == "scroll":
        return f"{label}: dy={a.get('dy', 0)} dx={a.get('dx', 0)}"
    if t == "delay":
        return f"{label}: {a.get('seconds', 0)} 秒"
    if t == "projector":
        m = a.get("power", "on")
        return f"{label}: {cec.POWER_MODES.get(m, m)}"
    if t == "ir":
        code = str(a.get("code", ""))
        name = broadlink.DEFAULT_CODES.get(code, {}).get("label") or (code if len(code) <= 24 else code[:16] + "…")
        rep = int(a.get("repeat", 1) or 1)
        return f"{label}: {a.get('device', '')} → {name}{f' ×{rep}' if rep > 1 else ''}"
    if t == "macro":
        ev = a.get("events", [])
        dur = ev[-1].get("t", 0) if ev else 0
        return f"{label}: {len(ev)} 个事件, {dur:.1f} 秒, 速度×{a.get('speed', 1.0)}"
    return label


def _spawn(cmd, shell: bool, wait: bool = False):
    env = os.environ.copy()
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              start_new_session=True, env=env)
    p = subprocess.Popen(cmd, shell=shell, **kw)
    if wait:
        p.wait()
    return p


def _notify(title: str, body: str = ""):
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(["notify-send", "-a", "ListenToOne", "-t", "4000", title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            pass


def open_target(target: str):
    target = os.path.expanduser(target)
    if shutil.which("xdg-open"):
        _spawn(["xdg-open", target], shell=False)
    else:
        webbrowser.open(target)


def play_macro(events: list[dict], injector, speed: float = 1.0):
    speed = max(0.05, float(speed or 1.0))
    held_keys: set[str] = set()
    held_btns: set[str] = set()
    prev_t = 0.0
    try:
        for ev in events:
            t = float(ev.get("t", prev_t))
            if t > prev_t:
                time.sleep((t - prev_t) / speed)
            prev_t = t
            e = ev.get("e")
            if e == "key_down":
                k = ev["key"]
                if keys.is_known(k):
                    injector.key_down(k)
                    held_keys.add(k)
            elif e == "key_up":
                k = ev["key"]
                if keys.is_known(k):
                    injector.key_up(k)
                    held_keys.discard(k)
            elif e == "move":
                injector.move(ev["x"], ev["y"])
            elif e == "rmove":
                injector.move_rel(ev.get("dx", 0), ev.get("dy", 0))
            elif e in ("btn_down", "btn_up"):
                b = ev.get("button", "left")
                if b not in ("left", "right", "middle"):
                    continue
                if ev.get("x") is not None and ev.get("y") is not None:
                    injector.move(ev["x"], ev["y"])
                if e == "btn_down":
                    injector.button_down(b)
                    held_btns.add(b)
                else:
                    injector.button_up(b)
                    held_btns.discard(b)
            elif e == "scroll":
                if ev.get("x") is not None and ev.get("y") is not None:
                    injector.move(ev["x"], ev["y"])
                injector.scroll(ev.get("dy", 0), ev.get("dx", 0))
    finally:
        for k in held_keys:
            injector.key_up(k)
        for b in held_btns:
            injector.button_up(b)


def run_action(a: dict, injector):
    t = a.get("type")
    if t == "open_url":
        open_target(a["url"])
    elif t == "open":
        open_target(a["target"])
    elif t == "run":
        cmd = a.get("command", "").strip()
        if cmd:
            _spawn(cmd, shell=True, wait=bool(a.get("wait")))
    elif t == "hotkey":
        injector.hotkey(a.get("keys", ""))
    elif t == "key_down":
        injector.key_down(a["key"])
    elif t == "key_up":
        injector.key_up(a["key"])
    elif t == "type_text":
        injector.type_text(a.get("text", ""))
    elif t == "mouse_move":
        injector.move(a["x"], a["y"])
    elif t == "click":
        injector.click(a.get("button", "left"), a.get("count", 1), a.get("x"), a.get("y"))
    elif t == "scroll":
        injector.scroll(int(a.get("dy", 0)), int(a.get("dx", 0)))
    elif t == "delay":
        time.sleep(float(a.get("seconds", 0)))
    elif t == "macro":
        play_macro(a.get("events", []), injector, a.get("speed", 1.0))
    elif t == "projector":
        cec.run(a.get("power", "on"), notify=_notify)
    elif t == "ir":
        broadlink.send(a.get("device") or None, a.get("code", ""), a.get("repeat", 1))
    else:
        raise ValueError(f"未知动作类型: {t}")


def run_actions(actions: list[dict], injector, stop_on_error: bool = False) -> list[str]:
    errors = []
    for i, a in enumerate(actions):
        if a.get("enabled", True) is False:
            continue
        try:
            log.info("  动作 %d: %s", i + 1, describe(a))
            run_action(a, injector)
            time.sleep(float(a.get("after", 0.05)))
        except Exception as e:  # noqa: BLE001
            msg = f"动作 {i + 1}（{describe(a)}）失败: {e}"
            log.error(msg)
            errors.append(msg)
            if stop_on_error:
                break
    return errors


def command_exists(cmd: str) -> bool:
    try:
        first = shlex.split(cmd)[0]
    except (ValueError, IndexError):
        return False
    return shutil.which(first) is not None
