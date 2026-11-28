import subprocess

from listentoone import actions, cec

STATUS_OUT = """Transmit from Playback Device 2 to TV (8 to 0):
GIVE_DEVICE_POWER_STATUS (0x8f)
    Received from TV (0):
    REPORT_POWER_STATUS (0x90):
\tpwr-state: {state} (0x01)
"""


class FakeCec:
    def __init__(self, state="standby"):
        self.state = state
        self.calls = []

    def __call__(self, args, timeout=8.0):
        self.calls.append(args)
        out = ""
        if "--give-device-power-status" in args:
            out = STATUS_OUT.format(state=self.state)
        elif "--image-view-on" in args:
            self.state = "on"
        elif "--standby" in args:
            self.state = "standby"
        return subprocess.CompletedProcess(["cec-ctl", *args], 0, out, "")


def setup(monkeypatch, state):
    f = FakeCec(state)
    monkeypatch.setattr(cec, "_run", f)
    cec.configure(1, 0)
    return f


def test_parse_power_state():
    assert cec.parse_power_state(STATUS_OUT.format(state="on")) == "on"
    assert cec.parse_power_state(STATUS_OUT.format(state="to-standby")) == "to-standby"
    assert cec.parse_power_state("nothing") is None


def test_on_off(monkeypatch):
    f = setup(monkeypatch, "standby")
    cec.run("on")
    assert f.calls[-1] == ["--to", "0", "--image-view-on"]
    cec.run("off")
    assert f.calls[-1] == ["--to", "0", "--standby"]


def test_toggle(monkeypatch):
    f = setup(monkeypatch, "on")
    cec.run("toggle")
    assert f.state == "standby"
    cec.run("toggle")
    assert f.state == "on"


def test_status_notifies(monkeypatch):
    setup(monkeypatch, "standby")
    got = []
    msg = cec.run("status", notify=lambda t, b: got.append(b))
    assert "待机" in msg and got == [msg]


def test_retry_after_reinit(monkeypatch):
    f = setup(monkeypatch, "standby")
    calls = {"n": 0}

    def flaky(args, timeout=8.0):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(args, 1, "", "error")
        return f(args)
    monkeypatch.setattr(cec, "_run", flaky)
    cec.run("on")
    assert f.calls == [["--playback"], ["--to", "0", "--image-view-on"]]


def test_projector_action(monkeypatch):
    f = setup(monkeypatch, "standby")
    a = {"type": "projector", "power": "off"}
    assert "投影仪" in actions.describe(a)
    assert actions.run_actions([a], injector=None) == []
    assert f.calls[-1][-1] == "--standby"
    assert all(p["actions"][0]["type"] in actions.ACTION_TYPES for p in actions.PRESETS)
