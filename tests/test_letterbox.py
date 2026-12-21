import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from letterbox import Letterbox  # noqa: E402

C, R = 48, 27
FULL = (0, 0, C, R)
BARRED = (0, 2, C, R - 2)


def picture(bars):
    raw = bytearray([200] * (C * R * 4))
    n = bars * C * 4
    if n:
        raw[:n] = bytes(n)
        raw[-n:] = bytes(n)
    return raw


def run(lb, raw, start, seconds, fps=30):
    for i in range(int(seconds * fps) + 1):
        rect = lb.update(raw, now=start + i / fps)
    return rect


def test_brief_dark_edges_do_not_crop():
    lb = Letterbox(C, R)
    assert run(lb, picture(2), 100.0, 2.0) == FULL
    assert run(lb, picture(0), 102.1, 1.0) == FULL
    # the wait starts over, it does not add up across separate dark moments
    assert run(lb, picture(2), 103.2, 2.0) == FULL


def test_steady_bars_crop_and_release_quickly():
    lb = Letterbox(C, R)
    assert run(lb, picture(2), 100.0, 3.1) == BARRED
    assert run(lb, picture(0), 103.2, 0.2) == FULL
