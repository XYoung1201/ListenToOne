import base64
import io
import json
import urllib.error
import urllib.request
import wave

import numpy as np
import pytest

from listentoone.config import Config
from listentoone.webui import WebServer


@pytest.fixture()
def web(tmp_path):
    cfg = Config(tmp_path / "config.json").load()
    cfg.settings["web_password"] = "secret"
    cfg.save()
    srv = WebServer(cfg.path, {"web_port": 0, "web_bind": "127.0.0.1"})
    srv.start()
    port = srv.httpd.server_address[1]
    yield srv, f"http://127.0.0.1:{port}", cfg
    srv.stop()


def call(base, method, path, body=None, pw="secret"):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if pw is not None:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"u:{pw}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_auth_required(web):
    _, base, _ = web
    assert call(base, "GET", "/api/config", pw=None)[0] == 401
    assert call(base, "GET", "/", pw="wrong")[0] == 401
    code, page = call(base, "GET", "/")
    assert code == 200 and "ListenToOne" in page.decode()


def test_edit_config_and_match(web):
    _, base, cfg = web
    code, c = call(base, "GET", "/api/config")
    assert code == 200 and "web_password" not in c["settings"] and "open_url" in c["action_types"]
    c["options"].append({"name": "打开音乐", "aliases": "音乐, 听歌",
                         "actions": [{"type": "run", "command": "vlc"}]})
    code, r = call(base, "PUT", "/api/config", {"settings": c["settings"], "options": c["options"]})
    assert code == 200 and r["count"] == 4
    cfg.load()
    assert cfg.settings["web_password"] == "secret"  # 未传密码时保持不变
    assert cfg.options[-1]["aliases"] == ["音乐", "听歌"] and cfg.options[-1]["id"]
    code, r = call(base, "POST", "/api/match", {"text": "我想听歌"})
    assert r["ranking"][0]["name"] == "打开音乐"
    # 无效动作被拒绝
    bad = c["options"] + [{"name": "x", "actions": [{"type": "rm_rf"}]}]
    assert call(base, "PUT", "/api/config", {"settings": {}, "options": bad})[0] == 400
    # 写操作必须是 JSON
    req = urllib.request.Request(base + "/api/config", data=b"a=1", method="PUT")
    req.add_header("Authorization", "Basic " + base64.b64encode(b"u:secret").decode())
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 415


def _wav(sr=44100, dur=0.8):
    t = np.arange(int(sr * dur)) / sr
    a = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)
    a = np.concatenate([np.zeros(sr // 5, np.int16), a, np.zeros(sr // 5, np.int16)])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(a.tobytes())
    return base64.b64encode(buf.getvalue()).decode()


def test_samples_upload_play_delete(web):
    _, base, cfg = web
    oid = cfg.options[0]["id"]
    code, r = call(base, "POST", "/api/sample/upload", {"id": oid, "wav": _wav()})
    assert code == 200 and len(r["samples"]) == 1
    rel = r["samples"][0]
    code, raw = call(base, "GET", f"/api/sample?path={rel}")
    assert code == 200 and raw[:4] == b"RIFF"
    with wave.open(io.BytesIO(raw)) as w:
        assert w.getframerate() == 16000
    # 不允许读取 samples 目录以外的文件
    assert call(base, "GET", "/api/sample?path=../config.json")[0] == 404
    assert call(base, "GET", "/api/sample?path=/etc/passwd")[0] == 404
    code, r = call(base, "POST", "/api/sample/delete", {"id": oid, "path": rel})
    assert code == 200 and r["samples"] == []
    assert not cfg.sample_path(rel).exists()


def test_ir_endpoints(web):
    from listentoone import broadlink
    from test_broadlink import FakeRM, write_store
    _, base, cfg = web
    code, c = call(base, "GET", "/api/config")
    assert code == 200
    assert "pc_power" in c["action_types"]["ir"]["choices"]["code"]
    assert any(p["name"] == "打开工作站" for p in c["presets"])
    dev = FakeRM(learned=bytes.fromhex("2600020001020000"))
    write_store(cfg.path.parent / "ir.json", dev.port)
    broadlink._clients.clear()
    code, r = call(base, "POST", "/api/ir/send", {"device": "ciwo", "code": "pc_power"})
    assert code == 200 and len(dev.sent) == 1
    code, r = call(base, "POST", "/api/ir/learn", {"device": "ciwo", "name": "x1", "label": "测试键"})
    assert code == 200 and r["name"] == "x1"
    code, r = call(base, "GET", "/api/ir")
    assert r["codes"]["x1"]["label"] == "测试键"
    broadlink._clients.clear()
