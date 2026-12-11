"""后台服务：按住 Ctrl 说话 -> 识别 -> 匹配 -> 执行动作。"""
from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import threading
import time

from . import actions, audio, broadlink, cec, matcher
from .asr import Recognizer
from .config import Config
from .injector import create_injector
from .inputsrc import PushToTalk, create_source

log = logging.getLogger(__name__)


def notify(title: str, body: str = "", enabled: bool = True):
    if not enabled or not shutil.which("notify-send"):
        return
    try:
        subprocess.Popen(["notify-send", "-a", "ListenToOne", "-t", "2500", title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def _single_instance():
    """防止重复启动（例如自启动和手动各开了一个）。"""
    import fcntl
    import os
    import sys
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), f"listentoone-{os.getuid()}.lock")
    f = open(path, "w")  # noqa: SIM115
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error("ListenToOne 语音服务已经在运行了")
        sys.exit(1)
    return f


class Daemon:
    def __init__(self, config: Config, dry_run: bool = False):
        self._lock = _single_instance()
        self.cfg = config
        broadlink.configure(config.path.parent / "ir.json")
        self.dry_run = dry_run
        s = self.cfg.settings
        self.recognizer = Recognizer(s["model_path"], 16000)
        self.recorder = audio.Recorder(s.get("input_device"), 16000)
        self.injector = None if dry_run else create_injector(s)
        self.bank = matcher.SampleBank()
        self.jobs: queue.Queue = queue.Queue()
        self._live = None
        self.dictation = None
        if s.get("dictation_enabled", True):
            try:
                from .dictation import Dictation
                self.dictation = Dictation(s.get("dictation_model", ""), s.get("dictation_threads", 4),
                                           s.get("dictation_language", "auto"))
            except Exception as e:  # noqa: BLE001
                log.error("听写不可用: %s", e)
        self.ptt = PushToTalk(create_source(s), s.get("trigger_key", "ctrl"),
                              float(s.get("min_hold", 0.35)),
                              on_start=self._on_start, on_ready=self._on_ready,
                              on_stop=self._on_stop,
                              dictation_key=s.get("dictation_key", "alt") if self.dictation else None)
        self.ptt.on_short = self._on_short

    # --- 回调
    def _on_start(self):
        # 边录边做自由识别，松开后几乎不用再等
        try:
            self._live = self.recognizer.live()
        except Exception as e:  # noqa: BLE001
            log.debug("实时识别不可用: %s", e)
            self._live = None
        self.recorder.start(self._live.feed if self._live else None)

    def _on_ready(self, mode: str = "command"):
        log.info("✍ 正在听写……" if mode == "dictation" else "🎤 正在听……")
        age = self.recorder.data_age()
        if age > 1.0:
            log.warning("麦克风已经 %.1f 秒没有送来数据，这次多半录不到声音（网络麦克风断了？）", age)
        if self.cfg.settings.get("beep", True):
            audio.beep_dictate() if mode == "dictation" else audio.beep_start()

    def _on_short(self, mode: str):
        if self.cfg.settings.get("beep", True):
            audio.beep_short()

    def _on_stop(self, valid: bool, mode: str = "command"):
        # 松键后再收一小段（release_tail，默认 0.4 秒），网络麦克风的声音比按键晚到
        tail = float(self.cfg.settings.get("release_tail", 0.4)) if valid else 0.0
        clip = self.recorder.stop(tail)
        live, self._live = self._live, None
        if mode == "dictation" and live:
            live.cancel()
            live = None
        if valid:
            if self.cfg.settings.get("beep", True):
                audio.beep_dictate_stop() if mode == "dictation" else audio.beep_stop()
            self.jobs.put((clip, live, mode))
        elif live:
            live.cancel()

    # --- 主流程
    def _reload_if_changed(self):
        if self.cfg.changed_on_disk():
            try:
                self.cfg.load()
                self.ptt.trigger = self.cfg.settings.get("trigger_key", "ctrl")
                self.ptt.min_hold = float(self.cfg.settings.get("min_hold", 0.35))
                if self.dictation:
                    self.ptt.dictation_key = self.cfg.settings.get("dictation_key", "alt")
                cec.configure(self.cfg.settings.get("cec_device"), self.cfg.settings.get("cec_address"))
                log.info("配置已重新加载（%d 个选项）", len(self.cfg.options))
            except Exception as e:  # noqa: BLE001
                log.error("重新加载配置失败: %s", e)

    def handle(self, clip, live=None):
        self._reload_if_changed()
        s = self.cfg.settings
        opts = self.cfg.enabled_options()
        if not opts:
            log.warning("还没有任何候选项")
            if live:
                live.cancel()
            return
        peak = int(abs(clip.astype("int32")).max()) if clip.size else 0
        if peak < int(s.get("silent_peak", 30)):
            log.warning("这次录到的声音几乎为零（峰值 %d）：麦克风没有送来声音。"
                        "用的是天气 Pi 网络麦克风时，多半是那边的麦克风卡住了", peak)
        t0 = time.time()
        phrases = [p for o in opts for p in matcher.option_phrases(o)] if s.get("use_grammar", True) else None
        heard = self.recognizer.recognize(clip, phrases, live)
        ranking = matcher.rank(opts, heard, clip, self.cfg, self.bank)
        best = ranking[0]
        log.info("识别: 自由=%r 约束=%r(%.2f)  用时 %.2fs", heard["free"], heard["grammar"],
                 heard["grammar_conf"], time.time() - t0)
        for m in ranking[:3]:
            log.info("   %-12s 总分 %.2f  文字 %.2f  样本 %s", m.name, m.score, m.text_score,
                     "-" if m.audio_score is None else f"{m.audio_score:.2f}")
        second = ranking[1].score if len(ranking) > 1 else 0.0
        if best.score < float(s.get("min_score", 0.65)) or best.score - second < float(s.get("min_margin", 0.05)):
            log.info("没有足够可信的匹配，不执行")
            if s.get("beep", True):
                audio.beep_fail()
            notify("没听清", f"听到：{heard['free'] or heard['grammar'] or '（无）'}", s.get("notify", True))
            return
        if s.get("beep", True):
            audio.beep_ok()
        notify(f"▶ {best.name}", f"匹配度 {best.score:.0%}", s.get("notify", True))
        if self.dry_run:
            log.info("[dry-run] 将执行 %d 个动作", len(best.option.get("actions", [])))
            return
        self.ptt.suppressed.set()
        try:
            time.sleep(0.15)  # 等用户完全松开按键
            self.injector.release_all()
            actions.run_actions(best.option.get("actions", []), self.injector)
        finally:
            time.sleep(0.3)
            self.ptt.suppressed.clear()

    def handle_dictation(self, clip):
        s = self.cfg.settings
        t0 = time.time()
        try:
            text = self.dictation.transcribe(clip)
        except Exception as e:  # noqa: BLE001
            log.error("听写失败: %s", e)
            text = ""
        log.info("听写: %r  （%.1f 秒语音，用时 %.2fs）", text, clip.size / 16000, time.time() - t0)
        if not text:
            if s.get("beep", True):
                audio.beep_fail()
            notify("没听清", "", s.get("notify", True))
            return
        if self.dry_run:
            log.info("[dry-run] 将输入: %s", text)
            return
        self.ptt.wait_keys_released()  # Alt 还按着时输入会变成 Alt+字母
        self.ptt.suppressed.set()
        try:
            self.injector.release_all()
            self.injector.type_text(text)
        finally:
            time.sleep(0.2)
            self.ptt.suppressed.clear()

    def _exec_option(self, option: dict):
        """网页编辑器里点“立即执行”。"""
        if self.dry_run:
            log.info("[dry-run] 网页请求执行「%s」", option.get("name"))
            return
        self.ptt.suppressed.set()
        try:
            self.injector.release_all()
            actions.run_actions(option.get("actions", []), self.injector)
        finally:
            time.sleep(0.3)
            self.ptt.suppressed.clear()

    def _start_web(self):
        if not self.cfg.settings.get("web_enabled", True):
            return None
        try:
            from .webui import WebServer
            web = WebServer(self.cfg.path, self.cfg.settings, exec_option=self._exec_option,
                            recorder=self.recorder)
            web.start()
            return web
        except Exception as e:  # noqa: BLE001
            log.error("网页编辑器启动失败: %s", e)
            return None

    def run(self):
        s = self.cfg.settings
        cec.configure(s.get("cec_device"), s.get("cec_address"))
        if s.get("cec_init", True):
            cec.init_async()
        self.ptt.start()
        self.web = self._start_web()
        trig = self.cfg.settings.get("trigger_key", "ctrl")
        log.info("ListenToOne 已启动：按住 %s 说出选项名称，松开后执行。Ctrl+C 退出。", trig)
        notify("ListenToOne 已启动", f"按住 {trig} 说话", self.cfg.settings.get("notify", True))
        worker = threading.Thread(target=self._worker, daemon=True)
        worker.start()
        last_beat = time.time()
        try:
            while True:
                time.sleep(2)
                self._reload_if_changed()
                if time.time() - last_beat >= 3600:
                    # 每小时一行：日志长时间一片空白时，能分清是“没人按”还是“按键根本没收到”
                    st = self.ptt.stats
                    log.info("心跳：过去一小时收到输入事件 %d 个，按下 %s %d 次，开始录音 %d 次；"
                             "麦克风 %.1f 秒前有数据", st["events"], trig, st["presses"], st["ready"],
                             self.recorder.data_age())
                    self.ptt.stats = {"events": 0, "presses": 0, "ready": 0}
                    last_beat = time.time()
        except KeyboardInterrupt:
            pass
        finally:
            self.recorder.close()
            if self.injector:
                self.injector.close()

    def _worker(self):
        while True:
            clip, live, mode = self.jobs.get()
            try:
                if mode == "dictation" and self.dictation:
                    self.handle_dictation(clip)
                else:
                    self.handle(clip, live)
            except Exception:  # noqa: BLE001
                log.exception("处理语音时出错")
