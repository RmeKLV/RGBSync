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
