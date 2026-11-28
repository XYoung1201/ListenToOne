"""图形化配置编辑器（tkinter，树莓派 OS 自带）。"""
from __future__ import annotations

import copy
import json
import logging
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import actions, audio, keys, matcher
from .config import DEFAULT_SETTINGS, Config, new_option

log = logging.getLogger(__name__)

TK_KEYSYM = {
    "control_l": "ctrl_l", "control_r": "ctrl_r", "shift_l": "shift_l", "shift_r": "shift_r",
    "alt_l": "alt_l", "alt_r": "alt_r", "super_l": "super_l", "super_r": "super_r",
    "meta_l": "alt_l", "meta_r": "alt_r", "iso_level3_shift": "alt_r",
    "return": "enter", "kp_enter": "enter", "escape": "esc", "tab": "tab", "iso_left_tab": "tab",
    "space": "space", "backspace": "backspace", "delete": "delete", "insert": "insert",
    "home": "home", "end": "end", "prior": "page_up", "next": "page_down",
    "up": "up", "down": "down", "left": "left", "right": "right", "caps_lock": "caps_lock",
    "print": "print_screen", "menu": "menu",
    "minus": "-", "equal": "=", "bracketleft": "[", "bracketright": "]", "backslash": "\\",
    "semicolon": ";", "apostrophe": "'", "comma": ",", "period": ".", "slash": "/", "grave": "`",
    "exclam": "1", "at": "2", "numbersign": "3", "dollar": "4", "percent": "5",
    "asciicircum": "6", "ampersand": "7", "asterisk": "8", "parenleft": "9", "parenright": "0",
    "underscore": "-", "plus": "=", "braceleft": "[", "braceright": "]", "bar": "\\",
    "colon": ";", "quotedbl": "'", "less": ",", "greater": ".", "question": "/", "asciitilde": "`",
}


def tk_key_name(event) -> str | None:
    ks = (event.keysym or "").lower()
    if ks in TK_KEYSYM:
        return TK_KEYSYM[ks]
    if len(ks) == 1:
        return keys.normalize(ks)
    if ks.startswith("f") and ks[1:].isdigit():
        return ks
    return None


def pick_point(root) -> tuple[int, int] | None:
    """全屏半透明遮罩，点击即返回屏幕坐标；Esc 取消。"""
    result = {}
    win = tk.Toplevel(root)
    win.attributes("-fullscreen", True)
    try:
        win.attributes("-alpha", 0.35)
    except tk.TclError:
        pass
    win.configure(bg="black", cursor="crosshair")
    lbl = tk.Label(win, text="点击要操作的位置（Esc 取消）", fg="white", bg="black",
                   font=("Sans", 20))
    lbl.place(relx=0.5, rely=0.05, anchor="n")
    pos = tk.Label(win, text="", fg="yellow", bg="black", font=("Sans", 14))
    pos.place(relx=0.5, rely=0.12, anchor="n")

    def on_click(e):
        result["p"] = (e.x_root, e.y_root)
        win.destroy()

    win.bind("<Button-1>", on_click)
    win.bind("<Motion>", lambda e: pos.config(text=f"{e.x_root}, {e.y_root}"))
    win.bind("<Escape>", lambda e: win.destroy())
    win.focus_force()
    win.grab_set()
    root.wait_window(win)
    return result.get("p")


# ===================================================================== 动作编辑
class ActionDialog(tk.Toplevel):
    def __init__(self, app: "App", action: dict):
        super().__init__(app.root)
        self.app = app
        self.action = copy.deepcopy(action)
        self.result = None
        t = self.action["type"]
        self.title(f"编辑动作 - {actions.ACTION_TYPES[t][0]}")
        self.transient(app.root)
        self.vars: dict[str, tk.Variable] = {}
        frm = ttk.Frame(self, padding=12)
        frm.pack(fill="both", expand=True)
        self.frm = frm
        self.row = 0
        getattr(self, f"_build_{t}")()
        btns = ttk.Frame(frm)
        btns.grid(row=99, column=0, columnspan=3, pady=(12, 0), sticky="e")
        ttk.Button(btns, text="试运行", command=self._try).pack(side="left", padx=4)
        ttk.Button(btns, text="确定", command=self._ok).pack(side="left", padx=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left", padx=4)
        self.grab_set()

    # ---- 控件工具
    def _entry(self, label, key, width=48, browse=None):
        ttk.Label(self.frm, text=label).grid(row=self.row, column=0, sticky="w", pady=3)
        v = tk.StringVar(value="" if self.action.get(key) is None else str(self.action.get(key)))
        self.vars[key] = v
        ttk.Entry(self.frm, textvariable=v, width=width).grid(row=self.row, column=1, sticky="we")
        if browse:
            ttk.Button(self.frm, text="浏览…", command=lambda: self._browse(v, browse)).grid(
                row=self.row, column=2, padx=4)
        self.row += 1
        return v

    def _combo(self, label, key, values):
        ttk.Label(self.frm, text=label).grid(row=self.row, column=0, sticky="w", pady=3)
        v = tk.StringVar(value=str(self.action.get(key, values[0])))
        self.vars[key] = v
        ttk.Combobox(self.frm, textvariable=v, values=values, width=20).grid(
            row=self.row, column=1, sticky="w")
        self.row += 1
        return v

    def _hint(self, text):
        ttk.Label(self.frm, text=text, foreground="#666", wraplength=420, justify="left").grid(
            row=self.row, column=0, columnspan=3, sticky="w", pady=(2, 6))
        self.row += 1

    def _browse(self, var, kind):
        p = filedialog.askdirectory() if kind == "dir" else filedialog.askopenfilename()
        if p:
            var.set(p)

    def _pick_btn(self):
        def pick():
            self.withdraw()
            self.app.root.withdraw()
            time.sleep(0.2)
            p = pick_point(self.app.root)
            self.app.root.deiconify()
            self.deiconify()
            if p:
                self.vars["x"].set(str(p[0]))
                self.vars["y"].set(str(p[1]))
        ttk.Button(self.frm, text="在屏幕上拾取坐标", command=pick).grid(
            row=self.row, column=1, sticky="w", pady=4)
        self.row += 1

    # ---- 各类型表单
    def _build_open_url(self):
        self._entry("网址", "url")
        self._hint("例如 https://www.bilibili.com ，用系统默认浏览器打开。")

    def _build_open(self):
        self._entry("文件/目录", "target", browse="file")
        self._hint("用系统默认程序打开（xdg-open），例如一个 PDF、视频或文件夹。")

    def _build_run(self):
        self._entry("命令", "command", browse="file")
        v = tk.BooleanVar(value=bool(self.action.get("wait")))
        self.vars["wait"] = v
        ttk.Checkbutton(self.frm, text="等待命令结束再执行下一步", variable=v).grid(
            row=self.row, column=1, sticky="w")
        self.row += 1
        self._hint("通过 Shell 执行，例如：chromium-browser、vlc ~/a.mp4、"
                   "python3 ~/script.py、lxterminal -e htop")

    def _build_hotkey(self):
        k = self.action.get("keys", "")
        self.action["keys"] = "+".join(k) if isinstance(k, list) else k
        v = self._entry("组合键", "keys", width=30)
        cap = ttk.Button(self.frm, text="按键捕获", command=lambda: self._capture(v))
        cap.grid(row=self.row - 1, column=2, padx=4)
        self._hint("用 + 连接，例如 ctrl+alt+t、super、alt+f4、ctrl+shift+esc、enter。"
                   "点“按键捕获”后直接按下组合键。")

    def _capture(self, var):
        pressed: list[str] = []
        down: set[str] = set()
        top = tk.Toplevel(self)
        top.title("按下组合键")
        ttk.Label(top, text="请按下组合键，全部松开后自动完成", padding=20).pack()
        shown = ttk.Label(top, text="", font=("Sans", 16), padding=10)
        shown.pack()

        def kd(e):
            n = tk_key_name(e)
            if n and n not in down:
                down.add(n)
                if n not in pressed:
                    pressed.append(n)
                shown.config(text="+".join(pressed))
            return "break"

        def ku(e):
            n = tk_key_name(e)
            down.discard(n)
            if not down and pressed:
                mods = [p for p in pressed if p in keys.MODIFIER_NAMES]
                rest = [p for p in pressed if p not in keys.MODIFIER_NAMES]
                var.set("+".join(mods + rest))
                top.destroy()
            return "break"

        top.bind("<KeyPress>", kd)
        top.bind("<KeyRelease>", ku)
        top.transient(self)
        top.focus_force()
        top.grab_set()

    def _build_key_down(self):
        self._combo("按键", "key", keys.ALL_KEYS)

    _build_key_up = _build_key_down

    def _build_type_text(self):
        ttk.Label(self.frm, text="文字").grid(row=self.row, column=0, sticky="nw")
        self.text = tk.Text(self.frm, width=48, height=6)
        self.text.insert("1.0", self.action.get("text", ""))
        self.text.grid(row=self.row, column=1, columnspan=2, sticky="we")
        self.row += 1
        self._hint("英文直接逐键输入；中文需要安装 wtype（Wayland）或 xdotool（X11），否则通过剪贴板粘贴。")

    def _build_mouse_move(self):
        self._entry("X", "x", 10)
        self._entry("Y", "y", 10)
        self._pick_btn()

    def _build_click(self):
        self._combo("按钮", "button", ["left", "right", "middle"])
        self._entry("次数", "count", 10)
        self._entry("X（留空=当前位置）", "x", 10)
        self._entry("Y（留空=当前位置）", "y", 10)
        self._pick_btn()

    def _build_scroll(self):
        self._entry("垂直 dy（正=向上）", "dy", 10)
        self._entry("水平 dx", "dx", 10)

    def _build_delay(self):
        self._entry("等待秒数", "seconds", 10)

    def _build_projector(self):
        self._combo("电源", "power", list(actions.cec.POWER_MODES))
        self._hint("通过 HDMI-CEC 控制投影仪：on=开机，off=关机（待机），toggle=开着就关、关着就开，"
                   "status=查询状态并弹出通知。使用哪个 HDMI 口在设置里的 cec_device 修改。")

    def _build_ir(self):
        store = actions.broadlink.load_store()
        self._combo("设备", "device", [d["key"] for d in store["devices"]])
        self._combo("红外码", "code", list(store["codes"]))
        self._entry("重复次数", "repeat", 10)
        self._hint("通过局域网里的博联 RM 红外遥控发射红外码。设备和红外码保存在 "
                   f"{actions.broadlink.store_path()}，可在网页编辑器里点「学习新按键」学习新的码；"
                   "红外码也可以直接填博联格式的 hex（26 开头）。pc_power = 次卧工作站电源。")

    def _build_macro(self):
        self._entry("回放速度倍数", "speed", 10)
        ttk.Label(self.frm, text="事件 (JSON)").grid(row=self.row, column=0, sticky="nw")
        self.text = tk.Text(self.frm, width=60, height=16, font=("Monospace", 9))
        self.text.insert("1.0", "[\n" + ",\n".join(json.dumps(e, ensure_ascii=False)
                                                   for e in self.action.get("events", [])) + "\n]")
        self.text.grid(row=self.row, column=1, columnspan=2, sticky="nsew")
        self.row += 1
        ttk.Button(self.frm, text="重新录制", command=self._rerecord).grid(
            row=self.row, column=1, sticky="w", pady=4)
        self.row += 1
        self._hint("可以直接修改 JSON：t 为秒数时间点；e 为 key_down/key_up/move/rmove/"
                   "btn_down/btn_up/scroll。")

    def _rerecord(self):
        def done(events):
            self.text.delete("1.0", "end")
            self.text.insert("1.0", "[\n" + ",\n".join(json.dumps(e, ensure_ascii=False)
                                                       for e in events) + "\n]")
        self.app.record_macro(done, hide=[self])

    # ---- 收集结果
    def _collect(self) -> dict | None:
        a = copy.deepcopy(self.action)
        try:
            for k, v in self.vars.items():
                val = v.get()
                if k in ("x", "y"):
                    a[k] = int(float(val)) if str(val).strip() not in ("", "None") else None
                elif k in ("count", "dy", "dx", "repeat"):
                    a[k] = int(float(val or 0))
                elif k in ("seconds", "speed"):
                    a[k] = float(val or 0)
                else:
                    a[k] = val
            if a["type"] == "type_text":
                a["text"] = self.text.get("1.0", "end-1c")
            if a["type"] == "macro":
                a["events"] = json.loads(self.text.get("1.0", "end"))
            if a["type"] == "mouse_move" and (a.get("x") is None or a.get("y") is None):
                raise ValueError("请填写坐标")
            if a["type"] == "projector" and a.get("power") not in actions.cec.POWER_MODES:
                raise ValueError("电源只能是 on / off / toggle / status")
            if a["type"] == "hotkey":
                bad = [k for k in keys.parse_combo(a["keys"]) if not keys.is_known(k)]
                if bad:
                    raise ValueError(f"无法识别的按键: {', '.join(bad)}")
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("输入有误", str(e), parent=self)
            return None
        return a

    def _ok(self):
        a = self._collect()
        if a is not None:
            self.result = a
            self.destroy()

    def _try(self):
        a = self._collect()
        if a is not None:
            self.app.run_actions_async([a], delay=1.0)


# ===================================================================== 设置
class SettingsDialog(tk.Toplevel):
    LABELS = {
        "model_path": "Vosk 模型目录", "trigger_key": "按住说话的键", "min_hold": "最短按住时间(秒)",
        "min_score": "最低匹配分(0~1)", "min_margin": "领先第二名至少", "text_weight": "文字权重", "audio_weight": "录音样本权重",
        "fuzzy_pinyin": "模糊拼音(平翘舌/前后鼻音/n-l)", "use_grammar": "用候选项约束识别",
        "input_device": "麦克风设备", "sample_rate": "采样率", "listen_backend": "按键监听后端",
        "input_backend": "模拟输入后端", "screen_width": "屏幕宽(0=自动)",
        "screen_height": "屏幕高(0=自动)", "beep": "提示音", "notify": "桌面通知",
    }
    CHOICES = {
        "trigger_key": ["ctrl", "ctrl_l", "ctrl_r", "alt_r", "super_r", "f12"],
        "listen_backend": ["auto", "pynput", "evdev"],
        "input_backend": ["auto", "pynput", "uinput"],
    }

    def __init__(self, app: "App"):
        super().__init__(app.root)
        self.app = app
        self.title("设置")
        self.transient(app.root)
        frm = ttk.Frame(self, padding=12)
        frm.pack(fill="both", expand=True)
        self.vars = {}
        s = app.cfg.settings
        devices = [""] + audio.input_device_choices()
        for r, key in enumerate(DEFAULT_SETTINGS):
            ttk.Label(frm, text=self.LABELS.get(key, key)).grid(row=r, column=0, sticky="w", pady=2)
            val = s.get(key)
            if isinstance(DEFAULT_SETTINGS[key], bool):
                v = tk.BooleanVar(value=bool(val))
                ttk.Checkbutton(frm, variable=v).grid(row=r, column=1, sticky="w")
            else:
                v = tk.StringVar(value="" if val is None else str(val))
                if key in self.CHOICES or key == "input_device":
                    vals = self.CHOICES.get(key, devices)
                    ttk.Combobox(frm, textvariable=v, values=vals, width=40).grid(
                        row=r, column=1, sticky="we")
                else:
                    ttk.Entry(frm, textvariable=v, width=42).grid(row=r, column=1, sticky="we")
                if key == "model_path":
                    ttk.Button(frm, text="浏览…", command=lambda v=v: v.set(
                        filedialog.askdirectory() or v.get())).grid(row=r, column=2, padx=4)
            self.vars[key] = v
        b = ttk.Frame(frm)
        b.grid(row=100, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(b, text="确定", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        self.grab_set()

    def _ok(self):
        s = self.app.cfg.settings
        try:
            for key, v in self.vars.items():
                default = DEFAULT_SETTINGS[key]
                val = v.get()
                if isinstance(default, bool):
                    s[key] = bool(val)
                elif isinstance(default, int) and not isinstance(default, bool):
                    s[key] = int(float(val or 0))
                elif isinstance(default, float):
                    s[key] = float(val)
                elif key == "input_device":
                    s[key] = audio.parse_device(val)
                else:
                    s[key] = val
        except ValueError as e:
            messagebox.showerror("输入有误", str(e), parent=self)
            return
        self.app.mark_dirty()
        self.app.reset_engines()
        self.destroy()


# ===================================================================== 主窗口
class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        actions.broadlink.configure(cfg.path.parent / "ir.json")
        self.root = tk.Tk()
        self.root.title("ListenToOne 语音指令配置")
        self.root.geometry("980x640")
        self.cur: int | None = None
        self.dirty = False
        self._mic: audio.Recorder | None = None
        self._recognizer = None
        self._sample_recording = False
        self._service: subprocess.Popen | None = None
        self.bank = matcher.SampleBank()
        self._injector = None
        self._build()
        self.refresh_list()
        if self.cfg.options:
            self.select(0)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------ 构建界面
    def _build(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        top = ttk.Frame(self.root, padding=(8, 6))
        top.pack(fill="x")
        ttk.Button(top, text="💾 保存", command=self.save).pack(side="left")
        ttk.Button(top, text="⚙ 设置", command=lambda: SettingsDialog(self)).pack(side="left", padx=4)
        self.test_btn = ttk.Button(top, text="🎤 按住测试识别")
        self.test_btn.pack(side="left", padx=4)
        self.test_btn.bind("<ButtonPress-1>", self._test_press)
        self.test_btn.bind("<ButtonRelease-1>", self._test_release)
        self.svc_btn = ttk.Button(top, text="▶ 启动语音服务", command=self.toggle_service)
        self.svc_btn.pack(side="left", padx=4)
        self.status = tk.StringVar(value=f"配置文件: {self.cfg.path}")
        ttk.Label(self.root, textvariable=self.status, relief="sunken", anchor="w",
                  padding=(6, 2)).pack(side="bottom", fill="x")

        pw = ttk.PanedWindow(self.root, orient="horizontal")
        pw.pack(fill="both", expand=True, padx=8, pady=4)

        # 左：选项列表
        left = ttk.Frame(pw)
        pw.add(left, weight=1)
        ttk.Label(left, text="候选项").pack(anchor="w")
        self.opt_list = tk.Listbox(left, exportselection=False, font=("Sans", 12))
        self.opt_list.pack(fill="both", expand=True)
        self.opt_list.bind("<<ListboxSelect>>", lambda e: self._on_select())
        lb = ttk.Frame(left)
        lb.pack(fill="x", pady=4)
        for txt, cmd in (("新增", self.add_option), ("复制", self.dup_option),
                         ("删除", self.del_option), ("↑", lambda: self.move_option(-1)),
                         ("↓", lambda: self.move_option(1))):
            ttk.Button(lb, text=txt, width=5, command=cmd).pack(side="left", padx=1)

        # 右：编辑区
        right = ttk.Frame(pw, padding=(10, 0))
        pw.add(right, weight=3)
        self.right = right
        g = ttk.LabelFrame(right, text="选项", padding=8)
        g.pack(fill="x")
        self.v_name = tk.StringVar()
        self.v_pinyin = tk.StringVar()
        self.v_alias = tk.StringVar()
        self.v_enabled = tk.BooleanVar(value=True)
        ttk.Label(g, text="文字").grid(row=0, column=0, sticky="w")
        e = ttk.Entry(g, textvariable=self.v_name, width=40, font=("Sans", 12))
        e.grid(row=0, column=1, sticky="we")
        e.bind("<FocusOut>", lambda ev: self._name_changed())
        ttk.Checkbutton(g, text="启用", variable=self.v_enabled,
                        command=self.mark_dirty).grid(row=0, column=2, padx=6)
        ttk.Label(g, text="拼音").grid(row=1, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.v_pinyin, width=40).grid(row=1, column=1, sticky="we", pady=3)
        ttk.Button(g, text="自动生成", command=self._auto_pinyin).grid(row=1, column=2, padx=6)
        ttk.Label(g, text="别名").grid(row=2, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.v_alias, width=40).grid(row=2, column=1, sticky="we")
        ttk.Label(g, text="拼音可修正多音字，多个读法用 | 分隔；别名用逗号分隔（说任一个都能触发）",
                  foreground="#666").grid(row=3, column=1, columnspan=2, sticky="w")
        g.columnconfigure(1, weight=1)
        for v in (self.v_name, self.v_pinyin, self.v_alias):
            v.trace_add("write", lambda *a: self.mark_dirty())

        # 录音样本
        sf = ttk.LabelFrame(right, text="录音样本（可选，录 2~3 遍自己说这个选项，可提高准确率）", padding=8)
        sf.pack(fill="x", pady=6)
        self.sample_list = tk.Listbox(sf, height=3, exportselection=False)
        self.sample_list.pack(side="left", fill="x", expand=True)
        sb = ttk.Frame(sf)
        sb.pack(side="left", padx=6)
        self.rec_btn = ttk.Button(sb, text="● 录音", command=self.toggle_sample_record)
        self.rec_btn.pack(fill="x")
        ttk.Button(sb, text="▶ 播放", command=self.play_sample).pack(fill="x", pady=2)
        ttk.Button(sb, text="删除", command=self.del_sample).pack(fill="x")
        self.level = ttk.Progressbar(sf, orient="vertical", length=60, maximum=0.3)
        self.level.pack(side="left")

        # 动作
        af = ttk.LabelFrame(right, text="动作（按顺序执行）", padding=8)
        af.pack(fill="both", expand=True)
        self.act_list = tk.Listbox(af, exportselection=False, font=("Sans", 11))
        self.act_list.pack(side="left", fill="both", expand=True)
        self.act_list.bind("<Double-Button-1>", lambda e: self.edit_action())
        ab = ttk.Frame(af)
        ab.pack(side="left", fill="y", padx=6)
        mb = ttk.Menubutton(ab, text="＋ 添加动作")
        menu = tk.Menu(mb, tearoff=False)
        for t, (label, _) in actions.ACTION_TYPES.items():
            if t == "macro":
                continue
            menu.add_command(label=label, command=lambda t=t: self.add_action(t))
        mb["menu"] = menu
        mb.pack(fill="x")
        ttk.Button(ab, text="⏺ 录制键鼠宏", command=self.add_macro).pack(fill="x", pady=(6, 2))
        for txt, cmd in (("编辑", self.edit_action), ("删除", self.del_action),
                         ("上移", lambda: self.move_action(-1)), ("下移", lambda: self.move_action(1))):
            ttk.Button(ab, text=txt, command=cmd).pack(fill="x", pady=1)
        ttk.Button(ab, text="▶ 试运行全部", command=self.try_all).pack(fill="x", pady=(10, 0))

    # ------------------------------------------------------------ 通用
    def mark_dirty(self):
        self.dirty = True
        self.root.title("ListenToOne 语音指令配置 *")

    def set_status(self, text):
        self.status.set(text)

    @property
    def option(self) -> dict | None:
        if self.cur is None or self.cur >= len(self.cfg.options):
            return None
        return self.cfg.options[self.cur]

    def commit_fields(self):
        o = self.option
        if not o:
            return
        o["name"] = self.v_name.get().strip()
        o["pinyin"] = self.v_pinyin.get().strip()
        o["aliases"] = [a.strip() for a in self.v_alias.get().replace("，", ",").split(",") if a.strip()]
        o["enabled"] = bool(self.v_enabled.get())

    def refresh_list(self):
        self.opt_list.delete(0, "end")
        for o in self.cfg.options:
            mark = "" if o.get("enabled", True) else "（停用）"
            self.opt_list.insert("end", f"{o.get('name') or '(未命名)'}{mark}")
        if self.cur is not None and self.cur < len(self.cfg.options):
            self.opt_list.selection_set(self.cur)

    def _on_select(self):
        sel = self.opt_list.curselection()
        if sel:
            self.commit_fields()
            self.select(sel[0])

    def select(self, idx):
        self.cur = idx
        o = self.option
        dirty = self.dirty
        self.v_name.set(o.get("name", ""))
        self.v_pinyin.set(o.get("pinyin", ""))
        self.v_alias.set(", ".join(o.get("aliases", [])))
        self.v_enabled.set(o.get("enabled", True))
        self.dirty = dirty
        if not dirty:
            self.root.title("ListenToOne 语音指令配置")
        self.opt_list.selection_clear(0, "end")
        self.opt_list.selection_set(idx)
        self.refresh_samples()
        self.refresh_actions()

    def _name_changed(self):
        self.commit_fields()
        if self.option is not None and not self.v_pinyin.get().strip():
            self._auto_pinyin()
        self.refresh_list()

    def _auto_pinyin(self):
        self.v_pinyin.set(matcher.pinyin_string(self.v_name.get()))

    # ------------------------------------------------------------ 选项增删
    def add_option(self):
        self.commit_fields()
        self.cfg.options.append(new_option(f"新选项{len(self.cfg.options) + 1}"))
        self.mark_dirty()
        self.refresh_list()
        self.select(len(self.cfg.options) - 1)

    def dup_option(self):
        o = self.option
        if not o:
            return
        self.commit_fields()
        c = copy.deepcopy(o)
        c.update(id=new_option()["id"], name=o["name"] + " 副本", samples=[])
        self.cfg.options.insert(self.cur + 1, c)
        self.mark_dirty()
        self.refresh_list()
        self.select(self.cur + 1)

    def del_option(self):
        o = self.option
        if not o or not messagebox.askyesno("删除", f"删除选项「{o['name']}」？"):
            return
        self.cfg.options.pop(self.cur)
        self.mark_dirty()
        self.cur = None
        self.refresh_list()
        if self.cfg.options:
            self.select(0)

    def move_option(self, d):
        if self.cur is None:
            return
        j = self.cur + d
        if 0 <= j < len(self.cfg.options):
            self.commit_fields()
            ops = self.cfg.options
            ops[self.cur], ops[j] = ops[j], ops[self.cur]
            self.cur = j
            self.mark_dirty()
            self.refresh_list()
            self.select(j)

    # ------------------------------------------------------------ 录音样本
    def mic(self) -> audio.Recorder:
        if self._mic is None:
            self._mic = audio.Recorder(self.cfg.settings.get("input_device"))
            self._level_loop()
        return self._mic

    def _level_loop(self):
        if self._mic is not None:
            self.level["value"] = self._mic.level if self._mic.recording else 0
            self.root.after(80, self._level_loop)

    def refresh_samples(self):
        self.sample_list.delete(0, "end")
        o = self.option
        for s in (o or {}).get("samples", []):
            self.sample_list.insert("end", s)

    def toggle_sample_record(self):
        o = self.option
        if not o:
            return
        try:
            mic = self.mic()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("麦克风", str(e))
            return
        if not self._sample_recording:
            mic.start()
            self._sample_recording = True
            self.rec_btn.config(text="■ 停止")
            self.set_status(f"正在录音：请说「{o['name']}」，然后点停止")
        else:
            clip = mic.stop()
            self._sample_recording = False
            self.rec_btn.config(text="● 录音")
            clip = audio.trim_silence(clip)
            if clip.size < 16000 * 0.25:
                self.set_status("录音太短，已丢弃")
                return
            rel = self.cfg.new_sample_relpath(o)
            audio.save_wav(self.cfg.sample_path(rel), clip)
            o.setdefault("samples", []).append(rel)
            self.mark_dirty()
            self.refresh_samples()
            self.set_status(f"已保存样本 {rel}（{clip.size / 16000:.1f} 秒）")

    def play_sample(self):
        o, sel = self.option, self.sample_list.curselection()
        if o and sel:
            try:
                a, sr = audio.load_wav(self.cfg.sample_path(o["samples"][sel[0]]))
                audio.play(a, sr)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("播放失败", str(e))

    def del_sample(self):
        o, sel = self.option, self.sample_list.curselection()
        if o and sel:
            rel = o["samples"].pop(sel[0])
            try:
                self.cfg.sample_path(rel).unlink()
            except OSError:
                pass
            self.mark_dirty()
            self.refresh_samples()

    # ------------------------------------------------------------ 动作
    def refresh_actions(self, keep: int | None = None):
        self.act_list.delete(0, "end")
        for i, a in enumerate((self.option or {}).get("actions", [])):
            self.act_list.insert("end", f"{i + 1}. {actions.describe(a)}")
        if keep is not None and 0 <= keep < self.act_list.size():
            self.act_list.selection_set(keep)

    def _sel_action(self) -> int | None:
        s = self.act_list.curselection()
        return s[0] if s else None

    def add_action(self, t):
        o = self.option
        if not o:
            return
        a = {"type": t, **copy.deepcopy(actions.ACTION_TYPES[t][1])}
        dlg = ActionDialog(self, a)
        self.root.wait_window(dlg)
        if dlg.result:
            i = self._sel_action()
            pos = len(o["actions"]) if i is None else i + 1
            o["actions"].insert(pos, dlg.result)
            self.mark_dirty()
            self.refresh_actions(pos)

    def edit_action(self):
        o, i = self.option, self._sel_action()
        if o is None or i is None:
            return
        dlg = ActionDialog(self, o["actions"][i])
        self.root.wait_window(dlg)
        if dlg.result:
            o["actions"][i] = dlg.result
            self.mark_dirty()
            self.refresh_actions(i)

    def del_action(self):
        o, i = self.option, self._sel_action()
        if o is not None and i is not None:
            o["actions"].pop(i)
            self.mark_dirty()
            self.refresh_actions(min(i, len(o["actions"]) - 1))

    def move_action(self, d):
        o, i = self.option, self._sel_action()
        if o is None or i is None:
            return
        j = i + d
        if 0 <= j < len(o["actions"]):
            o["actions"][i], o["actions"][j] = o["actions"][j], o["actions"][i]
            self.mark_dirty()
            self.refresh_actions(j)

    def record_macro(self, on_done, hide=()):
        if not messagebox.askokcancel(
                "录制键鼠宏",
                "点击确定后窗口会隐藏，3 秒后开始录制你的键盘和鼠标操作。\n按 Esc 结束录制。"):
            return
        for w in hide:
            w.withdraw()
        self.root.withdraw()
        result = {}

        def worker():
            from .inputsrc import MacroRecorder
            time.sleep(3)
            audio.beep_start()
            try:
                result["events"] = MacroRecorder(self.cfg.settings).record()
            except Exception as e:  # noqa: BLE001
                result["error"] = str(e)
            audio.beep_ok()

        th = threading.Thread(target=worker, daemon=True)
        th.start()

        def poll():
            if th.is_alive():
                self.root.after(200, poll)
                return
            self.root.deiconify()
            for w in hide:
                w.deiconify()
            if "error" in result:
                messagebox.showerror("录制失败", result["error"])
                return
            ev = result.get("events", [])
            self.set_status(f"录制完成：{len(ev)} 个事件")
            on_done(ev)

        self.root.after(200, poll)

    def add_macro(self):
        o = self.option
        if not o:
            return

        def done(events):
            if not events:
                return
            i = self._sel_action()
            pos = len(o["actions"]) if i is None else i + 1
            o["actions"].insert(pos, {"type": "macro", "events": events, "speed": 1.0})
            self.mark_dirty()
            self.refresh_actions(pos)

        self.record_macro(done)

    def injector(self):
        if self._injector is None:
            from .injector import create_injector
            self._injector = create_injector(self.cfg.settings)
        return self._injector

    def run_actions_async(self, acts, delay=1.5):
        self.set_status(f"{delay:.1f} 秒后开始执行……")

        def worker():
            time.sleep(delay)
            try:
                errs = actions.run_actions(acts, self.injector())
            except Exception as e:  # noqa: BLE001
                errs = [str(e)]
            self.root.after(0, lambda: self.set_status("执行完成" if not errs else "；".join(errs)))

        threading.Thread(target=worker, daemon=True).start()

    def try_all(self):
        o = self.option
        if o:
            self.run_actions_async(o.get("actions", []))

    # ------------------------------------------------------------ 识别测试
    def reset_engines(self):
        self._recognizer = None
        if self._mic:
            self._mic.close()
            self._mic = None
        if self._injector:
            self._injector.close()
            self._injector = None

    def _test_press(self, _e):
        try:
            self.mic().start()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("麦克风", str(e))
            return
        self.set_status("🎤 正在听……松开按钮结束")

    def _test_release(self, _e):
        if self._mic is None or not self._mic.recording:
            return
        clip = self._mic.stop()
        self.commit_fields()
        self.set_status("识别中……")

        def worker():
            try:
                if self._recognizer is None:
                    from .asr import Recognizer
                    self._recognizer = Recognizer(self.cfg.settings["model_path"])
                opts = self.cfg.enabled_options()
                phrases = [p for o in opts for p in matcher.option_phrases(o)]
                heard = self._recognizer.recognize(clip, phrases)
                ranking = matcher.rank(opts, heard, clip, self.cfg, self.bank)
                lines = [f"自由识别：{heard['free'] or '（无）'}",
                         f"约束识别：{heard['grammar'] or '（无）'}  置信度 {heard['grammar_conf']:.2f}", ""]
                th = float(self.cfg.settings.get("min_score", 0.65))
                margin = float(self.cfg.settings.get("min_margin", 0.05))
                second = ranking[1].score if len(ranking) > 1 else 0.0
                for i, m in enumerate(ranking[:8]):
                    a = "-" if m.audio_score is None else f"{m.audio_score:.2f}"
                    flag = "✔ 将执行" if i == 0 and m.score >= th and m.score - second >= margin else ""
                    lines.append(f"{m.score:.2f}  (文字 {m.text_score:.2f} / 样本 {a})  {m.name}  {flag}")
                msg = "\n".join(lines)
                self.root.after(0, lambda: (self.set_status("识别完成"),
                                            messagebox.showinfo("识别结果", msg)))
            except Exception as e:  # noqa: BLE001
                err = str(e)
                self.root.after(0, lambda: (self.set_status("识别失败"),
                                            messagebox.showerror("识别失败", err)))

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ 服务 & 保存
    def toggle_service(self):
        if self._service and self._service.poll() is None:
            self._service.terminate()
            self._service = None
            self.svc_btn.config(text="▶ 启动语音服务")
            self.set_status("语音服务已停止")
            return
        self.save()
        self.reset_engines()  # 释放麦克风和虚拟设备
        self._service = subprocess.Popen([sys.executable, "-m", "listentoone", "--config",
                                          str(self.cfg.path), "run"])
        self.svc_btn.config(text="■ 停止语音服务")
        self.set_status("语音服务运行中：按住 Ctrl 说话（日志见启动 GUI 的终端）")

    def save(self):
        self.commit_fields()
        self.cfg.save()
        self.dirty = False
        self.root.title("ListenToOne 语音指令配置")
        self.refresh_list()
        self.set_status(f"已保存到 {self.cfg.path}（运行中的服务会自动重新加载）")

    def on_close(self):
        if self.dirty:
            r = messagebox.askyesnocancel("退出", "有未保存的修改，是否保存？")
            if r is None:
                return
            if r:
                self.save()
        if self._service and self._service.poll() is None:
            if messagebox.askyesno("退出", "关闭窗口后是否继续运行语音服务？"):
                self._service = None
            else:
                self._service.terminate()
        self.reset_engines()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main(cfg: Config):
    App(cfg).run()
