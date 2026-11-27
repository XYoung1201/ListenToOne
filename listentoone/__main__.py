"""命令行入口：python -m listentoone <命令>"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from . import __version__
from .config import CONFIG_FILE, Config


def _setup_logging(verbose: bool):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")


def cmd_run(args, cfg):
    from .daemon import Daemon
    Daemon(cfg, dry_run=args.dry_run).run()


def cmd_gui(args, cfg):  # noqa: ARG001
    from .gui import main
    main(cfg)


def cmd_web(args, cfg):
    """不启动语音服务，只开网页编辑器。"""
    from .webui import WebServer
    if args.port:
        cfg.settings["web_port"] = args.port
    WebServer(cfg.path, cfg.settings).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def cmd_devices(args, cfg):  # noqa: ARG001
    from . import audio
    try:
        import sounddevice as sd
        print("PortAudio 设备：")
        print(sd.query_devices())
    except Exception as e:  # noqa: BLE001
        print(f"PortAudio 不可用: {e}")
    srcs = audio.pulse_sources()
    if srcs:
        default = audio.pulse_default_source()
        print("\nPipeWire / PulseAudio 麦克风（input_device 填 pulse:名称）：")
        for name, desc in srcs:
            print(f"  {'*' if name == default else ' '} pulse:{name}  ({desc})")
    from .injector import detect_screen_size, session_type
    print(f"\n会话类型: {session_type()}  屏幕: {detect_screen_size()}")


def cmd_match(args, cfg):
    from . import matcher
    ranking = matcher.rank(cfg.enabled_options(), {"free": args.text}, None, cfg)
    print(f"拼音: {matcher.pinyin_string(args.text)}")
    for m in ranking:
        print(f"  {m.score:.3f}  {m.name}")


def cmd_test(args, cfg):
    from . import audio, matcher
    from .asr import Recognizer
    rec = Recognizer(cfg.settings["model_path"])
    mic = audio.Recorder(cfg.settings.get("input_device"))
    input(f"按回车后开始录音 {args.seconds} 秒……")
    mic.start()
    time.sleep(args.seconds)
    clip = mic.stop()
    mic.close()
    opts = cfg.enabled_options()
    phrases = [p for o in opts for p in matcher.option_phrases(o)]
    heard = rec.recognize(clip, phrases)
    print("识别结果:", json.dumps(heard, ensure_ascii=False))
    for m in matcher.rank(opts, heard, clip, cfg):
        a = "-" if m.audio_score is None else f"{m.audio_score:.2f}"
        print(f"  {m.score:.3f}  文字 {m.text_score:.2f}  样本 {a}  {m.name}")


def cmd_record_macro(args, cfg):
    from .inputsrc import MacroRecorder
    print(f"{args.delay} 秒后开始录制，按 Esc 结束……", file=sys.stderr)
    time.sleep(args.delay)
    print("● 录制中", file=sys.stderr)
    events = MacroRecorder(cfg.settings).record()
    print(json.dumps({"type": "macro", "events": events, "speed": 1.0}, ensure_ascii=False, indent=1))


def cmd_exec(args, cfg):
    from . import actions
    from .injector import create_injector
    opt = next((o for o in cfg.options if o["name"] == args.name or o["id"] == args.name), None)
    if not opt:
        sys.exit(f"找不到选项: {args.name}")
    inj = create_injector(cfg.settings)
    time.sleep(args.delay)
    actions.run_actions(opt.get("actions", []), inj)
    inj.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="listentoone", description="按住 Ctrl 说话，触发预设动作（树莓派 5）")
    p.add_argument("--config", default=str(CONFIG_FILE), help="配置文件路径")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="启动后台语音监听（默认）")
    r.add_argument("--dry-run", action="store_true", help="只识别匹配，不执行动作")
    sub.add_parser("gui", help="打开图形化配置编辑器")
    w = sub.add_parser("web", help="只启动局域网网页编辑器（语音服务运行时已自带）")
    w.add_argument("--port", type=int, default=0)
    sub.add_parser("devices", help="列出音频设备与屏幕信息")
    m = sub.add_parser("match", help="用文字测试匹配效果")
    m.add_argument("text")
    t = sub.add_parser("test", help="录一段音测试识别与匹配")
    t.add_argument("--seconds", type=float, default=3)
    rm = sub.add_parser("record-macro", help="录制键鼠宏并输出 JSON")
    rm.add_argument("--delay", type=float, default=3)
    ex = sub.add_parser("exec", help="直接执行某个选项的动作")
    ex.add_argument("name")
    ex.add_argument("--delay", type=float, default=1)
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = Config(args.config).load()
    handler = {"run": cmd_run, "gui": cmd_gui, "devices": cmd_devices, "web": cmd_web, "match": cmd_match,
               "test": cmd_test, "record-macro": cmd_record_macro, "exec": cmd_exec}.get(args.cmd or "run")
    if args.cmd is None:
        args.dry_run = False
    handler(args, cfg)


if __name__ == "__main__":
    main()
