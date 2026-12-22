import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from streamproc import ProcStreamer  # noqa: E402


class FakeDev:
    """Stands in for a Fifine device inside the child process."""
    LEDS = 3
    MAX_FPS = 50

    def __init__(self):
        self.dev = True

    def set_colors(self, colors, force=False):
        if colors[0] == (9, 9, 9):
            raise IOError("unplugged")
        return 1

    def set_light(self, on):
        return "light-on" if on else "light-off"

    def close(self):
        self.dev = None


class DiesLater(FakeDev):
    """Works for half a second, then every write fails."""
    def set_colors(self, colors, force=False):
        self.t0 = getattr(self, "t0", None) or time.time()
        if time.time() - self.t0 > 0.5:
            raise IOError("unplugged")
        return 1


class LevelDev(FakeDev):
    """Reports its own process's Windows shutdown level."""
    def set_light(self, on):
        import ctypes
        level, flags = ctypes.c_uint(), ctypes.c_uint()
        ctypes.windll.kernel32.GetProcessShutdownParameters(
            ctypes.byref(level), ctypes.byref(flags))
        return level.value


class MissingDev:
    def __init__(self):
        raise RuntimeError("BM38 not found")


def test_streams_and_answers():
    s = ProcStreamer(FakeDev, "fake")
    try:
        s.set_colors([(1, 2, 3)] * 3)
        assert s.fill(0, 0, 0) == 1
        assert s.set_light(True) == "light-on"
        time.sleep(0.3)
        gap, slow = s.take_stall()
        assert 0.0 < gap < 0.25 and slow < 0.25
    finally:
        s.close()
    assert not s._proc.is_alive()


def test_write_error_reaches_engine():
    s = ProcStreamer(FakeDev, "fake")
    try:
        s.set_colors([(9, 9, 9)] * 3)
        deadline = time.time() + 3
        with pytest.raises(IOError, match="unplugged"):
            while time.time() < deadline:
                s.set_colors([(9, 9, 9)] * 3)
                time.sleep(0.05)
    finally:
        s.close()


def test_missing_device_raises():
    with pytest.raises(RuntimeError, match="BM38 not found"):
        ProcStreamer(MissingDev, "missing")


def test_child_outlives_the_app_at_shutdown():
    """Windows closes high levels first and the app has the default 0x280."""
    s = ProcStreamer(LevelDev, "fake")
    try:
        assert s.set_light(True) < 0x280
    finally:
        s.close()


def test_unchanged_colours_are_not_sent_again():
    """The child keeps streaming what it has; re-sending it is pure overhead."""
    s = ProcStreamer(FakeDev, "fake")
    sent = []
    real = s._conn.send
    try:
        s._conn = type("C", (), {"send": lambda _s, m: (sent.append(m[0]), real(m))[1],
                                 "poll": s._conn.poll, "recv": s._conn.recv,
                                 "close": s._conn.close})()
        for _ in range(3):
            s.set_colors([(1, 2, 3)] * 3)
        assert sent.count("colors") == 1
        s.fill(0, 0, 0)                     # the child now holds black...
        s.set_colors([(1, 2, 3)] * 3)       # ...so the same colours are news
        assert sent.count("colors") == 2
    finally:
        s.close()


def test_unplugged_device_keeps_failing_until_the_engine_drops_it():
    """The engine reopens a device after MAX_FAULTS failures in a row, so an
    unplugged one must not look fine on every other frame."""
    from ambient import Engine
    s = ProcStreamer(FakeDev, "fake")
    row = best = 0
    try:
        for _ in range(60):
            try:
                s.set_colors([(9, 9, 9)] * 3)
                row = 0
            except IOError:
                row += 1
            best = max(best, row)
            time.sleep(1 / 30)
    finally:
        s.close()
    assert best >= Engine.MAX_FAULTS


def test_unplugging_is_noticed_on_a_still_screen():
    s = ProcStreamer(DiesLater, "fake")
    try:
        deadline = time.time() + 3
        with pytest.raises(IOError, match="unplugged"):
            while time.time() < deadline:
                s.set_colors([(1, 2, 3)] * 3)
                time.sleep(1 / 30)
    finally:
        s.close()


def test_recovers_once_writes_work_again():
    s = ProcStreamer(FakeDev, "fake")
    try:
        with pytest.raises(IOError):
            for _ in range(60):
                s.set_colors([(9, 9, 9)] * 3)
                time.sleep(1 / 30)
        ok = 0
        for _ in range(60):
            try:
                s.set_colors([(1, 2, 3)] * 3)
                ok += 1
            except IOError:
                ok = 0
            time.sleep(1 / 60)
        assert ok >= 30
    finally:
        s.close()
