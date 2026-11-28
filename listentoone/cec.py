"""通过 HDMI-CEC（cec-ctl）控制投影仪/电视的电源。

树莓派 5 有两个 HDMI 口：HDMI0 = /dev/cec0，HDMI1 = /dev/cec1。
使用前需要把树莓派注册成一个“播放设备”：cec-ctl -d1 --playback
（重启后会丢失，所以服务启动时自动执行一次，命令失败时也会自动重新注册再试。）
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading

log = logging.getLogger(__name__)

POWER_MODES = {"on": "开机", "off": "关机（待机）", "toggle": "开/关切换", "status": "查询状态"}
STATE_LABELS = {
    "on": "已开机",
    "standby": "待机中",
    "to-on": "正在开机",
    "to-standby": "正在关机",
}

_lock = threading.Lock()
_conf = {"device": 1, "address": 0}


def configure(device=None, address=None):
    if device is not None and str(device).strip() != "":
        _conf["device"] = int(device)
    if address is not None and str(address).strip() != "":
        _conf["address"] = int(address)


def available(device: int | None = None) -> bool:
    d = _conf["device"] if device is None else device
    return shutil.which("cec-ctl") is not None and os.path.exists(f"/dev/cec{d}")


def _run(args: list[str], timeout: float = 8.0) -> subprocess.CompletedProcess:
    if not shutil.which("cec-ctl"):
        raise RuntimeError("没有找到 cec-ctl，请先安装：sudo apt install v4l-utils")
    return subprocess.run(["cec-ctl", f"-d{_conf['device']}", *args], capture_output=True,
                          text=True, timeout=timeout)


def init() -> bool:
    """把树莓派注册为 CEC 播放设备。"""
    with _lock:
        try:
            p = _run(["--playback"])
        except Exception as e:  # noqa: BLE001
            log.error("CEC 初始化失败: %s", e)
            return False
    ok = p.returncode == 0
    if ok:
        log.info("CEC 已初始化（/dev/cec%d 注册为播放设备）", _conf["device"])
    else:
        log.error("CEC 初始化失败: %s", (p.stderr or p.stdout).strip()[-200:])
    return ok


def init_async():
    if available():
        threading.Thread(target=init, daemon=True, name="cec-init").start()
    else:
        log.info("未检测到 /dev/cec%d 或 cec-ctl，跳过投影仪 CEC 初始化", _conf["device"])


def _failed(p: subprocess.CompletedProcess) -> bool:
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode != 0 or "Tx, Not Acknowledged" in out or "not configured" in out.lower()


def _send(args: list[str]) -> subprocess.CompletedProcess:
    full = ["--to", str(_conf["address"]), *args]
    with _lock:
        p = _run(full)
    if _failed(p):
        log.info("CEC 命令失败，重新注册后再试一次")
        init()
        with _lock:
            p = _run(full)
    return p


def parse_power_state(text: str) -> str | None:
    m = re.search(r"pwr-state:\s*([a-z-]+)", text or "")
    return m.group(1) if m else None


def power_status() -> str | None:
    """返回 on / standby / to-on / to-standby；没有回应时返回 None。"""
    p = _send(["--give-device-power-status"])
    return parse_power_state(p.stdout)


def power_on():
    p = _send(["--image-view-on"])
    if p.returncode != 0:
        raise RuntimeError(f"开机命令失败: {(p.stderr or p.stdout).strip()[-200:]}")


def power_off():
    p = _send(["--standby"])
    if p.returncode != 0:
        raise RuntimeError(f"关机命令失败: {(p.stderr or p.stdout).strip()[-200:]}")


def run(mode: str, notify=None) -> str | None:
    """执行一个投影仪动作，返回执行后的（或查询到的）状态描述。"""
    mode = (mode or "on").strip().lower()
    if mode == "on":
        power_on()
        return "开机指令已发送"
    if mode == "off":
        power_off()
        return "关机指令已发送"
    if mode == "toggle":
        st = power_status()
        if st in ("on", "to-on"):
            power_off()
            return "投影仪原本开着，已发送关机指令"
        power_on()
        return "投影仪原本" + (STATE_LABELS.get(st, "无回应") if st else "无回应") + "，已发送开机指令"
    if mode == "status":
        st = power_status()
        msg = "投影仪" + (STATE_LABELS.get(st, st) if st else "没有回应")
        log.info(msg)
        if notify:
            notify("投影仪状态", msg)
        return msg
    raise ValueError(f"未知的投影仪动作: {mode}（可选 on/off/toggle/status）")
