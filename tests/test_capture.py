"""Capture backends and thread, without touching a screen or GPU."""
import os
import random
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dxgi_capture as dx  # noqa: E402
import screen  # noqa: E402

FRAME = b"\x01" * (48 * 27 * 4)


# ------------------------------------------------- Desktop Duplication --
class FakeDup(dx.DXGIGrabber):
    """The real grab() over a scripted AcquireNextFrame."""

    def __init__(self, script, last=FRAME):
        self.cols, self.rows = 48, 27
        self.dup, self._held, self._last = 1, False, last
        self.wait_ms, self.waited = 8, 0.0
        self.script, self.calls = list(script), []

    def _acquire(self, timeout):
        self.calls.append("acquire")
        code, desktop_changed = self.script.pop(0)
        return code, desktop_changed, (7 if code == 0 else None)

    def _release_held(self):
        if self._held:
            self.calls.append("release")
            self._held = False

    def _take(self, res):
        self._last = b"new%d" % len(self.calls)
        return self._last


def test_frame_is_held_until_just_before_the_next_acquire():
    """Released early, Windows copies every desktop update (240 a second) into
    our surface; held, only the one we ask for."""
    g = FakeDup([(0, True), (0, True)])
    g.grab()
    assert g.calls == ["acquire"] and g._held
    g.grab()
    assert g.calls == ["acquire", "release", "acquire"] and g._held


def test_mouse_only_frames_do_not_starve_the_lights():
    g = FakeDup([(0, False), (0, False), (0, True)])
    assert g.grab().startswith(b"new")
    assert g.calls == ["acquire", "release", "acquire", "release", "acquire"]


def test_still_desktop_reuses_the_last_frame():
    g = FakeDup([(dx.DXGI_ERROR_WAIT_TIMEOUT, False)])
    assert g.grab() is FRAME
    assert not g._held


def test_access_lost_drops_the_duplication_and_keeps_the_frame():
    g = FakeDup([(dx.DXGI_ERROR_ACCESS_LOST, False)])
    released = []
    g._drop_dup = lambda: released.append(True) or setattr(g, "dup", None)
    assert g.grab() is FRAME
    assert released and g.dup is None


# ---------------------------------------------------- choosing a method --
class Fake:
    sw, sh = 1920, 1080

    def __init__(self, name):
        self.backend = name

    def grab(self):
        return FRAME

    def close(self):
        pass


@pytest.fixture
def backends(monkeypatch):
    """Every backend opens unless it is in the returned `broken` set."""
    broken = set()

    def opener(name):
        def make(cols, rows, fps):
            if name in broken:
                raise OSError("nope")
            return Fake(name)
        return make
    monkeypatch.setattr(screen, "OPENERS", {n: opener(n) for n in ("dxgi", "wgc", "gdi")})
    return broken


@pytest.mark.parametrize("want,broken,got", [
    ("auto", (), "dxgi"), ("auto", ("dxgi",), "wgc"), ("auto", ("dxgi", "wgc"), "gdi"),
    ("dxgi", ("dxgi",), "wgc"), ("wgc", (), "wgc"), ("wgc", ("wgc",), "dxgi"),
    ("gdi", (), "gdi"), ("nonsense", (), "dxgi")])
def test_gdi_is_only_ever_the_last_resort(backends, want, broken, got):
    backends.update(broken)
    g, note = screen.make_grabber(48, 27, want)
    assert g.backend == got
    assert bool(note) == bool(broken)


def test_a_method_that_keeps_failing_is_skipped(backends):
    assert screen.make_grabber(48, 27, "dxgi", avoid={"dxgi"})[0].backend == "wgc"
    assert screen.make_grabber(48, 27, "auto", avoid={"dxgi", "wgc"})[0].backend == "gdi"


def _run_thread(monkeypatch, grabber, seconds, **kw):
    monkeypatch.setattr(screen, "make_grabber", lambda *a, **k: (grabber, ""))
    t = screen.CaptureThread(**kw)
    t.start()
    time.sleep(seconds)
    t.stop()
    t.join(2)
    return t


def _counting(name):
    g = Fake(name)
    g.n = 0

    def grab():
        g.n += 1
        return FRAME
    g.grab = grab
    return g


def test_gdi_rate_is_capped_but_gpu_methods_are_not(monkeypatch):
    """Each GDI grab stops the compositor for ~15 ms."""
    gdi, dxgi = _counting("gdi"), _counting("dxgi")
    _run_thread(monkeypatch, gdi, 0.6, max_fps=60)
    _run_thread(monkeypatch, dxgi, 0.6, max_fps=60)
    assert gdi.n <= 0.6 * screen.GDI_MAX_FPS + 2
    assert dxgi.n > 2 * gdi.n


def test_time_spent_waiting_for_a_frame_is_not_reported_as_cost(monkeypatch):
    g = Fake("dxgi")

    def grab():
        time.sleep(0.01)
        g.waited = 0.01
        return FRAME
    g.grab = grab
    t = _run_thread(monkeypatch, g, 0.7, max_fps=60)
    assert t.grab_ms < 5


def test_failing_method_falls_back_then_is_tried_again(monkeypatch):
    opened, logs = [], []

    def make(cols, rows, backend, avoid=(), fps=30):
        name = "wgc" if "dxgi" in avoid else "dxgi"
        opened.append(name)
        g = Fake(name)
        if name == "dxgi" and len(opened) < 3:
            def bad():
                raise OSError("boom")
            g.grab = bad
        return g, ""
    monkeypatch.setattr(screen, "make_grabber", make)
    monkeypatch.setattr(screen.CaptureThread, "REBUILD_AFTER", 1)
    monkeypatch.setattr(screen.CaptureThread, "FAIL_SLEEP", 0.01)
    monkeypatch.setattr(screen.CaptureThread, "RETRY_WANTED_SEC", 0.3)
    t = screen.CaptureThread(backend="dxgi", log=logs.append)
    t.start()
    time.sleep(0.8)
    t.stop()
    t.join(2)
    assert opened[:4] == ["dxgi", "dxgi", "wgc", "dxgi"]


def test_a_method_that_could_not_start_is_tried_again_quietly(monkeypatch, backends):
    logs = []
    backends.add("dxgi")
    monkeypatch.setattr(screen.CaptureThread, "RETRY_WANTED_SEC", 0.1)
    t = screen.CaptureThread(backend="auto", log=logs.append)
    t.start()
    time.sleep(0.5)                     # retries at 0.1 and 0.3 s, both fail
    assert t.backend == "wgc"
    assert logs == ["capture : wgc - dxgi unavailable (nope)"]
    backends.clear()
    time.sleep(0.6)                     # the next retry finds it working
    t.stop()
    t.join(2)
    assert t.backend == "dxgi" and logs[-1] == "capture : dxgi"


# ------------------------------------------------------------- sampling --
def _old_region(raw, c, mode, k, x0, y0, x1, y1):
    """The straightforward per-pixel version the fast one must match."""
    L, ar, ag, ab, ws = screen.TO_LINEAR, 0.0, 0.0, 0.0, 0.0
    for y in range(y0, y1):
        for x in range(x0, x1):
            b, g, r = raw[(y * c + x) * 4:(y * c + x) * 4 + 3]
            mx, mn, w = max(r, g, b), min(r, g, b), 1.0
            if mode == "vivid" and mx:
                w = 1.0 + k * ((mx - mn) / mx) * (mx / 64.0 if mx < 64 else 1.0)
            if mode == "mean":
                ar += r; ag += g; ab += b
            else:
                ar += L[r] * w; ag += L[g] * w; ab += L[b] * w
            ws += w
    if mode == "mean":
        return tuple(int(v // ws) for v in (ar, ag, ab))
    s = screen._INV_N - 1
    return tuple(screen.TO_SRGB[min(s, int(v / ws * s / screen._LIN_SCALE))] for v in (ar, ag, ab))


@pytest.mark.parametrize("mode", ["mean", "linear", "vivid"])
def test_fast_sampling_matches_the_per_pixel_version(mode):
    rnd = random.Random(4)
    raw = bytes(rnd.choice((0, 3, 40, rnd.randrange(256))) for _ in range(48 * 27 * 4))
    s = screen.Sampler(48, 27, mode, 4.0)
    s.prepare(raw)
    for _ in range(200):
        x0, y0 = rnd.randrange(47), rnd.randrange(26)
        x1, y1 = rnd.randrange(x0 + 1, 49), rnd.randrange(y0 + 1, 28)
        want = _old_region(raw, 48, mode, 4.0, x0, y0, x1, y1)
        got = s.region(raw, x0, y0, x1, y1)
        assert all(abs(a - b) <= 1 for a, b in zip(want, got)), (want, got)


def test_a_new_frame_is_never_answered_from_the_last_one():
    for mode in ("mean", "linear", "vivid"):
        s = screen.Sampler(48, 27, mode)
        for v in (10, 200, 90):
            raw = bytes([v] * (48 * 27 * 4))
            s.prepare(raw)
            assert s.region(raw, 3, 3, 9, 20) == (v, v, v)


def test_sampler_follows_a_quality_change_on_the_same_frame():
    raw = bytes([10, 200, 30, 255, 90, 90, 90, 255] * (24 * 27))
    s = screen.Sampler(48, 27, "vivid", 8.0)
    s.prepare(raw)
    vivid = s.region(raw, 0, 0, 48, 27)
    s.mode = "linear"
    s.prepare(raw)
    assert s.region(raw, 0, 0, 48, 27) != vivid


# ------------------------------------------------------------- readback --
def test_bgra_pick_takes_the_right_pixels():
    row = bytes(range(40))                       # 10 pixels
    assert dx._pick_bgra([row], [0, 3, 9]) == row[0:4] + row[12:16] + row[36:40]


def test_fp16_white_black_and_order():
    import struct
    row = struct.pack("<12e", 1.0, 0.0, 0.0, 1.0,  0.0, 0.0, 1.0, 1.0,  9.0, -1.0, 0.5, 1.0)
    out = dx.DXGIGrabber._fp16_to_bgra([row], [0, 1, 2])
    assert out[0:4] == bytes((0, 0, 255, 255))   # red -> BGRA
    assert out[4:8] == bytes((255, 0, 0, 255))
    assert out[8:12] == bytes((188, 0, 255, 255))


def test_fp16_odd_values_do_not_break_the_frame():
    import struct
    nan, inf = float("nan"), float("inf")
    row = struct.pack("<8e", nan, inf, -inf, 1.0,  1e-7, 0.0024, 0.9999, 1.0)
    out = dx.DXGIGrabber._fp16_to_bgra([row], [0, 1])
    assert out == bytes((0, 255, 0, 255, 255, 8, 0, 255))


def test_fp16_round_trips_every_srgb_level():
    import struct
    for v in range(256):
        row = struct.pack("<4e", *[screen._srgb_to_linear(v)] * 3, 1.0)
        assert dx.DXGIGrabber._fp16_to_bgra([row], [0])[:3] == bytes((v, v, v))
