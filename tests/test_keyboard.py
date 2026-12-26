"""Which path drives the keyboard, and noticing when it is unplugged."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ambient  # noqa: E402
import apex3tkl  # noqa: E402

BLACK = [(0, 0, 0)] * 8


class OrgbDevice:
    led_count = 8

    def __init__(self, name):
        self.name = name


class FakeOrgb:
    """OpenRGB as a service: lists what it saw at boot, plugged in or not."""

    def __init__(self, *names):
        self.devices = [OrgbDevice(n) for n in names]

    def find(self, *words):
        for d in self.devices:
            if all(w.lower() in d.name.lower() for w in words):
                return d
        return None

    def set_direct(self, d):
        return "Direct"


class FakeApex:
    LEDS = 8
    plugged_in = True

    def __init__(self, brightness=16):
        if not self.plugged_in:
            raise RuntimeError("not found")


@pytest.fixture
def eng(monkeypatch):
    class Apex(FakeApex):
        pass
    monkeypatch.setattr(ambient, "Apex3TKL", Apex)
    e = ambient.Engine.__new__(ambient.Engine)
    e.Apex = Apex
    e.log = lambda msg: None
    e.found, e.faults, e.dead = {}, {}, set()
    e.orgb = FakeOrgb("SteelSeries Apex 3 TKL")
    e.mobo = e.kbd = e.mouse = e.kbd_hid = None
    e.monitor = e.bm38 = e.am8 = object()       # present: rescan leaves them alone
    e.counts = {k: 8 for k in ambient.DEVICE_KEYS}
    e.sm = {}
    return e


def test_direct_hid_wins_over_openrgb(eng):
    """OpenRGB keeps accepting colours for a keyboard that has reconnected since
    it started, and none of them arrive."""
    eng.rescan()
    assert eng.kbd_hid is not None and eng.kbd is None
    assert "direct HID" in eng.found["kbd"]


def test_unplugged_keyboard_is_not_handed_to_openrgbs_stale_entry(eng):
    eng.Apex.plugged_in = False
    eng.rescan()
    assert eng.kbd is None and not eng.found["kbd"]     # still missing: keep retrying
    eng.Apex.plugged_in = True
    assert "kbd" in eng.rescan()
    assert eng.kbd_hid is not None


def test_other_apex_keyboards_still_go_through_openrgb(eng):
    eng.Apex.plugged_in = False
    eng.orgb = FakeOrgb("SteelSeries Apex Pro")
    eng.rescan()
    assert eng.kbd is not None and eng.found["kbd"]


def test_every_try_fails_while_the_keyboard_is_gone(monkeypatch):
    """The engine lets go after 5 failures in a row, so a failed write must not
    make the next identical frame look already sent."""
    k = apex3tkl.Apex3TKL.__new__(apex3tkl.Apex3TKL)
    k._init_state()

    def gone(payload, n):
        raise IOError("not connected")
    monkeypatch.setattr(k, "_write", gone)
    for _ in range(5):
        with pytest.raises(IOError):
            k.set_colors(BLACK)
