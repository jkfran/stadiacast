"""OJD's wire contract and real pipe/process lifecycle, without macOS or a HID driver."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from stadiacast.cli import parse_args
from stadiacast.config import Config
from stadiacast.errors import SetupError
from stadiacast.gamepad import Button, GamepadState
from stadiacast.ojd_gamepad import (
    MAX_PENDING,
    OLDEST,
    PROFILES,
    RELEASES_URL,
    TRIGGER_EDGES_QUEUED,
    OJDPad,
    check_version,
    find_ojd,
    to_ojd_frame,
)
from stadiacast.virtual_gamepad import VirtualGamepads
from tests.helpers import no_log


def eventually(check, timeout=3):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail("condition did not become true")
        time.sleep(0.005)


@pytest.fixture
def feed(tmp_path, monkeypatch):
    """A CLI peer that records frames, emits feedback, and can fail while idle."""
    script = tmp_path / "feed.py"
    script.write_text(
        """import json, os, sys, threading, time
from pathlib import Path
frames = Path(sys.argv[1])
exit_file = frames.with_suffix('.exit')
feedback_file = frames.with_suffix('.feedback')
def control():
    last = ''
    while True:
        if exit_file.exists():
            print('Input Monitoring denied for the virtual HID device', file=sys.stderr, flush=True)
            os._exit(77)
        try:
            value = feedback_file.read_text()
        except OSError:  # not there yet, or on Windows being replaced right now
            value = ''
        if value and value != last:
            print(value, flush=True)
            last = value
        time.sleep(0.005)
threading.Thread(target=control, daemon=True).start()
for line in sys.stdin:
    json.loads(line)
    with frames.open('a') as f:
        f.write(line)
"""
    )
    import stadiacast.ojd_gamepad as module

    real_popen = module.subprocess.Popen
    processes = []
    commands = []

    def popen(command, *, executable, **kwargs):
        commands.append((command, executable))
        path = tmp_path / f"frames-{len(processes)}.jsonl"
        process = real_popen([sys.executable, str(script), str(path)], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    pads = []

    def create(label="c0"):
        pad = OJDPad(label, "/signed/app", "sdl-compatible")
        pads.append(pad)
        path = tmp_path / f"frames-{len(processes) - 1}.jsonl"
        eventually(path.exists)
        return pad, path

    create.commands = commands
    yield create
    for pad in pads:
        pad.close()
    assert all(p.poll() is not None for p in processes)
    assert all(not thread.is_alive() for pad in pads for thread in pad._threads)


def reports(path):
    states = []
    for line in path.read_text().splitlines():
        state = json.loads(line)
        if not states or states[-1] != state:
            states.append(state)
    return states


def publish_feedback(path, message):
    temporary = path.with_suffix(".next")
    temporary.write_text(json.dumps(message))
    for attempt in range(50):
        try:
            temporary.replace(path.with_suffix(".feedback"))
            return
        except PermissionError:  # Windows, while the peer has the file open to read it
            if attempt == 49:
                raise
            time.sleep(0.002)


@pytest.mark.parametrize(
    ("button", "field", "name"),
    [
        (Button.A, "buttons", "South"),
        (Button.B, "buttons", "East"),
        (Button.X, "buttons", "West"),
        (Button.Y, "buttons", "North"),
        (Button.MENU, "buttons", "Start"),
        (Button.OPTIONS, "buttons", "Back"),
        (Button.L1, "buttons", "LeftShoulder"),
        (Button.R1, "buttons", "RightShoulder"),
        (Button.L3, "buttons", "LeftStickClick"),
        (Button.R3, "buttons", "RightStickClick"),
        (Button.STADIA, "buttons", "Guide"),
        (Button.DPAD_UP, "dpad", "DpadUp"),
        (Button.DPAD_DOWN, "dpad", "DpadDown"),
        (Button.DPAD_LEFT, "dpad", "DpadLeft"),
        (Button.DPAD_RIGHT, "dpad", "DpadRight"),
    ],
)
def test_positional_button_mapping(button, field, name):
    frame = to_ojd_frame(GamepadState(buttons=int(button)).to_xinput())
    assert frame[field] == [name]
    assert frame["dpad" if field == "buttons" else "buttons"] == []


def test_axis_endpoints_y_direction_and_independent_triggers():
    frame = to_ojd_frame(GamepadState(lx=-32768, ly=32767, rx=32767, ry=-32768, l2=255, r2=64).to_xinput())
    assert frame["axes"] == {
        "LeftStickX": -1,
        "LeftStickY": -1,
        "RightStickX": 1,
        "RightStickY": 1,
        "LeftTrigger": 1,
        "RightTrigger": 64 / 255,
    }
    neutral = to_ojd_frame(GamepadState().to_xinput())
    assert all(value == 0 for value in neutral["axes"].values())
    assert neutral["buttons"] == neutral["dpad"] == []
    assert to_ojd_frame(GamepadState(lx=100, ly=-100).to_xinput(7849, 8689)) == neutral


def test_brief_button_and_trigger_taps_reach_pipe_in_order(feed):
    pad, path = feed()
    pad.apply(GamepadState(buttons=int(Button.A)).to_xinput())
    pad.apply(GamepadState(l2=255).to_xinput())
    pad.apply(GamepadState().to_xinput())
    eventually(lambda: len(reports(path)) >= 4)
    states = reports(path)
    assert states[1]["buttons"] == ["South"]
    assert states[2]["buttons"] == [] and states[2]["axes"]["LeftTrigger"] == 1
    assert states[3]["axes"]["LeftTrigger"] == 0
    command, executable = feed.commands[0]
    assert command[0] == "ojd" and executable == "/signed/app"
    assert command[-2:] == ["--as", "sdl-compatible"] and "--json" in command


def test_reports_are_written_as_they_come(feed):
    """Nothing is held back for the feed's sake: 30 button changes are out in well under the
    300 ms that a pause of 10 ms after each would take. The best of three, for a busy machine."""
    pad, path = feed()

    def burst():
        written = len(path.read_text().splitlines())
        started = time.monotonic()
        for n in range(30):
            pad.apply(GamepadState(buttons=int(Button.B if n % 2 else Button.A)).to_xinput())
        eventually(lambda: len(path.read_text().splitlines()) == written + 30)
        return time.monotonic() - started

    assert min(burst() for _ in range(3)) < 0.15


def test_a_report_is_written_once_and_holds_until_the_next(feed):
    """The driver keeps the last frame and hands rumble over by itself, so a controller at rest,
    or with a button held, gives it nothing to read."""
    pad, path = feed()
    pad.apply(GamepadState(buttons=int(Button.A), lx=20000).to_xinput())
    eventually(lambda: len(path.read_text().splitlines()) == 2)
    time.sleep(0.15)
    assert [json.loads(line)["buttons"] for line in path.read_text().splitlines()] == [[], ["South"]]


def test_stick_flood_coalesces_and_button_overflow_fails_explicitly(feed):
    pad, _ = feed()
    with pad._condition:  # prevent the consumer from draining while we simulate a burst
        pad._pending.clear()
        for value in range(1000):
            pad.apply(GamepadState(lx=value).to_xinput())
        assert len(pad._pending) == 1 and pad._pending[-1]["sThumbLX"] == 999
        for value in range(MAX_PENDING - 1):
            pad.apply(GamepadState(buttons=int(Button.A) if value % 2 == 0 else 0).to_xinput())
        with pytest.raises(SetupError, match="queue is full"):
            pad.apply(GamepadState(buttons=int(Button.B)).to_xinput())


def test_a_trigger_that_moves_faster_than_the_feed_plays_is_one_report_to_play(feed):
    """Reports can come faster than the feed plays them. A trigger on its way coalesces like a
    stick, and its press and its release are kept in order, so that a tap is played."""
    pad, _ = feed()
    with pad._condition:  # prevent the consumer from draining while we simulate a burst
        pad._pending.clear()
        for value in range(1, 256):
            pad.apply(GamepadState(l2=value, rx=value).to_xinput())
        assert len(pad._pending) == 1 and pad._pending[-1]["bLeftTrigger"] == 255
        pad.apply(GamepadState(l2=0).to_xinput())  # let go: a tap is its press and its release
        pad.apply(GamepadState(r2=9).to_xinput())
        assert [(s["bLeftTrigger"], s["bRightTrigger"]) for s in pad._pending] == [(255, 0), (0, 0), (0, 9)]


def test_a_trigger_that_flutters_cannot_make_the_pad_fall_behind(feed):
    """A trigger that goes on changing between held and let go, faster than the feed plays, would
    add a report to the queue each time. Past a few waiting its newest report replaces the last:
    the queue stays short, and a button still goes behind it and is not lost."""
    pad, _ = feed()
    with pad._condition:
        pad._pending.clear()
        for n in range(10 * MAX_PENDING):
            pad.apply(GamepadState(r2=n % 2, lx=n).to_xinput())
        assert len(pad._pending) == TRIGGER_EDGES_QUEUED
        assert (pad._pending[-1]["bRightTrigger"], pad._pending[-1]["sThumbLX"]) == (1, 10 * MAX_PENDING - 1)
        pad.apply(GamepadState(buttons=int(Button.B), r2=1).to_xinput())
        pad.apply(GamepadState(r2=1).to_xinput())  # a press and its release go behind, each on its own
        assert [s["wButtons"] for s in pad._pending][-3:] == [0, int(Button.B), 0]
        assert len(pad._pending) == TRIGGER_EDGES_QUEUED + 2


def test_rumble_levels_duration_cancellation_and_stop(feed):
    pad, path = feed()
    rumbles = []
    pad.on_rumble(lambda left, right: rumbles.append((left, right)))
    feedback = path.with_suffix(".feedback")
    feedback.write_text(
        json.dumps(
            {
                "kind": "RumbleCommand",
                "type": "SetRumble",
                "intensities": {"lowFrequency": 65535, "highFrequency": 32896},
                "durationMilliseconds": 40,
            }
        )
    )
    eventually(lambda: len(rumbles) >= 2)
    assert rumbles == [(255, 128), (0, 0)]
    pad._feedback({"type": "SetRumble", "intensities": {"lowFrequency": 65535}, "durationMilliseconds": 100})
    old_generation = pad._rumble_generation
    pad._feedback({"type": "SetRumble", "intensities": {"highFrequency": 65535}})
    pad._stop_rumble(old_generation)
    assert rumbles[-1] == (0, 255)  # an old expiry cannot stop a newer held effect
    pad._feedback({"type": "StopRumble"})
    assert rumbles[-1] == (0, 0)


def test_exit_between_reports_reports_permission_error_and_reaps_process(feed):
    pad, path = feed()
    errors = []
    failed = threading.Event()

    def failure(error):
        errors.append(error)
        failed.set()

    pad.on_error(failure)
    path.with_suffix(".exit").touch()
    assert failed.wait(3)
    assert "Input Monitoring denied" in errors[0]
    with pytest.raises(SetupError, match="Input Monitoring denied"):
        pad.apply(GamepadState().to_xinput())
    pad.close()
    pad.close()  # idempotent even after the child died


def test_a_rumble_renewed_as_it_ends_does_not_pulse(feed):
    """A game may renew a bounded effect only as the last one ends (Chrome renews its 100 ms ones
    every 100 ms), and the renewal takes a moment to arrive. These last longer, so that a slow
    machine running the test does not let one lapse."""
    pad, path = feed()
    rumbles = []
    pad.on_rumble(lambda left, right: rumbles.append((left, right)))
    for sequence in range(5):
        publish_feedback(
            path,
            {
                "type": "SetRumble",
                "intensities": {"lowFrequency": 65535},
                "durationMilliseconds": 400,
                "sequence": sequence,
            },
        )
        eventually(lambda sequence=sequence: len(rumbles) > sequence)
        time.sleep(0.1)
    assert rumbles == [(255, 0)] * 5
    assert pad._rumble_timer.interval == pytest.approx(0.4 + 0.04)  # what a renewal has to arrive in
    publish_feedback(path, {"type": "StopRumble"})
    eventually(lambda: rumbles[-1] == (0, 0))


def test_a_lost_bounded_rumble_renewal_still_expires(feed):
    pad, path = feed()
    rumbles = []
    pad.on_rumble(lambda left, right: rumbles.append((left, right)))
    publish_feedback(
        path,
        {"type": "SetRumble", "intensities": {"lowFrequency": 65535}, "durationMilliseconds": 100},
    )
    eventually(lambda: rumbles == [(255, 0), (0, 0)])


def test_close_neutralizes_held_input_and_two_pads_are_isolated(feed):
    first, first_path = feed("c0")
    second, second_path = feed("c1")
    first.apply(GamepadState(buttons=int(Button.A)).to_xinput())
    second.apply(GamepadState(buttons=int(Button.B)).to_xinput())
    eventually(lambda: len(reports(first_path)) >= 2 and len(reports(second_path)) >= 2)
    assert reports(first_path)[-1]["buttons"] == ["South"]
    assert reports(second_path)[-1]["buttons"] == ["East"]
    first.close()
    assert reports(first_path)[-1] == to_ojd_frame(GamepadState().to_xinput())
    assert second._process.poll() is None


def test_flags_discovery_and_platform_error(tmp_path, monkeypatch):
    cfg = parse_args(["--gamepad", "ojd", "--gamepad-profile", "generic", "--ojd-path", "/some/ojd"])
    assert (cfg.gamepad, cfg.gamepad_profile, cfg.ojd_path) == ("ojd", "generic", "/some/ojd")
    assert parse_args([]).gamepad == "off"
    assert parse_args([]).gamepad_profile == Config(cert="x", key="y").gamepad_profile == PROFILES[0]
    with pytest.raises(SetupError, match="not found"):
        find_ojd(str(tmp_path / "missing"))
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SetupError, match="macOS only"):
        VirtualGamepads.create(Config(cert="x", key="y", gamepad="ojd"), no_log, None)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("stadiacast.ojd_gamepad.shutil.which", lambda _: None)
    monkeypatch.setattr(Path, "is_file", lambda _: False)
    with pytest.raises(SetupError, match="signed app") as missing:
        find_ojd()
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert str(missing.value).endswith(RELEASES_URL) and f"]({RELEASES_URL})" in readme
    assert f"OpenJoystickDriver {'.'.join(map(str, OLDEST))} or later" in readme
    first_cells = [line.split("|")[1].strip() for line in readme.splitlines() if line.startswith("| `")]
    assert [cell for cell in first_cells if cell.split("`")[1] in PROFILES] == [
        f"`{PROFILES[0]}`, the default",
        *(f"`{profile}`" for profile in PROFILES[1:]),
    ]


@pytest.mark.parametrize(
    ("said", "refused"),
    [
        ("0.8.0+build.1.45.3.sha.1379031b4a75 (1.45.3)\n", None),
        ("0.10.0\n", None),
        ("1.0.0-beta.2\n", None),
        ("a later release may say it in another way\n", None),
        ("0.7.1+build.1.41.29\n", "0.7.1"),
        ("0.6.0-alpha.1\n", "0.6.0-alpha.1"),
    ],
)
def test_a_driver_that_is_too_old_is_named_at_the_start(monkeypatch, said, refused):
    asked = []

    def run(command, *, executable, **_):
        asked.append((command, executable))
        return subprocess.CompletedProcess(command, 0, stdout=said, stderr="")

    monkeypatch.setattr("stadiacast.ojd_gamepad.subprocess.run", run)
    monkeypatch.setattr("stadiacast.virtual_gamepad.find_ojd", lambda _: "/signed/app")
    monkeypatch.setattr(sys, "platform", "darwin")
    cfg = Config(cert="x", key="y", gamepad="ojd")
    if refused is None:
        assert VirtualGamepads.create(cfg, no_log, None).kind == "ojd"
    else:
        with pytest.raises(SetupError) as error:
            VirtualGamepads.create(cfg, no_log, None)
        assert f"needs OpenJoystickDriver 0.8.0 or later, and /signed/app is {refused};" in str(error.value)
        assert str(error.value).endswith(RELEASES_URL)
    assert asked == [(["ojd", "--version"], "/signed/app")]


def test_a_driver_that_does_not_run_or_answer_is_a_setup_error(tmp_path, monkeypatch):
    with pytest.raises(SetupError, match="cannot start OpenJoystickDriver"):
        check_version(str(tmp_path / "missing"))

    def hangs(command, *, timeout, **_):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr("stadiacast.ojd_gamepad.subprocess.run", hangs)
    with pytest.raises(SetupError, match="cannot start OpenJoystickDriver"):
        check_version("/signed/app")


def test_feedback_that_cannot_be_read_costs_a_rumble_and_not_the_pad(feed):
    pad, path = feed()
    errors = []
    pad.on_error(errors.append)
    rumbles = []
    pad.on_rumble(lambda left, right: rumbles.append((left, right)))
    for line in ("not json", "[1, 2]", json.dumps({"type": "SetRumble", "intensities": {"lowFrequency": 70000}})):
        path.with_suffix(".feedback").write_text(line)
        time.sleep(0.05)
    publish_feedback(path, {"type": "SetRumble", "intensities": {"lowFrequency": 65535}})
    eventually(lambda: rumbles == [(255, 0)])
    pad.apply(GamepadState(buttons=int(Button.A)).to_xinput())  # the pad still takes input
    eventually(lambda: reports(path)[-1]["buttons"] == ["South"])
    assert errors == []


@pytest.mark.skipif(sys.platform == "win32", reason="a child that inherits the feed's pipes, the POSIX way")
def test_close_does_not_wait_for_whatever_else_holds_the_feeds_pipes(tmp_path, monkeypatch):
    """Something the driver's command started may keep its output pipes open after it has gone.
    Closing the pad then leaves the two readers to end with it, and returns."""
    script = tmp_path / "feed.py"
    script.write_text(
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'])  # inherits stdout and stderr\n"
        "for line in sys.stdin:\n"
        "    pass\n"
    )
    import stadiacast.ojd_gamepad as module

    real_popen = module.subprocess.Popen

    def popen(_command, **kw):
        kw.pop("executable")
        return real_popen([sys.executable, str(script)], **kw)

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    pad = OJDPad("c0", "/signed/app", "generic")
    time.sleep(0.3)
    started = time.monotonic()
    pad.close()
    assert time.monotonic() - started < 2.5
    assert pad._process.poll() == 0
