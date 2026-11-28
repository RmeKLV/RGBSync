"""Test methods: cycle the capture methods in one match and measure each.

The engine ticks a TestRun about once a second with the program in front.
While it runs, its `method` overrides every rule. Two rounds of
wgc, dxgi, gdi, off - 5 s settle, 30 s measured each - so a quiet buy phase
and a fight don't decide the result alone, and Off is the no-capture
baseline. Time only counts while the game is in front.

Frames come from a runner (presentmon.PresentMonRun, or a fake in tests):
start(), stop(), drain() -> [(app, frame ms, present mode)], alive.
"""
import json
import math
import os
import time
from collections import Counter

from presentmon import metrics

SCHEDULE = ("wgc", "dxgi", "gdi", "off") * 2
SETTLE = 5.0        # s after each switch whose frames are ignored
MEASURE = 30.0      # s measured per step
NO_FRAMES = 15.0    # s in front with no frames from the game -> give up
GONE = 120.0        # s with the game not in front -> it closed; stop

CAPTURE_METHODS = ("wgc", "dxgi", "gdi")


def should_cancel(pause_reason):
    """A pause for anything but a game or the test's own Off step (lock,
    idle, Stop, sleep, display off, shutdown) ends a running test."""
    return pause_reason not in ("", "game", "test")


class TestRun:
    __test__ = False        # not a pytest test class

    def __init__(self, exe, runner, clock=time.monotonic):
        self.exe = exe.lower()
        self.runner = runner
        self.clock = clock
        self.state = "waiting"      # waiting | running | done | cancelled | failed
        self.message = ""
        self.step = 0
        self.front = False
        self._last = None
        self._pool = {}             # method -> frames of finished steps
        self._step_frames = []
        self._finished = 0
        self._no_frames = 0.0
        self._away = 0.0
        self._seen = Counter()      # apps PresentMon did see, for the no-frames hint
        self._reset_step()
        runner.start()              # now, so PresentMon sees the game start

    def _reset_step(self):
        self.settle_left = SETTLE
        self.measured_left = MEASURE
        self._step_frames = []

    @property
    def method(self):
        """The step's method - only while the game is in front. Away (alt-tab,
        lock screen) the normal rules apply: an Off step must not keep the
        desktop dark, nor hide a lock from the engine's pause checks."""
        if self.state == "running" and self.front:
            return SCHEDULE[self.step]
        return None

    @property
    def active(self):
        return self.state in ("waiting", "running")

    @property
    def status(self):
        if self.state == "waiting":
            return f"Waiting for {self.exe} - start a match"
        if self.state == "running":
            left = math.ceil(max(0.0, self.settle_left) + max(0.0, self.measured_left))
            s = f"test {self.exe}: {self.method} {self.step + 1}/{len(SCHEDULE)}, {left} s left"
            return s + ("" if self.front else " (paused - game not in front)")
        if self.state == "done":
            return f"test {self.exe}: done"
        if self.state == "cancelled":
            return "test cancelled"
        return self.message

    def tick(self, fg_exe):
        now = self.clock()
        dt = 0.0 if self._last is None else max(0.0, now - self._last)
        self._last = now
        if not self.active:
            return
        rows = self.runner.drain()
        self._seen.update(app for app, _, _ in rows if app != self.exe and app != "<unknown>")
        self.front = (fg_exe or "").lower() == self.exe
        if not self.runner.alive:
            # PresentMon records every app and outlives the game: it dying is
            # its own failure (no rights, crash), never "the game closed"
            info = getattr(self.runner, "exit_info", "")
            self._fail("PresentMon stopped" + (f" ({info})" if info else ""))
            return
        if self.state == "waiting":
            if self.front:
                self.state = "running"      # this tick's rows predate the start
            return

        if not self.front:
            self._away += dt
            self.settle_left = SETTLE       # settle again on return
            if self._away >= GONE:
                self._finish()
            return
        self._away = 0.0

        game = [(ms, mode) for app, ms, mode in rows if app == self.exe]
        self._no_frames = 0.0 if game else self._no_frames + dt
        if self._no_frames >= NO_FRAMES:
            top = self._seen.most_common(1)
            if top:
                msg = (f"PresentMon sees no frames from {self.exe} - "
                       f"most frames came from {top[0][0]}")
            else:
                msg = (f"PresentMon sees no frames from {self.exe} at all - check that "
                       f"this account is in Performance Log Users")
            self._fail(msg)
            return

        # rows drained now belong to the interval just ended: its phase decides
        if self.settle_left > 0:
            self.settle_left -= dt
            return
        self._step_frames += game
        self.measured_left -= dt
        if self.measured_left <= 0:
            self._pool.setdefault(self.method, []).extend(self._step_frames)
            self._finished += 1
            self.step += 1
            self._reset_step()
            if self.step >= len(SCHEDULE):
                self._finish()

    def _finish(self):
        self.runner.stop()
        if self._finished:
            self.state = "done"
        else:
            self._fail(f"{self.exe} closed before any step finished")

    def _fail(self, message):
        self.runner.stop()
        self.state, self.message = "failed", message

    def cancel(self):
        if self.active:
            self.runner.stop()
            self.state = "cancelled"

    def results(self):
        """method -> metrics of the finished steps, both rounds pooled.
        (Saving is the engine's call: only a test that reached "done".)"""
        return {m: metrics(f) for m, f in self._pool.items()}


def best_method(results):
    """Among the capture methods with enough data: highest 1% low, then
    fewest stutters. Off is the baseline, never the pick."""
    ok = [(m, r) for m, r in results.items() if m in CAPTURE_METHODS and r.get("enough")]
    if not ok:
        return None
    return max(ok, key=lambda mr: (mr[1]["low1"], -mr[1]["stutters_per_min"]))[0]


def load_results(path):
    """exe -> {"date", "presentmon", "methods"}; {} if missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_result(path, exe, presentmon_version, results, when):
    """Keep the latest test per game; written atomically."""
    data = load_results(path)
    data[exe.lower()] = {"date": when, "presentmon": presentmon_version, "methods": results}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)
