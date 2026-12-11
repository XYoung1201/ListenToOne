import numpy as np

from listentoone import actions, audio, keys, matcher
from listentoone.config import Config


def make_cfg(tmp_path):
    cfg = Config(tmp_path / "config.json").load()  # 写入示例配置
    return cfg


def test_keys_parse():
    assert keys.parse_combo("Ctrl+Alt+T") == ["ctrl_l", "alt_l", "t"]
    assert keys.parse_combo("super") == ["super_l"]
    assert keys.parse_combo("ctrl++") == ["ctrl_l", "="]
    assert keys.normalize("Return") == "enter"
    assert keys.trigger_matches("ctrl", "ctrl_r")
    assert not keys.trigger_matches("ctrl_l", "ctrl_r")
    assert all(keys.is_known(k) for k in ["f5", "a", "9", "/", "page_down"])


def test_evdev_roundtrip():
    for name in keys.ALL_KEYS:
        code = keys.to_evdev(name)
        assert code is not None, name
        assert keys.from_evdev(code) == name


def test_pinyin_match(tmp_path):
    cfg = make_cfg(tmp_path)
    opts = cfg.enabled_options()
    r = matcher.rank(opts, {"free": "打开浏览器"}, None, cfg)
    assert r[0].name == "打开浏览器" and r[0].score > 0.95
    # 同音错字 / 多余的字 / 别名
    assert matcher.rank(opts, {"free": "打开流览器"}, None, cfg)[0].name == "打开浏览器"
    assert matcher.rank(opts, {"free": "帮我打开终端吧"}, None, cfg)[0].name == "打开终端"
    assert matcher.rank(opts, {"free": "命令行"}, None, cfg)[0].name == "打开终端"
    # 平翘舌模糊
    assert matcher.rank(opts, {"free": "打开宗端"}, None, cfg)[0].name == "打开终端"
    # 无关内容得分低
    assert matcher.rank(opts, {"free": "今天天气怎么样"}, None, cfg)[0].score < 0.5


def test_manual_pinyin_override(tmp_path):
    cfg = make_cfg(tmp_path)
    o = {"id": "x", "name": "重庆", "pinyin": "chong qing", "aliases": [], "samples": []}
    assert matcher.rank([o], {"free": "崇庆"}, None, cfg)[0].text_score > 0.95


def _word(freqs, sr=16000, dur=0.6, seed=0):
    rng = np.random.default_rng(seed)
    t = np.arange(int(sr * dur)) / sr
    seg = len(t) // len(freqs)
    out = np.concatenate([np.sin(2 * np.pi * f * t[:seg]) * 0.5 for f in freqs])
    out = out + rng.normal(0, 0.02, out.size)
    sil = np.zeros(int(sr * 0.2))
    return (np.concatenate([sil, out, sil]) * 20000).astype(np.int16)


def test_audio_samples(tmp_path):
    cfg = make_cfg(tmp_path)
    a = {"id": "a", "name": "甲", "samples": ["samples/a.wav"], "aliases": []}
    b = {"id": "b", "name": "乙", "samples": ["samples/b.wav"], "aliases": []}
    audio.save_wav(cfg.sample_path("samples/a.wav"), _word([300, 900, 500], seed=1))
    audio.save_wav(cfg.sample_path("samples/b.wav"), _word([1500, 400, 2200], seed=2))
    q = _word([300, 900, 500], dur=0.7, seed=3)  # 语速稍慢的“甲”
    scores = matcher.audio_scores(q, [a, b], matcher.SampleBank(), cfg)
    assert scores["a"] > scores["b"]
    r = matcher.rank([a, b], {"free": ""}, q, cfg)
    assert r[0].option["id"] == "a"


def test_mfcc_shapes():
    f = audio.mfcc(_word([440]))
    assert f.ndim == 2 and f.shape[1] == 12
    assert audio.dtw_distance(f, f) < 1e-6


class FakeInjector:
    def __init__(self):
        self.log = []

    def __getattr__(self, name):
        return lambda *a, **k: self.log.append((name, a))


def test_macro_playback_releases_keys():
    inj = FakeInjector()
    actions.play_macro([{"t": 0, "e": "key_down", "key": "ctrl_l"},
                        {"t": 0.01, "e": "btn_down", "button": "left", "x": 5, "y": 6}], inj, 10)
    names = [n for n, _ in inj.log]
    assert names[-2:] in (["key_up", "button_up"], ["button_up", "key_up"])
    assert ("move", (5, 6)) in inj.log


def test_describe_all_types():
    for t, (_, defaults) in actions.ACTION_TYPES.items():
        assert actions.describe({"type": t, **defaults})


def test_config_roundtrip(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.options[0]["name"] = "改名"
    cfg.save()
    cfg2 = Config(tmp_path / "config.json").load()
    assert cfg2.options[0]["name"] == "改名"
    assert len(cfg2.options) == 3 and all(o["id"] for o in cfg2.options)


def test_daemon_handle_with_fake_engine(tmp_path):
    import threading
    from listentoone.daemon import Daemon

    cfg = make_cfg(tmp_path)
    cfg.settings.update(beep=False, notify=False)
    d = Daemon.__new__(Daemon)
    d.cfg, d.dry_run, d.bank = cfg, False, matcher.SampleBank()

    class FakeRec:
        def recognize(self, clip, phrases, live=None):
            assert "打开浏览器" in phrases
            return {"free": "打开流览器", "grammar": "打开浏览器", "grammar_conf": 0.9}

    class FakePTT:
        suppressed = threading.Event()

    ran = []
    d.recognizer, d.ptt, d.injector = FakeRec(), FakePTT(), FakeInjector()
    import listentoone.actions as acts
    orig = acts.open_target
    acts.open_target = lambda t: ran.append(t)
    try:
        d.handle(np.zeros(16000, dtype=np.int16))
    finally:
        acts.open_target = orig
    assert ran == ["https://www.bing.com"]
    assert not FakePTT.suppressed.is_set()


def test_grammar_phrase():
    from listentoone.asr import _clean, grammar_phrase
    assert grammar_phrase("打开 Chrome 浏览器") == "打 开 chrome 浏 览 器"
    assert _clean("打 开 浏览 器 [unk]") == "打开浏览器"


def test_grammar_phrase_vocab():
    from listentoone.asr import grammar_phrase
    vocab = {"打开", "浏览器", "览", "终", "端", "chrome"}
    assert grammar_phrase("打开浏览器", vocab.__contains__) == "打开 浏览器"
    assert grammar_phrase("打开终端", vocab.__contains__) == "打开 终 端"
    assert grammar_phrase("打开 Chrome 和浏览器", vocab.__contains__) == "打开 chrome 浏览器"


def test_parse_device():
    assert audio.parse_device("") is None
    assert audio.parse_device(None) is None
    assert audio.parse_device(3) == 3
    assert audio.parse_device("2: USB Mic") == 2
    assert audio.parse_device("pulse:weather_mic  (Weather Pi microphone)") == "pulse:weather_mic"
    assert audio.parse_device("pulse:") == "pulse:"
    assert audio.parse_device("USB Audio") == "USB Audio"


def _ptt_run(seq, min_hold=0.05):
    import time as _t
    from listentoone.inputsrc import PushToTalk
    events = []
    ptt = PushToTalk(None, "ctrl", min_hold, on_start=lambda: None, on_ready=lambda m: None,
                     on_stop=lambda valid, mode: events.append((valid, mode)), dictation_key="alt")
    for item in seq:
        if isinstance(item, float):
            _t.sleep(item)
        else:
            kind, key = item
            ptt._on_event({"e": kind, "key": key})
    _t.sleep(0.1)
    return events


def test_ptt_modes():
    d, u = "key_down", "key_up"
    assert _ptt_run([(d, "ctrl_l"), 0.1, (u, "ctrl_l")]) == [(True, "command")]
    # Ctrl 后按 Alt / Alt 后按 Ctrl 都进入听写，松开顺序不限
    assert _ptt_run([(d, "ctrl_l"), (d, "alt_l"), 0.1, (u, "alt_l"), (u, "ctrl_l")]) == [(True, "dictation")]
    assert _ptt_run([(d, "alt_r"), (d, "ctrl_r"), 0.1, (u, "ctrl_r"), (u, "alt_r")]) == [(True, "dictation")]
    # Ctrl+Alt+T 这类快捷键作废；Ctrl+C 作废；按太短作废
    assert _ptt_run([(d, "ctrl_l"), (d, "alt_l"), (d, "t"), 0.1, (u, "t"), (u, "ctrl_l")])[0][0] is False
    assert _ptt_run([(d, "ctrl_l"), (d, "c"), 0.1, (u, "ctrl_l")])[0][0] is False
    assert _ptt_run([(d, "ctrl_l"), (u, "ctrl_l")], min_hold=0.3)[0][0] is False
    # Shift+Ctrl 不算
    assert _ptt_run([(d, "shift_l"), (d, "ctrl_l"), 0.1, (u, "ctrl_l")])[0][0] is False


def test_ptt_stale_held_key_is_dropped(caplog):
    import logging
    import time as _t
    from listentoone.inputsrc import PushToTalk
    got = []
    ptt = PushToTalk(None, "ctrl", 0.05, on_start=lambda: None, on_ready=lambda m: got.append(("ready", m)),
                     on_stop=lambda v, m: got.append((v, m)))
    ptt.held["shift_l"] = _t.time() - 60  # key_up for Shift was lost long ago
    with caplog.at_level(logging.INFO, logger="listentoone.inputsrc"):
        ptt._on_event({"e": "key_down", "key": "alt_l"})
        ptt._on_event({"e": "key_down", "key": "ctrl_l"})
        _t.sleep(0.12)
        ptt._on_event({"e": "key_up", "key": "ctrl_l"})
        _t.sleep(0.05)
    assert ("ready", "dictation") in got and (True, "dictation") in got
    assert "卡住" in caplog.text


def test_ptt_logs_why_a_held_press_was_discarded(caplog):
    import logging
    import time as _t
    from listentoone.inputsrc import PushToTalk
    got = []
    ptt = PushToTalk(None, "ctrl", 0.05, on_start=lambda: None, on_ready=lambda m: got.append("ready"),
                     on_stop=lambda v, m: None)
    with caplog.at_level(logging.INFO, logger="listentoone.inputsrc"):
        ptt._on_event({"e": "key_down", "key": "ctrl_l"})
        ptt._on_event({"e": "btn_down", "button": "other_0x110", "dev": "Pad"})
        _t.sleep(0.12)
        ptt._on_event({"e": "key_up", "key": "ctrl_l"})
    assert got == []
    assert "鼠标按钮 other_0x110" in caplog.text and "Pad" in caplog.text


def test_ptt_press_during_suppression_starts_when_it_ends():
    """听写文字还在输入时就按下 Ctrl+Alt：屏蔽一结束就开始听写，不用松开重按。"""
    import time as _t
    from listentoone.inputsrc import PushToTalk
    got = []
    ptt = PushToTalk(None, "ctrl", 0.05, on_start=lambda: got.append("start"),
                     on_ready=lambda m: got.append(("ready", m)), on_stop=lambda v, m: got.append((v, m)))
    ptt.suppressed.set()                      # 正在输入上一段文字
    _t.sleep(0.01)
    ptt._on_event({"e": "key_down", "key": "alt_l"})
    ptt._on_event({"e": "key_down", "key": "ctrl_l"})
    assert got == []                          # 屏蔽期间不响应
    ptt.suppressed.clear()                    # 输入结束
    _t.sleep(0.12)
    ptt._on_event({"e": "key_up", "key": "ctrl_l"})
    _t.sleep(0.05)
    assert got[:2] == ["start", ("ready", "dictation")] and got[-1] == (True, "dictation")


def test_ptt_key_held_before_suppression_does_not_restart():
    """触发这次动作的那一下 Ctrl 如果还没松开，屏蔽结束时不能又开始一次。"""
    import time as _t
    from listentoone.inputsrc import PushToTalk
    got = []
    ptt = PushToTalk(None, "ctrl", 0.05, on_start=lambda: got.append("start"),
                     on_ready=lambda m: None, on_stop=lambda v, m: None)
    ptt.held["ctrl_l"] = _t.time()
    _t.sleep(0.01)
    ptt.suppressed.set()
    ptt.suppressed.clear()
    assert got == []


def test_wtype_reserves_escape_keycode(monkeypatch):
    """wtype 的第一个字符会分到 evdev 键码 1（Esc），Chromium 会吞掉它；命令必须先占掉这个键码。"""
    from listentoone import injector
    calls = []
    monkeypatch.setattr(injector, "session_type", lambda: "wayland")
    monkeypatch.setattr(injector, "_xwayland_window_focused", lambda: False)
    monkeypatch.setattr(injector.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(injector.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    assert injector.BaseInjector()._type_unicode_external("庆余年第二季")
    assert calls == [["wtype", "-p", "F24", "--", "庆余年第二季"]]


def test_wake_padding_for_bluetooth_and_suspended_sinks():
    from listentoone.audio import wake_padding
    assert wake_padding("bluez_output.08_F0_B6_65_88_55.1", "IDLE") >= 0.5
    assert wake_padding("bluez_output.08_F0_B6_65_88_55.1", "SUSPENDED") >= 0.5
    assert wake_padding("bluez_output.08_F0_B6_65_88_55.1", "RUNNING") == 0
    assert wake_padding("alsa_output.hdmi-stereo", "SUSPENDED") == 0.4
    assert wake_padding("alsa_output.hdmi-stereo", "IDLE") == 0


def test_ptt_logs_too_short_and_ignored_presses(caplog):
    """没响的那几次要在日志里看得出原因：按太短，或者正在输入文字时按下又松开。"""
    import logging
    import time as _t
    from listentoone.inputsrc import PushToTalk
    ptt = PushToTalk(None, "ctrl", 0.3, on_start=lambda: None, on_ready=lambda m: None,
                     on_stop=lambda v, m: None, dictation_key="alt")
    with caplog.at_level(logging.INFO, logger="listentoone.inputsrc"):
        ptt._on_event({"e": "key_down", "key": "ctrl_l", "dev": "PadDesk"})
        ptt._on_event({"e": "key_up", "key": "ctrl_l", "dev": "PadDesk"})
        assert "短于" in caplog.text and "PadDesk" in caplog.text
        ptt.suppressed.set()
        ptt._on_event({"e": "key_down", "key": "ctrl_l"})
        _t.sleep(0.02)
        ptt._on_event({"e": "key_up", "key": "ctrl_l"})
        ptt.suppressed.clear()
    assert "按下又松开" in caplog.text


def test_ptt_slow_on_start_does_not_delay_beep_further():
    import time as _t
    from listentoone.inputsrc import PushToTalk
    got = []
    ptt = PushToTalk(None, "ctrl", 0.3, on_start=lambda: _t.sleep(0.2),
                     on_ready=lambda m: got.append(_t.time()), on_stop=lambda v, m: None)
    t0 = _t.time()
    ptt._on_event({"e": "key_down", "key": "ctrl_l"})
    _t.sleep(0.25)
    _t.sleep(0.2)
    assert got and got[0] - t0 < 0.4


def test_recorder_watchdog_reopens_stalled_mic(caplog):
    import logging
    import threading
    import time as _t
    from listentoone.audio import Recorder
    r = Recorder.__new__(Recorder)
    r._closed, r.backend, r.device = False, "pulse", "pulse:weather_mic"
    r.last_data = _t.monotonic() - 10
    calls = []

    def fake_reopen():
        calls.append(1)
        r.last_data = _t.monotonic()
    r._reopen = fake_reopen
    r.STALL = 0.5
    with caplog.at_level(logging.WARNING, logger="listentoone.audio"):
        th = threading.Thread(target=r._watchdog, daemon=True)
        th.start()
        _t.sleep(1.3)
        r._closed = True
    assert calls == [1]
    assert "没有送来数据" in caplog.text


def test_sink_change_is_logged(caplog):
    import logging
    from listentoone import audio
    audio._last_sink = None
    with caplog.at_level(logging.INFO, logger="listentoone.audio"):
        audio._note_sink("alsa_output.usb-speaker", "IDLE", 0.01)
        audio._note_sink("alsa_output.usb-speaker", "IDLE", 0.01)
        audio._note_sink("", "", 0.01)
    assert caplog.text.count("提示音输出设备") == 2
    assert "查不到默认输出" in caplog.text


def test_gamepad_buttons_do_not_cancel_a_press():
    """日志实测：27% 的按住被 Pro Controller 的 R/X/ZR（0x137/0x133/0x139）作废。"""
    import time as _t
    from listentoone.inputsrc import PushToTalk, _is_gamepad_button
    assert _is_gamepad_button(0x137) and _is_gamepad_button(0x133) and _is_gamepad_button(0x139)
    assert not _is_gamepad_button(0x110) and not _is_gamepad_button(0x112)
    got = []
    ptt = PushToTalk(None, "ctrl", 0.05, on_start=lambda: None, on_ready=lambda m: got.append(m),
                     on_stop=lambda v, m: got.append((v, m)))
    ptt._on_event({"e": "key_down", "key": "ctrl_l", "dev": "PadDesk"})
    ptt._on_event({"e": "pad_down", "button": "pad_0x137", "dev": "Pro Controller"})
    ptt._on_event({"e": "key_down", "key": "alt_l", "dev": "PadDesk"})
    _t.sleep(0.12)
    ptt._on_event({"e": "key_up", "key": "ctrl_l"})
    _t.sleep(0.05)
    assert got == ["dictation", (True, "dictation")]


def test_short_ctrl_alt_tap_gives_a_hint():
    import time as _t
    from listentoone.inputsrc import PushToTalk
    hints = []
    ptt = PushToTalk(None, "ctrl", 0.3, on_start=lambda: None, on_ready=lambda m: None,
                     on_stop=lambda v, m: None)
    ptt.on_short = hints.append
    ptt._on_event({"e": "key_down", "key": "ctrl_l"})        # 单独点 Ctrl：不提示
    ptt._on_event({"e": "key_up", "key": "ctrl_l"})
    ptt._on_event({"e": "key_down", "key": "alt_l"})
    ptt._on_event({"e": "key_down", "key": "ctrl_l"})        # 点按 Ctrl+Alt：提示
    ptt._on_event({"e": "key_up", "key": "ctrl_l"})
    _t.sleep(0.05)
    assert hints == ["dictation"]


def _fake_recorder():
    import collections
    import threading
    from listentoone.audio import Recorder
    r = Recorder.__new__(Recorder)
    r._lock = threading.Lock()
    r._recording, r._chunks, r._handoff, r._gen, r._listener = False, [], [], 0, None
    r._pre = collections.deque(maxlen=6)
    r.sr = r.target_sr = 16000
    r.level = 0.0
    return r


def test_recorder_keeps_tail_after_release():
    """松键后还要再收一小段：网络麦克风的最后一个字比按键晚 0.3–0.4 秒才到。"""
    import threading
    import time as _t
    import numpy as np
    r = _fake_recorder()
    r.start()
    r._push(np.full(800, 1, np.int16))
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("clip", r.stop(0.2)))
    th.start()
    _t.sleep(0.05)
    r._push(np.full(800, 2, np.int16))   # 松键之后才到的“最后一个字”
    th.join()
    assert out["clip"].size == 1600 and out["clip"][-1] == 2


def test_recorder_new_press_during_tail_keeps_both_clips():
    import threading
    import time as _t
    import numpy as np
    r = _fake_recorder()
    r.start()
    r._push(np.full(800, 1, np.int16))
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("clip", r.stop(0.5)))
    th.start()
    _t.sleep(0.05)
    r.start()                              # 收尾期间又按下了
    th.join(1)
    assert not th.is_alive() and out["clip"].size == 800
    r._push(np.full(800, 3, np.int16))
    second = r.stop()
    assert second[-1] == 3 and r._recording is False
