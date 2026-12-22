import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import xg248q  # noqa: E402

BLACK = [(0, 0, 0)] * 3


class FakeHid:
    @staticmethod
    def hid_error(dev):
        return "not connected"


@pytest.fixture
def mon(monkeypatch):
    m = xg248q.XG248Q.__new__(xg248q.XG248Q)
    m.dev, m._held, m._last_full, m.writes = 1, {}, 0.0, 0
    m.result = 8
    monkeypatch.setattr(xg248q, "hid", FakeHid)
    monkeypatch.setattr(xg248q, "send", lambda dev, payload, n: m.result)
    return m


def test_every_try_fails_while_the_monitor_is_gone(mon):
    """The engine lets go after 5 failures in a row, so a failed write must not
    make the next identical frame look already sent."""
    mon.set_colors(BLACK)
    mon._last_full = 0.0            # periodic full re-send is due
    mon.result = -1
    for _ in range(5):
        with pytest.raises(IOError):
            mon.set_colors(BLACK)


def test_unchanged_frame_is_still_skipped(mon):
    assert mon.set_colors(BLACK) == 9
    assert mon.set_colors(BLACK) == 0
