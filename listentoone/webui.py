"""局域网网页编辑器：在手机/电脑浏览器里查看和修改配置。

- 默认监听 0.0.0.0:8765，只接受局域网（私有地址）和本机的连接；
- HTTP Basic 认证，用户名随意，密码为设置里的 web_password（首次启动自动生成）；
- 保存后写入 config.json，运行中的语音服务会自动重新加载。

接口（均需认证）：
  GET  /                  网页编辑器
  GET  /api/config        {"settings", "options", "action_types"}
  PUT  /api/config        {"settings", "options"} 保存（settings 里不传 web_password 则保持不变）
  GET  /api/raw           config.json 原文
  PUT  /api/raw           用原文整体替换 config.json
  POST /api/match         {"text": "打开浏览器"}  只用文字测试匹配
  GET  /api/projector     {"state", "text"}         查询投影仪电源状态（HDMI-CEC）
  GET  /api/ir            {"devices", "codes", "path"}  博联红外设备与红外码
  POST /api/ir/send       {"device", "code"}        测试发射红外码
  POST /api/ir/learn      {"device", "name", "label"}  学习一个红外码（最多等 20 秒）
  POST /api/ir/status     {"device"}                检查红外设备是否在线
  POST /api/exec          {"id": "选项 id"}       立即执行某个选项的动作
  GET  /api/sample?path=samples/x.wav              下载/试听录音样本
  POST /api/sample/upload {"id", "wav": base64}    上传样本（任意采样率 16 位 WAV）
  POST /api/sample/record {"id", "action": "start"|"stop"|"cancel"}  用树莓派的麦克风录样本
  POST /api/sample/delete {"id", "path"}           删除样本

浏览器只在 https 或 localhost 下允许网页使用麦克风；想在手机/电脑浏览器里直接录音，
把设置 web_https 设为 true（自动生成自签名证书，首次访问需在浏览器里点“继续访问”）。
用“树莓派麦克风录音”则不需要 https，而且和实际使用的麦克风一致，识别效果最好。
"""
from __future__ import annotations

import base64
import copy
import hmac
import ipaddress
import json
import logging
import secrets
import os
import socket
import ssl
import subprocess
import threading
import time
from http import HTTPStatus
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from . import actions, audio, broadlink, cec, matcher
from .config import DEFAULT_SETTINGS, Config, new_option

log = logging.getLogger(__name__)
MAX_BODY = 8 * 1024 * 1024  # 宏可能比较大


def ensure_password(cfg: Config) -> str:
    """没有设置密码时生成一个并写回配置。"""
    pw = str(cfg.settings.get("web_password") or "")
    if not pw:
        pw = secrets.token_urlsafe(6)
        cfg.settings["web_password"] = pw
        cfg.save()
    return pw


def lan_addresses() -> list[str]:
    """本机的局域网 IPv4 地址（跳过 docker 网桥和代理软件的虚拟网卡）。"""
    ips: list[str] = []
    skip_if = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap", "Meta", "utun", "wg")
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True,
                             timeout=3).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and not parts[1].startswith(skip_if):
                ips.append(parts[3].split("/")[0])
    except Exception:  # noqa: BLE001
        pass
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))  # 不会真正发包，只用来确定出口网卡地址
            ips.append(s.getsockname()[0])
            s.close()
        except OSError:
            pass
    bench = ipaddress.ip_network("198.18.0.0/15")  # Clash 等代理的 fake-ip 网段
    ips = [ip for ip in ips if ipaddress.ip_address(ip) not in bench]
    return ips or ["127.0.0.1"]


def validate(data: dict) -> tuple[dict, list[dict]]:
    """检查并规范化 {"settings", "options"}，出错抛 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    settings = data.get("settings", {})
    options = data.get("options", [])
    if not isinstance(settings, dict):
        raise ValueError("settings 必须是对象")
    if not isinstance(options, list):
        raise ValueError("options 必须是数组")
    out = []
    ids = set()
    for i, o in enumerate(options):
        if not isinstance(o, dict):
            raise ValueError(f"第 {i + 1} 个选项不是对象")
        base = new_option()
        base.update(o)
        if not str(base.get("name", "")).strip():
            raise ValueError(f"第 {i + 1} 个选项缺少文字（name）")
        if not base.get("id") or base["id"] in ids:
            base["id"] = new_option()["id"]
        ids.add(base["id"])
        if isinstance(base.get("aliases"), str):
            base["aliases"] = [a.strip() for a in base["aliases"].replace("，", ",").split(",") if a.strip()]
        for key in ("aliases", "samples", "actions"):
            if not isinstance(base.get(key), list):
                raise ValueError(f"选项「{base['name']}」的 {key} 必须是数组")
        for j, a in enumerate(base["actions"]):
            if not isinstance(a, dict) or a.get("type") not in actions.ACTION_TYPES:
                raise ValueError(f"选项「{base['name']}」第 {j + 1} 个动作类型无效: "
                                 f"{a.get('type') if isinstance(a, dict) else a!r}")
        out.append(base)
    return settings, out


class WebServer:
    def __init__(self, cfg_path, settings: dict,
                 exec_option: Callable[[dict], None] | None = None,
                 recorder: audio.Recorder | None = None):
        self.cfg_path = cfg_path
        self.exec_option = exec_option
        self.port = int(settings.get("web_port", 8765))
        self.bind = str(settings.get("web_bind", "0.0.0.0") or "0.0.0.0")
        self.https = bool(settings.get("web_https", False))
        self.input_device = settings.get("input_device")
        self.httpd: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()
        self._recorder = recorder          # 语音服务的麦克风（共享），没有时按需自己打开
        self._own_recorder: audio.Recorder | None = None
        self._rec_option: str | None = None

    # ---------------------------------------------------------------- 录音
    def mic(self) -> audio.Recorder:
        if self._recorder is not None:
            return self._recorder
        if self._own_recorder is None:
            self._own_recorder = audio.Recorder(self.input_device)
        return self._own_recorder

    def add_sample(self, option_id: str, clip) -> list[str]:
        """裁掉静音后保存样本并写入配置，返回该选项新的样本列表。"""
        clip = audio.trim_silence(clip)
        if clip.size < audio.TARGET_SR * 0.25:
            raise ValueError("录音太短（有效语音不足 0.25 秒）")
        with self._lock:
            cfg = self._cfg()
            opt = next((o for o in cfg.options if o["id"] == option_id), None)
            if not opt:
                raise ValueError("找不到该选项，请先保存")
            rel = cfg.new_sample_relpath(opt)
            audio.save_wav(cfg.sample_path(rel), clip)
            opt.setdefault("samples", []).append(rel)
            cfg.save()
            return opt["samples"]

    def delete_sample(self, option_id: str, rel: str) -> list[str]:
        with self._lock:
            cfg = self._cfg()
            opt = next((o for o in cfg.options if o["id"] == option_id), None)
            if not opt or rel not in opt.get("samples", []):
                raise ValueError("找不到该样本")
            opt["samples"].remove(rel)
            cfg.save()
            p = safe_sample_path(cfg, rel)
            if p and p.exists() and not any(rel in o.get("samples", []) for o in cfg.options):
                p.unlink()
            return opt["samples"]

    def _ssl_context(self) -> ssl.SSLContext:
        d = self._cfg().path.parent
        cert, key = d / "web-cert.pem", d / "web-key.pem"
        if not (cert.exists() and key.exists()):
            san = ",".join(["DNS:localhost", f"DNS:{socket.gethostname()}", "IP:127.0.0.1"] +
                           [f"IP:{ip}" for ip in lan_addresses()])
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                            "-subj", "/CN=ListenToOne", "-addext", f"subjectAltName={san}",
                            "-keyout", str(key), "-out", str(cert)],
                           check=True, capture_output=True, timeout=60)
            os.chmod(key, 0o600)
            log.info("已生成自签名证书: %s", cert)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        return ctx

    def _cfg(self) -> Config:
        broadlink.configure(Path(self.cfg_path).parent / "ir.json")
        return Config(self.cfg_path).load()

    def start(self) -> None:
        cfg = self._cfg()
        pw = ensure_password(cfg)
        server = self

        class Handler(_Handler):
            srv = server

        self.httpd = ThreadingHTTPServer((self.bind, self.port), Handler)
        self.httpd.daemon_threads = True
        scheme = "http"
        if self.https:
            try:
                self.httpd.socket = self._ssl_context().wrap_socket(
                    self.httpd.socket, server_side=True, do_handshake_on_connect=False)  # 握手放到处理线程里
                scheme = "https"
            except Exception as e:  # noqa: BLE001
                log.error("启用 https 失败，改用 http: %s", e)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        urls = ", ".join(f"{scheme}://{ip}:{self.port}/" for ip in lan_addresses())
        log.info("网页编辑器已开启: %s （密码 %s，用户名任意）", urls, pw)

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self._own_recorder:
            self._own_recorder.close()


def safe_sample_path(cfg: Config, rel: str):
    """只允许访问配置目录下 samples/ 里的 wav 文件。"""
    base = cfg.samples_dir.resolve()
    try:
        p = cfg.sample_path(rel).resolve()
    except (OSError, ValueError):
        return None
    if p.suffix.lower() != ".wav" or base not in p.parents:
        return None
    return p


class _Handler(BaseHTTPRequestHandler):
    srv: WebServer
    server_version = "ListenToOne"

    def log_message(self, fmt, *args):  # noqa: D401
        log.debug("web %s - %s", self.client_address[0], fmt % args)

    # ---------------------------------------------------------------- 工具
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _error(self, msg, code=400):
        self._json({"error": msg}, code)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("请求太大")
        return self.rfile.read(n) if n else b""

    def _allowed_client(self) -> bool:
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return ip.is_private or ip.is_loopback or ip.is_link_local

    def _authed(self) -> bool:
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
            except Exception:  # noqa: BLE001
                pw = ""
            expect = str(self.srv._cfg().settings.get("web_password") or "")
            if expect and hmac.compare_digest(pw.encode(), expect.encode()):
                return True
            time.sleep(1.0)  # 减缓暴力猜测
        return False

    def _guard(self) -> bool:
        if not self._allowed_client():
            self._error("只允许局域网访问", 403)
            return False
        if not self._authed():
            self._send(401, "需要密码（用户名任意，密码见设置里的 web_password）".encode("utf-8"),
                       "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="ListenToOne", charset="UTF-8"'})
            return False
        # 防跨站请求：写操作必须是 JSON（浏览器跨站表单无法发送这种请求而不触发预检）
        if self.command in ("PUT", "POST") and \
                not self.headers.get("Content-Type", "").startswith("application/json"):
            self._error("Content-Type 必须是 application/json", 415)
            return False
        return True

    # ---------------------------------------------------------------- 路由
    def do_GET(self):  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/config":
            cfg = self.srv._cfg()
            settings = {k: v for k, v in cfg.settings.items() if k != "web_password"}
            types = {k: {"label": v[0], "fields": v[1]} for k, v in actions.ACTION_TYPES.items()}
            types["projector"]["choices"] = {"power": cec.POWER_MODES}
            store = broadlink.load_store()
            types["ir"]["choices"] = {"device": broadlink.device_labels(store),
                                      "code": broadlink.code_labels(store)}
            self._json({"settings": settings, "options": cfg.options, "action_types": types,
                        "presets": actions.PRESETS,
                        "exec": self.srv.exec_option is not None})
        elif path == "/api/projector":
            cfg = self.srv._cfg()
            cec.configure(cfg.settings.get("cec_device"), cfg.settings.get("cec_address"))
            if not cec.available():
                return self._error(f"没有找到 /dev/cec{cec._conf['device']} 或 cec-ctl", 503)
            try:
                state = cec.power_status()
            except Exception as e:  # noqa: BLE001
                return self._error(f"查询失败: {e}", 500)
            self._json({"state": state,
                        "text": "投影仪" + (cec.STATE_LABELS.get(state, state) if state else "没有回应")})
        elif path == "/api/ir":
            self.srv._cfg()
            store = broadlink.load_store()
            self._json({"devices": store["devices"], "path": str(broadlink.store_path()),
                        "codes": {k: {"label": v.get("label") or k, "device": v.get("device")}
                                  for k, v in store["codes"].items()}})
        elif path == "/api/raw":
            cfg = self.srv._cfg()
            self._send(200, cfg.path.read_bytes(), "application/json; charset=utf-8")
        elif path == "/api/sample":
            from urllib.parse import parse_qs, urlparse
            rel = (parse_qs(urlparse(self.path).query).get("path") or [""])[0]
            p = safe_sample_path(self.srv._cfg(), rel)
            if not p or not p.exists():
                return self._error("找不到样本", 404)
            self._send(200, p.read_bytes(), "audio/wav")
        else:
            self._error("not found", 404)

    def do_PUT(self):  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?")[0]
        try:
            data = json.loads(self._body().decode("utf-8") or "{}")
            settings, options = validate(data)
        except (ValueError, UnicodeDecodeError) as e:
            return self._error(f"保存失败：{e}")
        with self.srv._lock:
            cfg = self.srv._cfg()
            if path == "/api/config":
                pw = cfg.settings.get("web_password")
                cfg.settings.update(settings)
                if not settings.get("web_password"):
                    cfg.settings["web_password"] = pw
            elif path == "/api/raw":
                pw = cfg.settings.get("web_password")
                cfg.settings = copy.deepcopy(DEFAULT_SETTINGS)
                cfg.settings.update(settings)
                if not cfg.settings.get("web_password"):
                    cfg.settings["web_password"] = pw  # 不允许把密码清空
            else:
                return self._error("not found", 404)
            cfg.options = options
            cfg.save()
        log.info("网页编辑器保存了配置（来自 %s，%d 个选项）", self.client_address[0], len(options))
        self._json({"ok": True, "count": len(options)})

    def do_POST(self):  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?")[0]
        try:
            data = json.loads(self._body().decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as e:
            return self._error(str(e))
        cfg = self.srv._cfg()
        if path == "/api/match":
            text = str(data.get("text", ""))
            ranking = matcher.rank(cfg.enabled_options(), {"free": text}, None, cfg)
            self._json({"pinyin": matcher.pinyin_string(text),
                        "ranking": [{"id": m.option["id"], "name": m.name, "score": round(m.score, 3)}
                                    for m in ranking]})
        elif path == "/api/sample/upload":
            try:
                import io
                import wave
                import numpy as np
                raw = base64.b64decode(str(data.get("wav", "")))
                with wave.open(io.BytesIO(raw), "rb") as w:
                    sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
                    frames = w.readframes(w.getnframes())
                if width != 2:
                    raise ValueError("只支持 16 位 WAV")
                a = np.frombuffer(frames, dtype=np.int16)
                if ch > 1:
                    a = a.reshape(-1, ch).mean(axis=1).astype(np.int16)
                samples = self.srv.add_sample(str(data.get("id")), audio.resample(a, sr, audio.TARGET_SR))
            except Exception as e:  # noqa: BLE001
                return self._error(f"上传失败：{e}")
            self._json({"ok": True, "samples": samples})
        elif path == "/api/sample/record":
            act = data.get("action")
            oid = str(data.get("id"))
            try:
                if act == "start":
                    if self.srv._rec_option:
                        raise ValueError("已经在录音了")
                    if not any(o["id"] == oid for o in cfg.options):
                        raise ValueError("找不到该选项，请先保存")
                    self.srv.mic().start()
                    self.srv._rec_option = oid
                    self._json({"ok": True, "recording": True})
                elif act in ("stop", "cancel"):
                    if not self.srv._rec_option:
                        raise ValueError("没有在录音")
                    clip = self.srv.mic().stop()
                    oid, self.srv._rec_option = self.srv._rec_option, None
                    if act == "cancel":
                        return self._json({"ok": True})
                    self._json({"ok": True, "samples": self.srv.add_sample(oid, clip)})
                else:
                    raise ValueError("action 应为 start / stop / cancel")
            except Exception as e:  # noqa: BLE001
                return self._error(f"录音失败：{e}")
        elif path == "/api/sample/delete":
            try:
                samples = self.srv.delete_sample(str(data.get("id")), str(data.get("path")))
            except ValueError as e:
                return self._error(str(e))
            self._json({"ok": True, "samples": samples})
        elif path in ("/api/ir/send", "/api/ir/learn", "/api/ir/status"):
            try:
                dev = str(data.get("device") or "")
                if path == "/api/ir/send":
                    msg = broadlink.send(dev or None, str(data.get("code", "")), int(data.get("repeat") or 1))
                    self._json({"ok": True, "text": msg})
                elif path == "/api/ir/status":
                    self._json({"ok": True, "text": broadlink.status(dev)})
                else:
                    e = broadlink.learn(dev, str(data.get("name", "")), str(data.get("label", "")),
                                        timeout=float(data.get("timeout") or 20))
                    self._json({"ok": True, "name": e["name"], "label": e["label"], "device": e["device"],
                                "text": f"已学习红外码「{e['label']}」（{len(e['hex']) // 2} 字节）"})
            except Exception as e:  # noqa: BLE001
                return self._error(f"红外操作失败：{e}", 500)
        elif path == "/api/exec":
            if not self.srv.exec_option:
                return self._error("语音服务未运行，无法执行", 503)
            opt = next((o for o in cfg.options if o["id"] == data.get("id")), None)
            if not opt:
                return self._error("找不到该选项", 404)
            threading.Thread(target=self.srv.exec_option, args=(opt,), daemon=True).start()
            self._json({"ok": True})
        else:
            self._error("not found", 404)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ListenToOne 配置</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--fg:#1d2330;--mut:#6b7280;--line:#e2e5ea;--acc:#2563eb;--bad:#dc2626;--ok:#16a34a}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--card:#1d2026;--fg:#e8eaee;--mut:#9aa1ac;--line:#2e323a;--acc:#60a5fa;--bad:#f87171;--ok:#4ade80}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,"Noto Sans CJK SC","Microsoft YaHei",sans-serif}
header{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 16px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:2}
header h1{font-size:17px;margin:0 12px 0 0}
.tabs button{border:0;background:none;color:var(--mut);padding:6px 10px;border-radius:6px;cursor:pointer;font:inherit}
.tabs button.on{background:var(--bg);color:var(--fg);font-weight:600}
#status{margin-left:auto;color:var(--mut);font-size:13px}
main{padding:16px;max-width:1100px;margin:0 auto}
.grid{display:grid;grid-template-columns:260px 1fr;gap:16px}
@media (max-width:760px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.list div{padding:8px 10px;border-radius:6px;cursor:pointer;display:flex;justify-content:space-between;gap:6px}
.list div.on{background:var(--bg);font-weight:600}.list div.off{color:var(--mut);text-decoration:line-through}
label{display:block;font-size:13px;color:var(--mut);margin:10px 0 4px}
input,select,textarea{width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}
textarea{font-family:ui-monospace,Consolas,monospace;font-size:13px}
button.b{padding:7px 12px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);cursor:pointer;font:inherit}
button.p{background:var(--acc);border-color:var(--acc);color:#fff}button.d{color:var(--bad)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.act{border:1px solid var(--line);border-radius:8px;padding:10px;margin:8px 0}
.act .f{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px 10px}
.act label{margin:4px 0 2px}.act .f .w{grid-column:1/-1}.mut{color:var(--mut);font-size:13px}
.hidden{display:none}table{border-collapse:collapse;width:100%}td{padding:4px 6px;border-bottom:1px solid var(--line)}
</style></head><body>
<header><h1>ListenToOne</h1>
<div class="tabs"><button data-t="opts" class="on">选项</button><button data-t="set">设置</button><button data-t="raw">原始 JSON</button><button data-t="test">测试匹配</button></div>
<button class="b p" id="save">保存</button><span id="status"></span></header>
<main>
<section id="t-opts"><div class="grid">
 <div class="card"><div class="row" style="justify-content:space-between"><b>候选项</b><span class="row"><button class="b" id="preset" title="添加内置选项：投影仪开/关/状态、打开工作站（红外）">+ 预设</button><button class="b" id="add">+ 新增</button></span></div><div class="list" id="list"></div></div>
 <div class="card" id="editor"></div></div></section>
<section id="t-set" class="hidden"><div class="card" id="settings"></div></section>
<section id="t-raw" class="hidden"><div class="card"><p class="mut">直接编辑 config.json。点「保存」会用这里的内容整体替换配置。</p>
 <textarea id="raw" rows="28" spellcheck="false"></textarea><div class="row" style="margin-top:8px"><button class="b" id="reloadraw">重新读取</button></div></div></section>
<section id="t-test" class="hidden"><div class="card"><label>输入一句话（模拟识别结果）</label>
 <div class="row"><input id="ttext" placeholder="帮我打开浏览器" style="flex:1"><button class="b" id="tgo">匹配</button></div><div id="tres" style="margin-top:10px"></div></div></section>
</main>
<script>
let C=null,cur=0,dirty=false,tab='opts';
const $=s=>document.querySelector(s),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function st(m,bad){$('#status').textContent=m;$('#status').style.color=bad?'var(--bad)':'var(--mut)'}
function mark(){dirty=true;st('有未保存的修改')}
async function api(m,u,b){const r=await fetch(location.origin+u,{method:m,headers:b!==undefined?{'Content-Type':'application/json'}:{},body:b!==undefined?JSON.stringify(b):undefined});
 const t=await r.text();let j;try{j=JSON.parse(t)}catch{j={error:t}}if(!r.ok)throw new Error(j.error||r.status);return j}
async function load(){C=await api('GET','/api/config');cur=Math.min(cur,Math.max(0,C.options.length-1));dirty=false;st('已读取');render()}
function render(){renderList();renderEditor();renderSettings()}
function renderList(){$('#list').innerHTML=C.options.map((o,i)=>`<div data-i="${i}" class="${i==cur?'on':''} ${o.enabled===false?'off':''}"><span>${esc(o.name)||'<i class="mut">（未命名）</i>'}</span><span class="mut">${(o.actions||[]).length}</span></div>`).join('')||'<p class="mut">还没有选项</p>';
 $('#list').querySelectorAll('div[data-i]').forEach(d=>d.onclick=()=>{cur=+d.dataset.i;render()})}
function fieldInput(a,k,v,ai){const id=`f${ai}_${k}`;
 const ch=((C.action_types[a.type]||{}).choices||{})[k];
 if(ch){const ent=Object.entries(ch);if(a[k]!=null&&a[k]!==''&&!(a[k] in ch))ent.unshift([a[k],String(a[k]).length>24?String(a[k]).slice(0,16)+'…（原始码）':a[k]]);
  return `<div class="${k==='code'?'w':''}"><label>${k}</label><select data-k="${k}" data-a="${ai}" data-t="str">${ent.map(([cv,cl])=>`<option value="${esc(cv)}" ${a[k]===cv?'selected':''}>${esc(cl)}</option>`).join('')}</select></div>`}
 if(typeof v==='boolean'||k==='wait')return `<div><label>${k}</label><select data-k="${k}" data-a="${ai}" data-t="bool"><option value="false" ${!a[k]?'selected':''}>否</option><option value="true" ${a[k]?'selected':''}>是</option></select></div>`;
 if(k==='events')return `<div><label>events</label><div class="mut">${(a.events||[]).length} 个录制事件（在树莓派的图形界面里录制）</div></div>`;
 const num=typeof v==='number'||['x','y','dx','dy','count','seconds','speed','repeat'].includes(k);
 return `<div class="${['url','command','text','target','keys'].includes(k)?'w':''}"><label>${k}</label><input data-k="${k}" data-a="${ai}" data-t="${num?'num':'str'}" value="${esc(a[k]??'')}" ${num?'inputmode="decimal"':''}></div>`}
function renderEditor(){const o=C.options[cur];const E=$('#editor');if(!o){E.innerHTML='<p class="mut">点击「+ 新增」创建一个选项</p>';return}
 const T=C.action_types;
 E.innerHTML=`<div class="row"><div style="flex:2;min-width:180px"><label>文字</label><input id="o-name" value="${esc(o.name)}"></div>
 <div style="flex:1;min-width:120px"><label>启用</label><select id="o-en"><option value="true">是</option><option value="false" ${o.enabled===false?'selected':''}>否</option></select></div></div>
 <label>拼音（留空自动生成；多音字可手填，多个读法用 | 分隔）</label><input id="o-py" value="${esc(o.pinyin)}">
 <label>别名（逗号分隔，说任意一个都能触发）</label><input id="o-al" value="${esc((o.aliases||[]).join(', '))}">
 <div class="row" style="justify-content:space-between;margin-top:14px"><b>录音样本（可选，2~3 条）</b>
 <span class="row"><button class="b" id="pirec">● 树莓派麦克风录音</button><button class="b" id="brrec">● 浏览器录音</button>
 <label class="b" style="margin:0;color:var(--fg);cursor:pointer">上传…<input type="file" id="upl" accept="audio/*" multiple class="hidden"></label></span></div>
 <div id="smps">${(o.samples||[]).map(p=>`<div class="row" style="margin:6px 0"><audio controls preload="none" src="/api/sample?path=${encodeURIComponent(p)}" style="height:32px;flex:1;min-width:200px"></audio><button class="b d" data-dsmp="${esc(p)}">删除</button></div>`).join('')||'<p class="mut">还没有样本。推荐用「树莓派麦克风录音」：和实际使用的麦克风一致。</p>'}</div>
 <p class="mut" id="brnote"></p>
 <div class="row" style="justify-content:space-between;margin-top:12px"><b>动作（按顺序执行）</b>
 <div class="row"><select id="newtype">${Object.entries(T).filter(([k])=>k!=='macro').map(([k,v])=>`<option value="${k}">${esc(v.label)}</option>`).join('')}</select><button class="b" id="addact">+ 添加</button></div></div>
 <div id="acts">${(o.actions||[]).map((a,ai)=>`<div class="act"><div class="row" style="justify-content:space-between"><b>${ai+1}. ${esc((T[a.type]||{label:a.type}).label)}</b>
 <span class="row"><button class="b" data-mv="${ai}" data-d="-1">↑</button><button class="b" data-mv="${ai}" data-d="1">↓</button><button class="b d" data-del="${ai}">删除</button></span></div>
 <div class="f">${Object.keys(Object.assign({},(T[a.type]||{}).fields,a)).filter(k=>k!=='type').map(k=>fieldInput(a,k,((T[a.type]||{}).fields||{})[k],ai)).join('')}</div>${a.type==='ir'?`<div class="row" style="margin-top:6px"><button class="b" data-irsend="${ai}">测试发送</button><button class="b" data-irlearn="${ai}">学习新按键…</button><button class="b" data-irst="${ai}">设备在线吗</button></div>`:''}</div>`).join('')||'<p class="mut">还没有动作</p>'}</div>
 <div class="row" style="margin-top:14px;justify-content:space-between"><span class="row">${C.exec?'<button class="b" id="run">▶ 立即执行（先保存）</button>':''}${(o.actions||[]).some(a=>a.type==='projector')?'<button class="b" id="pjst">查询投影仪状态</button>':''}</span>
 <span class="row"><button class="b" id="dup">复制</button><button class="b" id="up">上移</button><button class="b" id="down">下移</button><button class="b d" id="delopt">删除选项</button></span></div>`;
 $('#o-name').oninput=e=>{o.name=e.target.value;mark();renderList()};
 $('#o-en').onchange=e=>{o.enabled=e.target.value==='true';mark();renderList()};
 $('#o-py').oninput=e=>{o.pinyin=e.target.value;mark()};
 $('#o-al').oninput=e=>{o.aliases=e.target.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);mark()};
 E.querySelectorAll('[data-k]').forEach(el=>el.oninput=el.onchange=()=>{const a=o.actions[+el.dataset.a],k=el.dataset.k,t=el.dataset.t;
  if(t==='bool')a[k]=el.value==='true';else if(t==='num'){a[k]=el.value===''?null:Number(el.value)}else a[k]=el.value;mark()});
 E.querySelectorAll('[data-del]').forEach(b=>b.onclick=()=>{o.actions.splice(+b.dataset.del,1);mark();render()});
 E.querySelectorAll('[data-mv]').forEach(b=>b.onclick=()=>{const i=+b.dataset.mv,j=i+ +b.dataset.d;if(j<0||j>=o.actions.length)return;[o.actions[i],o.actions[j]]=[o.actions[j],o.actions[i]];mark();render()});
 $('#addact').onclick=()=>{const t=$('#newtype').value;o.actions=o.actions||[];o.actions.push(Object.assign({type:t},JSON.parse(JSON.stringify(T[t].fields))));mark();render()};
 $('#delopt').onclick=()=>{if(confirm(`删除「${o.name}」？`)){C.options.splice(cur,1);cur=Math.max(0,cur-1);mark();render()}};
 $('#dup').onclick=()=>{const c=JSON.parse(JSON.stringify(o));delete c.id;c.name+='（副本）';c.samples=[];C.options.splice(cur+1,0,c);cur++;mark();render()};
 $('#up').onclick=()=>{if(cur>0){[C.options[cur-1],C.options[cur]]=[C.options[cur],C.options[cur-1]];cur--;mark();render()}};
 $('#down').onclick=()=>{if(cur<C.options.length-1){[C.options[cur+1],C.options[cur]]=[C.options[cur],C.options[cur+1]];cur++;mark();render()}};
 bindSamples(o);
 E.querySelectorAll('[data-irsend]').forEach(b=>b.onclick=async()=>{const a=o.actions[+b.dataset.irsend];st('正在发送红外…');try{const r=await api('POST','/api/ir/send',{device:a.device,code:a.code,repeat:a.repeat});st(r.text)}catch(e){st(e.message,1)}});
 E.querySelectorAll('[data-irst]').forEach(b=>b.onclick=async()=>{const a=o.actions[+b.dataset.irst];st('正在连接红外设备…');try{const r=await api('POST','/api/ir/status',{device:a.device});st(r.text)}catch(e){st(e.message,1)}});
 E.querySelectorAll('[data-irlearn]').forEach(b=>b.onclick=async()=>{const a=o.actions[+b.dataset.irlearn];const label=prompt('给这个按键起个名字（例如：空调开）');if(!label)return;
  const name=a.device+'_'+Date.now().toString(36);st('请在 20 秒内把遥控器对准博联设备按一下要学习的键…');
  try{const r=await api('POST','/api/ir/learn',{device:a.device,name,label});C.action_types.ir.choices.code[r.name]=r.label;a.code=r.name;mark();renderEditor();st(r.text+'，记得保存')}catch(e){st(e.message,1)}});
 if($('#pjst'))$('#pjst').onclick=async()=>{st('正在查询投影仪…');try{const r=await api('GET','/api/projector');st(r.text)}catch(e){st(e.message,1)}};
 if($('#run'))$('#run').onclick=async()=>{if(dirty){alert('请先保存');return}try{await api('POST','/api/exec',{id:o.id});st('已执行「'+o.name+'」')}catch(e){st(e.message,1)}};
}
function setSamples(o,list){o.samples=list;renderEditor()}
async function needSaved(o){if(!o.id||dirty){if(!confirm('需要先保存当前修改，现在保存？'))return false;await saveAll()}return C.options[cur]}
let piRec=false,brRec=null;
function bindSamples(o){
 $('#pirec').textContent=piRec?'■ 停止并保存':'● 树莓派麦克风录音';
 $('#pirec').onclick=async()=>{try{if(!piRec){const oo=await needSaved(o);if(!oo)return;await api('POST','/api/sample/record',{id:oo.id,action:'start'});piRec=true;st(`正在用树莓派麦克风录音：请说「${oo.name}」，然后点停止`);renderEditor()}
  else{piRec=false;const r=await api('POST','/api/sample/record',{id:C.options[cur].id,action:'stop'});setSamples(C.options[cur],r.samples);st('样本已保存 ✓')}}catch(e){piRec=false;renderEditor();st(e.message,1)}};
 const secure=window.isSecureContext&&navigator.mediaDevices;
 if(!secure){$('#brrec').disabled=true;$('#brnote').textContent='浏览器录音需要 https：在「设置」里把 web_https 设为 true 并保存，重启服务后用 https:// 地址访问。'}
 $('#brrec').textContent=brRec?'■ 停止并上传':'● 浏览器录音';
 $('#brrec').onclick=async()=>{try{if(!brRec){const oo=await needSaved(o);if(!oo)return;const s=await navigator.mediaDevices.getUserMedia({audio:true});
   const mr=new MediaRecorder(s),ch=[];mr.ondataavailable=e=>ch.push(e.data);mr.onstop=async()=>{s.getTracks().forEach(t=>t.stop());await uploadBlob(new Blob(ch))};
   mr.start();brRec=mr;st(`正在用浏览器麦克风录音：请说「${oo.name}」`);renderEditor()}else{const mr=brRec;brRec=null;mr.stop();renderEditor()}}catch(e){brRec=null;renderEditor();st(e.message,1)}};
 $('#upl').onchange=async e=>{const oo=await needSaved(o);if(!oo)return;for(const f of e.target.files)await uploadBlob(f)};
 document.querySelectorAll('[data-dsmp]').forEach(b=>b.onclick=async()=>{if(!confirm('删除这个样本？'))return;try{const r=await api('POST','/api/sample/delete',{id:o.id,path:b.dataset.dsmp});setSamples(o,r.samples)}catch(e){st(e.message,1)}});
}
async function uploadBlob(blob){try{const ac=new (window.AudioContext||window.webkitAudioContext)();const buf=await ac.decodeAudioData(await blob.arrayBuffer());
 const sr=16000,n=Math.round(buf.duration*sr),off=new OfflineAudioContext(1,n,sr),src=off.createBufferSource();src.buffer=buf;src.connect(off.destination);src.start();
 const d=(await off.startRendering()).getChannelData(0),pcm=new Int16Array(d.length);for(let i=0;i<d.length;i++)pcm[i]=Math.max(-1,Math.min(1,d[i]))*32767;
 const wav=new DataView(new ArrayBuffer(44+pcm.length*2)),w=(o,s)=>{for(let i=0;i<s.length;i++)wav.setUint8(o+i,s.charCodeAt(i))};
 w(0,'RIFF');wav.setUint32(4,36+pcm.length*2,true);w(8,'WAVEfmt ');wav.setUint32(16,16,true);wav.setUint16(20,1,true);wav.setUint16(22,1,true);wav.setUint32(24,sr,true);wav.setUint32(28,sr*2,true);wav.setUint16(32,2,true);wav.setUint16(34,16,true);w(36,'data');wav.setUint32(40,pcm.length*2,true);
 new Int16Array(wav.buffer,44).set(pcm);let bin='';const u8=new Uint8Array(wav.buffer);for(let i=0;i<u8.length;i+=8192)bin+=String.fromCharCode.apply(null,u8.subarray(i,i+8192));
 const o=C.options[cur];const r=await api('POST','/api/sample/upload',{id:o.id,wav:btoa(bin)});setSamples(o,r.samples);st('样本已上传 ✓')}catch(e){st('上传失败：'+e.message,1)}}
function renderSettings(){const S=C.settings;$('#settings').innerHTML=`<p class="mut">修改后点「保存」，语音服务会自动重新加载。网页密码留空表示不修改。</p><table>${Object.keys(S).map(k=>{const v=S[k];
 const inp=typeof v==='boolean'?`<select data-s="${k}" data-t="bool"><option value="true">是</option><option value="false" ${!v?'selected':''}>否</option></select>`:`<input data-s="${k}" data-t="${typeof v==='number'?'num':(v===null?'null':'str')}" value="${esc(v??'')}">`;
 return `<tr><td style="width:40%">${k}</td><td>${inp}</td></tr>`}).join('')}<tr><td>web_password（网页密码）</td><td><input data-s="web_password" data-t="str" placeholder="不修改" value=""></td></tr></table>`;
 $('#settings').querySelectorAll('[data-s]').forEach(el=>el.oninput=el.onchange=()=>{const k=el.dataset.s,t=el.dataset.t;
  S[k]=t==='bool'?el.value==='true':t==='num'?Number(el.value):(t==='null'&&el.value===''?null:el.value);if(k==='web_password'&&!el.value)delete S[k];mark()})}
async function loadRaw(){const r=await fetch(location.origin+'/api/raw');$('#raw').value=await r.text();st('已读取原始配置')}
$('#preset').onclick=()=>{const have=new Set(C.options.map(o=>o.name));const add=(C.presets||[]).filter(p=>!have.has(p.name));
 if(!add.length){st('内置预设已经都在列表里了');return}
 add.forEach(p=>C.options.push(Object.assign({pinyin:'',samples:[],enabled:true},JSON.parse(JSON.stringify(p)))));cur=C.options.length-add.length;mark();render();st(`已添加 ${add.length} 个预设选项，记得保存`)};
$('#add').onclick=()=>{C.options.push({name:'新选项',pinyin:'',aliases:[],samples:[],enabled:true,actions:[]});cur=C.options.length-1;mark();render();$('#o-name').select()};
async function saveAll(){if(tab==='raw'){let d;try{d=JSON.parse($('#raw').value)}catch(e){throw new Error('JSON 格式错误：'+e.message)}
  await api('PUT','/api/raw',d)}else{await api('PUT','/api/config',{settings:C.settings,options:C.options})}
  await load();if(tab==='raw')await loadRaw();st('已保存 ✓')}
$('#save').onclick=async()=>{try{await saveAll()}catch(e){st(e.message,1);alert(e.message)}};
$('#reloadraw').onclick=loadRaw;
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=async()=>{if(tab==='raw'&&b.dataset.t!=='raw'){}
 tab=b.dataset.t;document.querySelectorAll('.tabs button').forEach(x=>x.classList.toggle('on',x===b));
 document.querySelectorAll('main>section').forEach(s=>s.classList.toggle('hidden',s.id!=='t-'+tab));
 if(tab==='raw'){if(dirty&&!confirm('网页里有未保存的修改，原始 JSON 显示的是已保存的内容。继续？'))return;loadRaw()}});
async function tgo(){try{const r=await api('POST','/api/match',{text:$('#ttext').value});
 $('#tres').innerHTML=`<p class="mut">拼音：${esc(r.pinyin)}</p><table>${r.ranking.map(m=>`<tr><td>${esc(m.name)}</td><td style="width:80px">${m.score.toFixed(2)}</td></tr>`).join('')}</table>`}catch(e){st(e.message,1)}}
$('#tgo').onclick=tgo;$('#ttext').onkeydown=e=>{if(e.key==='Enter')tgo()};
window.onbeforeunload=e=>{if(dirty){e.preventDefault();return ''}};
load().catch(e=>st(e.message,1));
</script></body></html>
"""
