"""The frame loop's per-frame work: do none of it twice."""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ambient  # noqa: E402
from screen import Sampler  # noqa: E402

A = bytes([200, 40, 10, 255] * (48 * 27))
B = bytes([10, 40, 200, 255] * (48 * 27))


@pytest.fixture
def eng(monkeypatch):
    monkeypatch.setattr(ambient, "CFG", copy.deepcopy(ambient.DEFAULTS))
    ambient.CFG["smoothing"] = 0.0
    e = ambient.Engine.__new__(ambient.Engine)
    e.C, e.R = 48, 27
    e.grab = Sampler(48, 27, "linear")
    e.content = (0, 0, 48, 27)
    e.counts, e.preview = {"bm38": 48}, {}
    e.sm = {"bm38": ambient.Smoother(48)}
    e._graded = {}
    e.samples = 0
    real = e.sample

    def counted(*a):
        e.samples += 1
        return real(*a)
    e.sample = counted
    return e


def colours(e, raw):
    e.grab.prepare(raw)
    return e._colors(raw, "bm38")


def test_unchanged_screen_is_not_sampled_again(eng):
    first = colours(eng, A)
    assert colours(eng, A) == first
    assert colours(eng, bytes(bytearray(A))) == first      # equal, not identical (GDI)
    assert eng.samples == 1
    assert colours(eng, B) != first
    assert eng.samples == 2


@pytest.mark.parametrize("change", [
    lambda c: c["regions"]["bm38"].update(x=0.5, w=0.5),
    lambda c: c["device"]["bm38"]["gain"].__setitem__(0, 0.5),
    lambda c: c.update(saturation=0.2),
    lambda c: c.update(hue_correct=False),
    lambda c: c.update(black_floor=250),
])
def test_a_setting_changed_live_applies_on_a_still_screen(eng, change):
    colours(eng, A)
    change(ambient.CFG)
    colours(eng, A)
    assert eng.samples == 2


def test_letterbox_crop_change_applies_on_a_still_screen(eng):
    colours(eng, A)
    eng.content = (0, 4, 48, 23)
    colours(eng, A)
    assert eng.samples == 2


def test_smoothing_still_settles_on_a_still_screen(eng):
    ambient.CFG["smoothing"] = 0.5
    first = colours(eng, A)
    for _ in range(80):
        last = colours(eng, A)
    assert last != first and eng.samples == 1
    ambient.CFG["smoothing"] = 0.0
    assert max(abs(a - b) for p, q in zip(colours(eng, A), last) for a, b in zip(p, q)) <= 1


def test_blackout_then_same_frame_fades_back_in(eng):
    want = colours(eng, A)
    eng.sm["bm38"].reset()
    assert colours(eng, A) == want
