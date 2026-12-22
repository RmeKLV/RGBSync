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


class Latching:
    """A monitor that shows new colours only when told to apply them (0xA0).
    OpenRGB's driver for this USB id (0x186E) sends that after the colours."""

    def __init__(self):
        self.staged, self.shown, self.steps = {}, {}, []

    def send(self, dev, payload, n):
        reg, val = payload[4], payload[5]
        if reg == 0xA0:
            self.shown = dict(self.staged)
            self.steps.append(self.colours())
        elif reg < 9:
            self.staged[reg] = val
        return 8

    def colours(self):
        s = [self.shown.get(i, 0) for i in range(9)]
        return [(s[i], s[i + 2], s[i + 1]) for i in (0, 3, 6)]      # stored R, B, G


@pytest.fixture
def panel(mon, monkeypatch):
    p = Latching()
    monkeypatch.setattr(xg248q, "send", p.send)
    return p


def test_a_colour_shows_at_once_not_on_the_next_change(mon, panel):
    for c in ((255, 255, 255), (255, 0, 0), (0, 128, 128), (0, 0, 0)):
        mon.set_colors([c] * 3)
        assert panel.colours() == [c] * 3


def test_blackout_is_applied(mon, panel):
    """Last thing sent before Windows shuts down: nothing follows to apply it."""
    mon.set_colors([(255, 200, 100)] * 3)
    mon.fill(0, 0, 0)
    assert panel.colours() == BLACK


def test_half_written_colours_are_never_shown(mon, panel):
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (90, 90, 90)]
    for c in colours:
        mon.set_colors([c] * 3)
    assert all(s in [BLACK] + [[c] * 3 for c in colours] for s in panel.steps)
