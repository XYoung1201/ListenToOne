import json
import socket
import struct
import threading

import pytest

from listentoone import actions, broadlink as bl


class FakeRM:
    """本地 UDP 假设备，按博联 RM 协议应答（认证 / 发射 / 学习）。"""

    def __init__(self, rm4=True, learned=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.rm4 = rm4
        self.key = bytes(range(16))
        self.id = 0x01020304
        self.sent = []
        self.learning = False
        self.polls = 0
        self.learned = learned
        threading.Thread(target=self._loop, daemon=True).start()

    def _reply(self, req, ptype, payload, key, err=0):
        pkt = bytearray(0x38)
        pkt[0x00:0x08] = bytes.fromhex("5aa5aa555aa5aa55")
        pkt[0x22:0x24] = struct.pack("<h", err)
        pkt[0x26:0x28] = ptype.to_bytes(2, "little")
        pkt[0x28:0x2A] = req[0x28:0x2A]
        payload = payload + bytes((16 - len(payload)) % 16)
        pkt += bl.aes_cbc(key, bl.IV, payload)
        pkt[0x20:0x22] = (sum(pkt, 0xBEAF) & 0xFFFF).to_bytes(2, "little")
        return bytes(pkt)

    def _loop(self):
        while True:
            try:
                req, addr = self.sock.recvfrom(4096)
            except OSError:
                return
            assert bl.check_response(req) == 0
            ptype = int.from_bytes(req[0x26:0x28], "little")
            if ptype == 0x65:
                p = bl.aes_cbc(bl.DEFAULT_KEY, bl.IV, req[0x38:], decrypt=True)
                assert p[0x30:0x36] == b"Test 1"
                out = self._reply(req, 0x3E9, self.id.to_bytes(4, "little") + self.key + bytes(12), bl.DEFAULT_KEY)
            else:
                assert int.from_bytes(req[0x30:0x34], "little") == self.id
                p = bl.aes_cbc(self.key, bl.IV, req[0x38:], decrypt=True)
                if self.rm4:
                    n, cmd = struct.unpack("<HI", p[:6])
                    data = p[6:n + 2]
                else:
                    cmd = struct.unpack("<I", p[:4])[0]
                    data = p[4:].rstrip(b"\0")
                err, body = 0, b""
                if cmd == 2:
                    self.sent.append(data)
                elif cmd == 3:
                    self.learning = True
                elif cmd == 4:
                    self.polls += 1
                    if self.polls < 2:
                        err = -10
                    else:
                        body = self.learned
                hdr = struct.pack("<HI", len(body) + 4, cmd) if self.rm4 else struct.pack("<I", cmd)
                out = self._reply(req, 0x3EE, hdr + body, self.key, err)
            self.sock.sendto(out, addr)


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "ir.json"
    bl.configure(path)
    yield path
    bl._clients.clear()


def write_store(path, port, rm4=True):
    path.write_text(json.dumps({"devices": [{"key": "ciwo", "name": "次卧", "host": "127.0.0.1", "port": port,
                                             "mac": "e8:16:56:3e:95:90",
                                             "devtype": "0x62bc" if rm4 else "0x2737"}]}), encoding="utf-8")


def test_aes_known_vector():
    a = bl._PyAES(bytes(range(16)))
    ct = a.enc_block(bytes.fromhex("00112233445566778899aabbccddeeff"))
    assert ct.hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert a.dec_block(ct).hex() == "00112233445566778899aabbccddeeff"
    data = bytes(range(48))
    enc = bl.aes_cbc(bl.DEFAULT_KEY, bl.IV, data)
    assert enc != data and bl.aes_cbc(bl.DEFAULT_KEY, bl.IV, enc, decrypt=True) == data


def test_default_store_has_workstation_code(store):
    s = bl.load_store()
    assert {d["key"] for d in s["devices"]} == {"ciwo", "zhuwo", "keting"}
    assert s["codes"]["pc_power"]["device"] == "ciwo"
    assert s["codes"]["pc_power"]["hex"].startswith("26005000")
    assert bl.find_device("次卧", s)["host"] == "10.0.0.4"


@pytest.mark.parametrize("rm4", [True, False])
def test_send_power_code(store, rm4):
    dev = FakeRM(rm4=rm4)
    write_store(store, dev.port, rm4)
    msg = bl.send(None, "pc_power")
    assert "次卧" in msg
    assert dev.sent == [bytes.fromhex(bl.DEFAULT_CODES["pc_power"]["hex"])]


def test_ir_action_and_preset(store):
    dev = FakeRM()
    write_store(store, dev.port)
    preset = next(p for p in actions.PRESETS if p["name"] == "打开工作站")
    errors = actions.run_actions(preset["actions"], injector=None)
    assert errors == [] and len(dev.sent) == 1
    assert "工作站" in actions.describe(preset["actions"][0])


def test_learn_saves_code(store):
    code = bytes.fromhex("26000600") + bytes([1, 2, 3, 4, 5, 6]) + bytes(6)
    dev = FakeRM(learned=code)
    write_store(store, dev.port)
    e = bl.learn("ciwo", "ac_on", "空调开", timeout=5)
    assert e["hex"] == code[:10].hex()  # 去掉了尾部填充
    saved = json.loads(store.read_text(encoding="utf-8"))
    assert saved["codes"]["ac_on"]["label"] == "空调开"
    assert saved["devices"][0]["port"] == dev.port
    bl.send(None, "ac_on")
    assert dev.sent[-1] == code[:10]


def test_unreachable_device(store):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    write_store(store, s.getsockname()[1])
    c = bl.client("ciwo")
    c.timeout, c.retries = 0.2, 0
    with pytest.raises(bl.BroadlinkError, match="没有回应"):
        bl.send("ciwo", "pc_power")
    s.close()
