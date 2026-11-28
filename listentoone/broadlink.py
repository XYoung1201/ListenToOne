"""博联（BroadLink）RM 红外遥控：局域网直连发射 / 学习红外码。

协议移植自 broadlink-rm-core（基于 broadlink-async / python-broadlink 的 LAN UDP 协议），
只保留 RM 系列红外所需的部分：认证（0x65）、发射（0x6A cmd=2）、进入学习（cmd=3）、读取学到的码（cmd=4）。
不依赖第三方库：装了 cryptography 就用它做 AES，否则用内置的纯 Python AES-128。

设备与红外码保存在 ~/.config/listentoone/ir.json：
  {"devices": [{"key": "ciwo", "name": "次卧", "host": "10.0.0.4", "mac": "e8:16:56:3e:95:90",
                "devtype": "0x62bc"}, ...],
   "codes": {"pc_power": {"hex": "2600...", "device": "ciwo", "label": "工作站电源"}, ...}}
文件不存在时使用内置的三台设备和次卧工作站开关的红外码。
"""
from __future__ import annotations

import copy
import json
import logging
import random
import socket
import struct
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 内置设备与红外码

DEFAULT_DEVICES = [
    {"key": "ciwo", "name": "次卧", "host": "10.0.0.4", "mac": "e8:16:56:3e:95:90",
     "devtype": "0x62bc", "model": "RM4 mini"},
    {"key": "zhuwo", "name": "主卧", "host": "10.0.0.7", "mac": "e8:16:56:3e:92:61",
     "devtype": "0x62bc", "model": "RM4 mini"},
    {"key": "keting", "name": "客厅", "host": "10.0.0.11", "mac": "34:ea:34:58:99:ef",
     "devtype": "0x2737", "model": "RM mini 3"},
]

# 次卧工作站（电脑主机开关）遥控器，来自博联 App 备份的 irDataList
_PC = {
    "power": ("电源（开/关工作站）", "260050000001289314111411143613371312131213361436143515111436133713351511141213121312131213121312131213121312131213371336143515371336143614351535140005210001284814000cca"),
    "home": ("主页", "260050000001289214121311143515361312131213371337133713121336143614361312131313121312133614111435163513121312131213371312133614121312133614361435140005220001284814000ccb"),
    "menu": ("菜单", "260050000001289313121312133713371213121312371336143614121337133714341412131313121312133713121312131213121312131213371213123614371336143614351437130005220001284814000ccb"),
    "left": ("左", "260050000001289313121312133614361411141114361435143713121336143515351511141213121336143614361411141114111411141114111411141114351437133614361435150005210001284914000ccd"),
    "up": ("上", "260050000001289115111411143514361412131213351536143614111436143613371312131214111436141114361312131213121312131213121337131213361435153613371336140005210001284914000ccd"),
    "down": ("下", "260050000001289313121312133713361412131213351536133614121336143713351511141213121312133713371312131213121312131213371312131114361337133713371336140005210001284914000ccc"),
    "ok": ("确定", "260050000001289214121312133515361411141114351436143713121337133614351511141213121312131213361411141213121312131213361436141114351436143713361436140005210001284914000cca"),
    "right": ("右", "260050000001289214121312133713361412131213361436143614111435153613371312131214111411141114111435151114111411141114351437133713121336143615351337130005220001274914000ccc"),
    "volume_down": ("音量-", "260050000001289115111411143613371312131213361437133713111435143713371312131214111411143613121312131213361412131213361412133713361436131213371336140005220001274a13000cca"),
    "volume_up": ("音量+", "260050000001289214121312133614361412131213371336143614111435143614361412131214111435143713121312131213361412131213121312133713361435151115341436140005210001284815000ccc"),
    "back": ("返回", "260050000001289313121312133713361411141115341436143614121337133614351610141213121337133614121312131213121312131213121312133614351436143713371336140005210001284914000cca"),
}
DEFAULT_CODES = {f"pc_{fn}": {"hex": h, "device": "ciwo", "label": f"工作站 {lbl}"}
                 for fn, (lbl, h) in _PC.items()}

# ---------------------------------------------------------------- AES-128-CBC

_SBOX = [0] * 256
_INV = [0] * 256


def _init_sbox():
    p = q = 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1 | q >> 7) & 0xFF) ^ ((q << 2 | q >> 6) & 0xFF) \
            ^ ((q << 3 | q >> 5) & 0xFF) ^ ((q << 4 | q >> 4) & 0xFF)
        _SBOX[p] = x ^ 0x63
        if p == 1:
            break
    _SBOX[0] = 0x63
    for i, v in enumerate(_SBOX):
        _INV[v] = i


_init_sbox()


def _xt(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _mul(a, b):
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xt(a)
        b >>= 1
    return r


class _PyAES:
    """最小的纯 Python AES-128（只用于几百字节的控制包，速度足够）。"""

    def __init__(self, key: bytes):
        w = list(key)
        rcon = 1
        while len(w) < 176:
            t = w[-4:]
            if len(w) % 16 == 0:
                t = [_SBOX[t[1]] ^ rcon, _SBOX[t[2]], _SBOX[t[3]], _SBOX[t[0]]]
                rcon = _xt(rcon)
            w += [w[-16 + i] ^ t[i] for i in range(4)]
        self.rk = [w[i:i + 16] for i in range(0, 176, 16)]

    @staticmethod
    def _shift(s, inv=False):
        o = [0] * 16
        for c in range(4):
            for r in range(4):
                src = ((c + r) % 4) if not inv else ((c - r) % 4)
                o[c * 4 + r] = s[src * 4 + r]
        return o

    @staticmethod
    def _mix(s, m):
        o = []
        for c in range(4):
            col = s[c * 4:c * 4 + 4]
            for r in range(4):
                o.append(_mul(col[0], m[(0 - r) % 4]) ^ _mul(col[1], m[(1 - r) % 4])
                         ^ _mul(col[2], m[(2 - r) % 4]) ^ _mul(col[3], m[(3 - r) % 4]))
        return o

    def enc_block(self, b):
        s = [x ^ k for x, k in zip(b, self.rk[0])]
        for rnd in range(1, 11):
            s = self._shift([_SBOX[x] for x in s])
            if rnd < 10:
                s = self._mix(s, (2, 3, 1, 1))
            s = [x ^ k for x, k in zip(s, self.rk[rnd])]
        return bytes(s)

    def dec_block(self, b):
        s = [x ^ k for x, k in zip(b, self.rk[10])]
        for rnd in range(9, -1, -1):
            s = [_INV[x] for x in self._shift(s, inv=True)]
            s = [x ^ k for x, k in zip(s, self.rk[rnd])]
            if rnd > 0:
                s = self._mix(s, (14, 11, 13, 9))
        return bytes(s)


def aes_cbc(key: bytes, iv: bytes, data: bytes, decrypt: bool = False) -> bytes:
    """AES-128-CBC，无填充（调用方保证 16 字节对齐）。"""
    data = bytes(data[:len(data) - len(data) % 16])
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        c = Cipher(algorithms.AES(key), modes.CBC(iv))
        x = c.decryptor() if decrypt else c.encryptor()
        return x.update(data) + x.finalize()
    except ImportError:
        pass
    aes = _PyAES(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(data), 16):
        blk = data[i:i + 16]
        if decrypt:
            out += bytes(a ^ b for a, b in zip(aes.dec_block(blk), prev))
            prev = blk
        else:
            prev = aes.enc_block(bytes(a ^ b for a, b in zip(blk, prev)))
            out += prev
    return bytes(out)


# ---------------------------------------------------------------- 协议

DEFAULT_KEY = bytes.fromhex("097628343fe99e23765c1513accf8b02")
IV = bytes.fromhex("562e17996d093d28ddb3ba695a2e6f58")
PORT = 80
# 新协议（RM4 系列）的设备类型：数据前面多 2 字节长度
_RM4_TYPES = {0x51DA, 0x6026, 0x6070, 0x610E, 0x610F, 0x61A2, 0x62BC, 0x62BE, 0x6364, 0x648D,
              0x6539, 0x653A, 0x653C, 0x649B, 0x5213, 0x5216, 0x520C, 0x520D, 0x5218, 0x6184,
              0x61C3, 0x61C4, 0x61C5, 0x6508, 0x6716, 0x6717, 0x6718, 0x6719, 0x671A, 0x671B}

ERRORS = {-1: "认证失败（设备可能被 App 锁定，请在博联 App 里关闭“锁定设备”）", -2: "设备拒绝登录",
          -3: "设备离线", -4: "命令不支持", -5: "存储已满/没有数据", -7: "设备忙",
          -8: "数据格式错误", -10: "没有学到红外信号"}


class BroadlinkError(RuntimeError):
    def __init__(self, msg: str, code: int | None = None):
        super().__init__(msg)
        self.code = code


def parse_mac(mac: str) -> bytes:
    clean = str(mac).replace(":", "").replace("-", "").strip()
    if len(clean) != 12:
        raise ValueError(f"MAC 地址格式错误: {mac!r}")
    return bytes.fromhex(clean)


def _devtype(v) -> int:
    return int(v, 0) if isinstance(v, str) else int(v or 0)


def build_packet(devtype: int, mac: bytes, dev_id: int, count: int, key: bytes,
                 ptype: int, payload: bytes) -> bytes:
    pkt = bytearray(0x38)
    pkt[0x00:0x08] = bytes.fromhex("5aa5aa555aa5aa55")
    pkt[0x24:0x26] = devtype.to_bytes(2, "little")
    pkt[0x26:0x28] = ptype.to_bytes(2, "little")
    pkt[0x28:0x2A] = count.to_bytes(2, "little")
    pkt[0x2A:0x30] = mac[::-1]
    pkt[0x30:0x34] = dev_id.to_bytes(4, "little")
    pkt[0x34:0x36] = (sum(payload, 0xBEAF) & 0xFFFF).to_bytes(2, "little")
    payload = bytes(payload) + bytes((16 - len(payload)) % 16)
    pkt += aes_cbc(key, IV, payload)
    pkt[0x20:0x22] = (sum(pkt, 0xBEAF) & 0xFFFF).to_bytes(2, "little")
    return bytes(pkt)


def check_response(resp: bytes) -> int:
    """校验回包，返回错误码（0=成功）。"""
    if len(resp) < 0x38:
        raise BroadlinkError("回包太短")
    got = int.from_bytes(resp[0x20:0x22], "little")
    calc = (sum(resp[:0x20] + b"\0\0" + resp[0x22:], 0xBEAF)) & 0xFFFF
    if got != calc:
        raise BroadlinkError("回包校验和错误")
    return struct.unpack("<h", resp[0x22:0x24])[0]


class RMDevice:
    """一台 RM 红外遥控（RM mini 3 / RM4 mini 等）。"""

    def __init__(self, host: str, mac: str, devtype=0x62BC, name: str = "", port: int = PORT,
                 timeout: float = 3.0, retries: int = 2):
        self.host, self.port = host, int(port or PORT)
        self.mac = parse_mac(mac)
        self.devtype = _devtype(devtype)
        self.name = name or host
        self.timeout, self.retries = timeout, retries
        self.rm4 = self.devtype in _RM4_TYPES
        self.key, self.id = DEFAULT_KEY, 0
        self.count = random.randint(0x8000, 0xFFFF)
        self._lock = threading.Lock()

    def _packet(self, ptype: int, payload: bytes) -> bytes:
        self.count = ((self.count + 1) | 0x8000) & 0xFFFF
        pkt = build_packet(self.devtype, self.mac, self.id, self.count, self.key, ptype, payload)
        err = None
        for _ in range(self.retries + 1):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(self.timeout)
                try:
                    s.sendto(pkt, (self.host, self.port))
                    resp, _addr = s.recvfrom(2048)
                    return resp
                except OSError as e:
                    err = e
        raise BroadlinkError(f"{self.name}（{self.host}）没有回应：{err}")

    def auth(self):
        payload = bytearray(0x50)
        payload[0x04:0x14] = b"\x31" * 16
        payload[0x1E] = 0x01
        payload[0x2D] = 0x01
        payload[0x30:0x36] = b"Test 1"
        with self._lock:
            self.key, self.id = DEFAULT_KEY, 0
            resp = self._packet(0x65, bytes(payload))
            code = check_response(resp)
            if code:
                raise BroadlinkError(f"{self.name} 认证失败：{ERRORS.get(code, code)}", code)
            p = aes_cbc(DEFAULT_KEY, IV, resp[0x38:], decrypt=True)
            self.id = int.from_bytes(p[0x00:0x04], "little")
            self.key = bytes(p[0x04:0x14])
        return True

    def _cmd(self, command: int, data: bytes = b"") -> bytes:
        if self.id == 0:
            self.auth()
        if self.rm4:
            packet = struct.pack("<HI", len(data) + 4, command) + data
        else:
            packet = struct.pack("<I", command) + data
        with self._lock:
            resp = self._packet(0x6A, packet)
            code = check_response(resp)
            if code:
                raise BroadlinkError(f"{self.name}：{ERRORS.get(code, f'错误码 {code}')}", code)
            p = aes_cbc(self.key, IV, resp[0x38:], decrypt=True)
        if self.rm4:
            n = struct.unpack("<H", p[:2])[0]
            return p[6:n + 2]
        return p[4:]

    def _cmd_retry(self, command: int, data: bytes = b"") -> bytes:
        try:
            return self._cmd(command, data)
        except BroadlinkError as e:
            if e.code is None or e.code in (-5, -10):
                raise
            self.id = 0  # 会话可能已过期（设备重启等），重新认证再试一次
            return self._cmd(command, data)

    def send(self, code: bytes | str):
        data = bytes.fromhex(code.replace(" ", "")) if isinstance(code, str) else bytes(code)
        self._cmd_retry(0x02, data)

    def enter_learning(self):
        self._cmd_retry(0x03)

    def check_data(self) -> bytes:
        return self._cmd(0x04)

    def learn(self, timeout: float = 20.0, poll: float = 0.5, cancel: threading.Event | None = None) -> bytes:
        """进入学习模式，等待对着设备按一下遥控器，返回学到的红外码。"""
        self.enter_learning()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cancel is not None and cancel.is_set():
                raise BroadlinkError("已取消学习")
            time.sleep(poll)
            try:
                data = self.check_data()
            except BroadlinkError as e:
                if e.code is not None:
                    continue  # 还没收到信号
                raise
            if data and any(data):
                if data[0] in (0x26, 0xB2, 0xD7) and len(data) >= 4:  # 红外/射频：4 字节头 + 长度
                    data = data[:4 + int.from_bytes(data[2:4], "little")]
                return data
        raise BroadlinkError(f"{timeout:.0f} 秒内没有收到红外信号")


# ---------------------------------------------------------------- 设备与红外码仓库

_conf: dict = {"path": None}
_clients: dict[str, RMDevice] = {}
_store_lock = threading.Lock()


def configure(path=None):
    if path is not None and str(path) != str(_conf["path"]):
        _conf["path"] = Path(path)
        _clients.clear()


def store_path() -> Path:
    if _conf["path"] is None:
        from .config import CONFIG_DIR
        _conf["path"] = CONFIG_DIR / "ir.json"
    return _conf["path"]


def load_store() -> dict:
    p = store_path()
    data = {}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("读取 %s 失败: %s", p, e)
    devices = data.get("devices") or copy.deepcopy(DEFAULT_DEVICES)
    codes = copy.deepcopy(DEFAULT_CODES)
    codes.update(data.get("codes") or {})
    return {"devices": devices, "codes": codes}


def save_store(store: dict):
    p = store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def device_labels(store: dict | None = None) -> dict[str, str]:
    store = store or load_store()
    return {d["key"]: f"{d.get('name') or d['key']}（{d.get('host')}）" for d in store["devices"]}


def code_labels(store: dict | None = None) -> dict[str, str]:
    store = store or load_store()
    return {k: (v.get("label") or k) for k, v in store["codes"].items()}


def find_device(selector: str, store: dict | None = None) -> dict:
    store = store or load_store()
    sel = str(selector or "").strip().lower()
    for d in store["devices"]:
        names = {str(d.get("key", "")).lower(), str(d.get("name", "")).lower(), str(d.get("host", "")).lower()}
        names |= {str(a).lower() for a in d.get("aliases", [])}
        if sel in names:
            return d
    raise BroadlinkError(f"找不到红外设备: {selector}（在 {store_path()} 的 devices 里配置）")


def client(selector: str, store: dict | None = None) -> RMDevice:
    d = find_device(selector, store)
    key = f"{d['host']}|{d['mac']}|{d.get('devtype')}"
    c = _clients.get(key)
    if c is None:
        c = _clients[key] = RMDevice(d["host"], d["mac"], d.get("devtype", 0x62BC), d.get("name") or d["key"],
                                     d.get("port", PORT))
    return c


def resolve_code(code: str, store: dict | None = None) -> tuple[str, str | None]:
    """红外码名称 → (hex, 默认设备)。也可以直接填 hex（以 26 开头的博联格式）。"""
    store = store or load_store()
    code = str(code or "").strip()
    entry = store["codes"].get(code)
    if entry:
        return entry["hex"], entry.get("device")
    h = code.replace(" ", "").lower()
    if len(h) >= 8 and len(h) % 2 == 0 and all(c in "0123456789abcdef" for c in h):
        return h, None
    raise BroadlinkError(f"找不到红外码: {code}")


def send(device: str | None, code: str, repeat: int = 1, interval: float = 0.3) -> str:
    store = load_store()
    hexcode, default_dev = resolve_code(code, store)
    dev = device or default_dev
    if not dev:
        raise BroadlinkError("没有指定红外设备")
    c = client(dev, store)
    for i in range(max(1, int(repeat or 1))):
        if i:
            time.sleep(interval)
        c.send(hexcode)
    msg = f"已通过 {c.name} 发送红外码 {code if code in store['codes'] else hexcode[:16] + '…'}"
    log.info(msg)
    return msg


def learn(device: str, name: str, label: str = "", timeout: float = 20.0,
          cancel: threading.Event | None = None) -> dict:
    """学习一个红外码并保存到 ir.json，返回 {"name", "hex", "device", "label"}。"""
    name = str(name or "").strip()
    if not name:
        raise BroadlinkError("请给红外码起个名字")
    store = load_store()
    d = find_device(device, store)
    data = client(device, store).learn(timeout=timeout, cancel=cancel)
    entry = {"hex": data.hex(), "device": d["key"], "label": label or name}
    with _store_lock:
        p = store_path()
        raw = {}
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except ValueError:
                raw = {}
        raw.setdefault("devices", store["devices"])
        raw.setdefault("codes", {})[name] = entry
        save_store(raw)
    log.info("已学习红外码 %s（%d 字节，设备 %s）", name, len(data), d["key"])
    return dict(entry, name=name)


def status(device: str) -> str:
    c = client(device)
    c.auth()
    return f"{c.name}（{c.host}）在线"
