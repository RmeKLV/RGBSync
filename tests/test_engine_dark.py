"""Engine shutdown/resume handling, without opening any device."""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ambient  # noqa: E402


class FakeCap:
    def pause(self, on):
        pass


@pytest.fixture
def eng():
    e = ambient.Engine.__new__(ambient.Engine)
    e._last_session_check = time.time() + 99    # keep the reason set below
    e._session_reason, e.test = "", None
    e._ext, e._ext_lock = set(), threading.Lock()
    e._dark_ack, e._need_dark = threading.Event(), False
    e.paused, e.pause_reason = False, ""
    e.cap, e.light = FakeCap(), []
    e.blackout = lambda: None
    e.keep_dark = lambda: None
    e.log = lambda msg: None
    e._refresh_modes = lambda: None
    e.missing = lambda: []
    e._last_rescan = 0.0
    e._am8_light = e.light.append
    return e


def test_shutdown_arriving_while_the_lock_pause_starts_is_not_lost(eng):
    eng._session_reason = "locked"

    def log(msg):                       # lands mid-way through the lock pause
        if "locked" in msg:
            eng._request_dark("shutdown", wait=False)
    eng.log = log

    eng._check_session()
    eng._ack_dark()
    assert not eng._dark_ack.is_set()   # Windows must keep waiting for us
    eng._check_session()
    eng._ack_dark()
    assert eng.light == [False]
    assert eng._dark_ack.is_set()


def test_resume_gives_a_missing_device_a_moment_to_come_back(eng):
    """Right after the display wakes the monitor is not on USB yet; a rescan at
    once would miss it and the next is a whole interval away."""
    eng.paused, eng.pause_reason = True, "display off"
    eng.missing = lambda: ["monitor"]
    eng._check_session()
    due_in = eng._last_rescan + ambient.CFG.get("rescan_sec", 20) - time.time()
    assert 1.0 < due_in <= 2.0
