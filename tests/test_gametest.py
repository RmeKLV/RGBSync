import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
import gametest  # noqa: E402
from gametest import (TestRun as Run, SCHEDULE, SETTLE, MEASURE, save_result,  # noqa: E402
                      load_results, best_method, should_cancel)

HW = "Hardware: Independent Flip"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeRunner:
    def __init__(self):
        self.started = self.stopped = False
        self.alive = True
        self.queue = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.alive = False

    def drain(self):
        rows, self.queue = self.queue, []
        return rows


def make(exe="cs2.exe"):
    clock, runner = Clock(), FakeRunner()
    return Run(exe, runner, clock=clock), clock, runner


def drive(run, clock, runner, seconds, fg="cs2.exe", fps=144, app="cs2.exe", log=None):
    for _ in range(int(seconds)):
        clock.t += 1.0
        if fps:
            runner.queue += [(app, 1000.0 / fps, HW)] * fps
        run.tick(fg)
        if log is not None:
            log.append(run.method)


def test_starts_runner_and_waits():
    run, clock, runner = make()
    assert runner.started
    drive(run, clock, runner, 30, fg="explorer.exe")
    assert run.state == "waiting" and run.method is None
    assert run.status == "Waiting for cs2.exe - start a match"


def test_waiting_then_cancel_saves_nothing():
    run, clock, runner = make()
    drive(run, clock, runner, 5, fg="explorer.exe")
    run.cancel()
    assert run.state == "cancelled" and runner.stopped
    assert run.results() == {}


def test_full_schedule():
    run, clock, runner = make()
    seen = []
    drive(run, clock, runner, 8 * (SETTLE + MEASURE) + 3, log=seen)
    order = [m for i, m in enumerate(seen) if m and (i == 0 or seen[i - 1] != m)]
    assert order == list(SCHEDULE)
    assert run.state == "done" and runner.stopped
    res = run.results()
    assert set(res) == {"wgc", "dxgi", "gdi", "off"}
    assert res["wgc"]["frames"] == pytest.approx(2 * MEASURE * 144, rel=0.05)


def test_settle_frames_ignored():
    run, clock, runner = make()
    drive(run, clock, runner, 1)                 # enters running
    drive(run, clock, runner, SETTLE, fps=10)    # settle: slow frames, ignored
    drive(run, clock, runner, MEASURE, fps=100)  # measured
    drive(run, clock, runner, 1)
    m = run.results()["wgc"]
    assert m["avg"] == pytest.approx(100, rel=0.02)


def test_status_while_running():
    run, clock, runner = make()
    drive(run, clock, runner, 3)
    assert run.status.startswith("test cs2.exe: wgc 1/8, ")
    assert run.status.endswith(" s left")


def test_alt_tab_pauses_and_resettles():
    run, clock, runner = make()
    drive(run, clock, runner, 1 + SETTLE + 10)               # 10 s measured
    before = run.measured_left
    drive(run, clock, runner, 20, fg="explorer.exe", fps=5)  # away
    assert run.measured_left == before
    assert run.method is None          # desktop/lock screen not forced to the test method
    assert "paused" in run.status
    drive(run, clock, runner, SETTLE, fps=5)                 # re-settle, ignored
    assert run.measured_left == before
    drive(run, clock, runner, MEASURE - 10 + 1)
    assert run.results()["wgc"]["avg"] == pytest.approx(144, rel=0.02)


def test_no_frames_fails_naming_other_app():
    run, clock, runner = make()
    drive(run, clock, runner, 20, app="cs2_launcher.exe")
    assert run.state == "failed" and runner.stopped
    assert "cs2_launcher.exe" in run.message and "cs2.exe" in run.message


def test_no_frames_at_all():
    run, clock, runner = make()
    drive(run, clock, runner, 20, fps=0)
    assert run.state == "failed" and "Performance Log Users" in run.message


def test_runner_dies_midrun_is_presentmon_failure():
    run, clock, runner = make()
    drive(run, clock, runner, 1 + 3 * (SETTLE + MEASURE) + 2)
    runner.alive = False
    runner.exit_info = "exit code 1: access denied"
    drive(run, clock, runner, 1)
    assert run.state == "failed"
    assert "PresentMon stopped" in run.message and "access denied" in run.message


def test_runner_dies_while_waiting_is_presentmon_failure():
    run, clock, runner = make()
    runner.alive = False
    drive(run, clock, runner, 1, fg="explorer.exe")
    assert run.state == "failed" and "PresentMon stopped" in run.message


def test_game_gone_after_steps_keeps_them():
    run, clock, runner = make()
    drive(run, clock, runner, 1 + 3 * (SETTLE + MEASURE) + 2)
    drive(run, clock, runner, gametest.GONE + 1, fg="explorer.exe", fps=0)
    assert run.state == "done"
    assert set(run.results()) == {"wgc", "dxgi", "gdi"}


def test_game_gone_before_any_step_fails():
    run, clock, runner = make()
    drive(run, clock, runner, 10)
    drive(run, clock, runner, gametest.GONE + 1, fg="explorer.exe", fps=0)
    assert run.state == "failed" and "closed before any step finished" in run.message


def _m(low1, stut, enough=True):
    return {"low1": low1, "stutters_per_min": stut, "enough": enough}


def test_best_method():
    assert best_method({"wgc": _m(140, 1), "dxgi": _m(150, 3), "gdi": _m(90, 0),
                        "off": _m(200, 0)}) == "dxgi"
    assert best_method({"wgc": _m(150, 1), "dxgi": _m(150, 3)}) == "wgc"
    assert best_method({"wgc": _m(150, 1, False), "off": _m(200, 0)}) is None


def test_results_file_roundtrip(tmp_path):
    p = str(tmp_path / "game_tests.json")
    save_result(p, "cs2.exe", "2.3.1", {"wgc": _m(1, 1)}, "2026-11-28 21:40")
    save_result(p, "cs2.exe", "2.3.1", {"dxgi": _m(2, 2)}, "2026-11-28 22:00")
    save_result(p, "iw3mp.exe", "2.3.1", {"wgc": _m(3, 3)}, "2026-11-28 22:10")
    r = load_results(p)
    assert set(r) == {"cs2.exe", "iw3mp.exe"}
    assert r["cs2.exe"]["date"] == "2026-11-28 22:00" and "dxgi" in r["cs2.exe"]["methods"]
    with open(p, "w") as f:
        f.write("{broken")
    assert load_results(p) == {}


def test_should_cancel():
    for reason in ("locked", "idle", "stopped", "shutdown", "display off", "sleep"):
        assert should_cancel(reason)
    for reason in ("", "game", "test"):
        assert not should_cancel(reason)
