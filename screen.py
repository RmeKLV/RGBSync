"""Screen capture -> small RGB grid. No dependencies.

CaptureThread grabs on its own thread and publishes the latest frame, so
device writes overlap with capture instead of queueing behind it. It picks the
method: Desktop Duplication (dxgi_capture.py), Windows Graphics Capture
(wgc_capture.py), or the GDI fallback in this file.
"""
import ctypes, threading, time
from ctypes import wintypes
from operator import mul


class ResolutionChanged(OSError):
    """Raised by a grabber whose desktop size changed under it. Defined here
    so screen.py needs no D3D import; dxgi_capture re-exports it."""


user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
try:
    ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

SRCCOPY, COLORONCOLOR, HALFTONE, BI_RGB = 0x00CC0020, 3, 4, 0


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _srgb_to_linear(v):
    v /= 255.0
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(v):
    v = max(0.0, min(1.0, v))
    v = v * 12.92 if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055
    return int(255.0 * v + 0.5)


_LIN_SCALE = 65535
# sRGB byte -> linear light, and a reverse table fine enough to avoid banding
TO_LINEAR = [int(_srgb_to_linear(v) * _LIN_SCALE + 0.5) for v in range(256)]
_INV_N = 4096
TO_SRGB = bytes(_linear_to_srgb(i / (_INV_N - 1)) for i in range(_INV_N))


class Sampler:
    """Region averaging over a raw BGRA grid. Pure data - safe on any thread.

    Three quality modes:
      "mean"   - arithmetic mean of sRGB bytes. Cheapest, but averaging gamma-
                 encoded values mixes colours darker and muddier than real light.
      "linear" - convert to linear light, average, convert back. Physically how
                 light actually mixes; small bright things stop vanishing.
      "vivid"  - linear, but each cell weighted by its saturation, so a colourful
                 object on a drab background drives the colour instead of being
                 averaged into grey. `vividness` sets how hard it leans.

    Call prepare(raw) once per frame before the region() calls for that frame.
    """

    def __init__(self, cols, rows, mode="vivid", vividness=4.0):
        self.cols, self.rows = cols, rows
        self.mode = mode
        self.vividness = vividness
        self._lr = None
        self._for = None        # what _lr.._w were computed from
        self._memo = {}         # cell rectangle -> colour, for this frame

    def prepare(self, raw):
        """Precompute linear values + weights once, amortised over every
        device - and only once per frame: a still screen costs nothing."""
        if self.mode == "mean" or raw is None:
            self._lr = self._for = None
            self._memo = {}
            return
        key = (raw, self.mode, self.vividness)
        if key == self._for:
            return
        r, g, b = raw[2::4], raw[1::4], raw[0::4]
        L = TO_LINEAR.__getitem__
        lr, lg, lb, w = list(map(L, r)), list(map(L, g)), list(map(L, b)), None
        if self.mode == "vivid":
            # HSV saturation alone rates (3,1,1) as 67% saturated, so
            # near-black capture noise outvoted real colour in dark
            # scenes. Fade the boost in over the bottom quarter.
            k = self.vividness
            w = [1.0 + k * ((mx - mn) / mx) * (mx / 64.0 if mx < 64 else 1.0) if mx else 1.0
                 for mx, mn in zip(map(max, r, g, b), map(min, r, g, b))]
            lr, lg, lb = (list(map(mul, c, w)) for c in (lr, lg, lb))
        self._lr, self._lg, self._lb, self._w = lr, lg, lb, w
        self._for = key
        self._memo = {}         # last: region() reads it first (GUI thread too)

    def region(self, raw, x0, y0, x1, y1):
        c, r = self.cols, self.rows
        x0 = max(0, min(c - 1, int(x0))); x1 = max(x0 + 1, min(c, int(x1)))
        y0 = max(0, min(r - 1, int(y0))); y1 = max(y0 + 1, min(r, int(y1)))
        # A long LED strip over a narrow region asks for the same few cells
        # many times (the BM38's 48 LEDs often share 6 columns).
        memo, cells = self._memo, (x0, y0, x1, y1)
        got = memo.get(cells)
        if got is None:
            got = memo[cells] = self._average(raw, *cells)
        return got

    def _average(self, raw, x0, y0, x1, y1):
        c = self.cols
        n = (x1 - x0) * (y1 - y0)
        first, last = y0 * c + x0, (y1 - 1) * c + x1    # cells first..last-1
        if x1 - x0 >= y1 - y0:      # fewest slices: row by row...
            runs = [slice(i, i + x1 - x0) for i in range(first, last, c)]
        else:                       # ...or column by column
            runs = [slice(first + i, last, c) for i in range(x1 - x0)]

        if self._lr is None:                       # plain sRGB mean
            rr = gg = bb = 0
            r, g, b = raw[2::4], raw[1::4], raw[0::4]
            for run in runs:
                rr += sum(r[run]); gg += sum(g[run]); bb += sum(b[run])
            return (rr // n, gg // n, bb // n)

        lr, lg, lb, w = self._lr, self._lg, self._lb, self._w
        ar = ag = ab = 0
        wsum = 0.0 if w else n
        for run in runs:
            ar += sum(lr[run]); ag += sum(lg[run]); ab += sum(lb[run])
            if w:
                wsum += sum(w[run])
        s = _INV_N - 1
        return (TO_SRGB[min(s, int(ar / wsum * s / _LIN_SCALE))],
                TO_SRGB[min(s, int(ag / wsum * s / _LIN_SCALE))],
                TO_SRGB[min(s, int(ab / wsum * s / _LIN_SCALE))])


# Every GDI grab stops Windows' compositor until the desktop has been read back
# from the GPU: ~15 ms on a 1080p 240 Hz screen, even for a single pixel ~4 ms.
# Nothing on screen updates meanwhile, so 30 grabs a second took the compositor
# from 240 to 200 updates a second and 60 grabs to 160 - it looks like a 60 Hz
# monitor. There is no cheap way to do it, only doing it less often.
GDI_MAX_FPS = 10


class ScreenGrabber:
    """Downsamples the primary monitor to a cols x rows BGRA grid. GDI path:
    the last resort when neither GPU method can run - see GDI_MAX_FPS."""

    backend = "gdi"

    def __init__(self, cols=48, rows=27, stretch=HALFTONE):
        self.cols, self.rows = cols, rows
        self.sw = user32.GetSystemMetrics(0)
        self.sh = user32.GetSystemMetrics(1)
        self.hdc_screen = user32.GetDC(0)
        self.hdc_mem = gdi32.CreateCompatibleDC(self.hdc_screen)
        self.hbm = gdi32.CreateCompatibleBitmap(self.hdc_screen, cols, rows)
        gdi32.SelectObject(self.hdc_mem, self.hbm)
        gdi32.SetStretchBltMode(self.hdc_mem, stretch)

        self.bmi = BITMAPINFO()
        h = self.bmi.bmiHeader
        h.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        h.biWidth, h.biHeight = cols, -rows        # negative => top-down
        h.biPlanes, h.biBitCount, h.biCompression = 1, 32, BI_RGB
        self.buf = ctypes.create_string_buffer(cols * rows * 4)

    def grab(self):
        gdi32.StretchBlt(self.hdc_mem, 0, 0, self.cols, self.rows,
                         self.hdc_screen, 0, 0, self.sw, self.sh, SRCCOPY)
        gdi32.GetDIBits(self.hdc_mem, self.hbm, 0, self.rows,
                        self.buf, ctypes.byref(self.bmi), 0)
        return self.buf.raw

    def set_fps(self, fps):
        pass

    def close(self):
        try:
            gdi32.DeleteObject(self.hbm)
            gdi32.DeleteDC(self.hdc_mem)
            user32.ReleaseDC(0, self.hdc_screen)
        except Exception:
            pass


def _open_dxgi(cols, rows, fps):
    from dxgi_capture import DXGIGrabber
    return DXGIGrabber(cols, rows)


def _open_wgc(cols, rows, fps):
    from wgc_capture import WGCGrabber
    return WGCGrabber(cols, rows, fps)


def _open_gdi(cols, rows, fps):
    return ScreenGrabber(cols, rows)


OPENERS = {"dxgi": _open_dxgi, "wgc": _open_wgc, "gdi": _open_gdi}
# smoothest first; GDI only when neither GPU method works
ORDER = {"auto": ("dxgi", "wgc", "gdi"), "dxgi": ("dxgi", "wgc", "gdi"),
         "wgc": ("wgc", "dxgi", "gdi"), "gdi": ("gdi",)}


def first_choice(backend):
    return ORDER.get(backend, ORDER["auto"])[0]


def make_grabber(cols, rows, backend="auto", avoid=(), fps=30):
    """-> (grabber, note): the first method in the backend's order that opens.

    avoid: methods to skip because they keep failing (GDI is never skipped).
    note says which ones could not start and why, for the log.
    """
    failed = []
    for name in ORDER.get(backend, ORDER["auto"]):
        if name in avoid and name != "gdi":
            continue
        try:
            return OPENERS[name](cols, rows, fps), "; ".join(failed)
        except Exception as e:
            failed.append(f"{name} unavailable ({e})")
    raise OSError("; ".join(failed))


class CaptureThread(threading.Thread):
    """Grabs continuously; `latest()` returns the most recent frame.

    The grabber is created inside run() so its GDI objects / D3D11 context
    belong to this thread - neither may be used from any other.

    This is the one part of the app a game can feel. The engine sets max_fps
    to its own frame rate each tick and pauses capture outright while the
    lights are held dark; GDI is capped lower still (GDI_MAX_FPS).
    """

    REBUILD_AFTER = 10      # consecutive failed grabs before recreating the grabber
    FALLBACK_WINDOW = 60.0  # a second rebuild within this many seconds -> next method
    RETRY_WANTED_SEC = 30.0 # on a fallback, try the chosen method again after this...
    RETRY_MAX_SEC = 600.0   # ...then after twice as long each time, up to this
    FAIL_SLEEP = 0.2        # pause after a failed grab

    def __init__(self, cols=48, rows=27, max_fps=30, backend="auto", log=None):
        super().__init__(daemon=True)
        self.cols, self.rows = cols, rows
        self.max_fps = max_fps
        self.want_backend = backend
        self.backend = ""
        self._opened = ""           # last "capture : ..." line logged by _open
        self.log = log or (lambda m: None)
        self._raw = None
        self._lock = threading.Lock()
        self._halt = threading.Event()     # not _stop: Thread uses that name
        self._ready = threading.Event()
        self._paused = threading.Event()
        self._switch = threading.Event()   # set by set_backend(): reopen now
        self.fps = 0.0
        self.grab_ms = 0.0          # mean cost of one grab, last 20 grabs
        self.screen_size = (0, 0)

    def run(self):
        g = None
        n, t0, spent, fails = 0, time.perf_counter(), 0.0, 0
        # A fallback must not be permanent: a game that runs at its own
        # resolution (CS2 at 1440x1080) changes display mode on every launch
        # and alt-tab, so a couple of alt-tabs used to leave the app on GDI -
        # slow enough to make the game stutter.
        rebuilt = {}                # method -> last rebuild after repeated failures
        avoid = set()               # methods that keep failing
        retry_in, retry_at = self.RETRY_WANTED_SEC, None    # None = not on a fallback
        resized_at = -1e9           # last rebuild for a resolution change
        rate = None                 # the max_fps the grabber was told about
        while not self._halt.is_set():
            try:
                if self._switch.is_set():
                    # method changed from the settings: drop the old grabber and
                    # let the reopen below build the new one, with a fresh
                    # fallback budget
                    self._switch.clear()
                    g = self._close(g)
                    fails, rebuilt = 0, {}
                    avoid, retry_in = set(), self.RETRY_WANTED_SEC
                if self._paused.is_set():
                    # Let go of the screen entirely: while a capture is
                    # attached Windows does work for it on every frame, even
                    # if nobody asks for one.
                    g = self._close(g)
                    self.fps = 0.0
                    time.sleep(0.1)
                    n, t0, spent = 0, time.perf_counter(), 0.0
                    continue
                if g is not None and retry_at and time.monotonic() > retry_at:
                    # the fallback was a stopgap: give the chosen method
                    # another go (a further failure soon after falls back again)
                    g = self._close(g)
                    avoid = set()
                if g is None:
                    try:
                        rate = self.max_fps
                        g = self._open(self.want_backend, avoid, rate)
                    except Exception as e:
                        self.log(f"capture : reopen failed: {e}")
                        time.sleep(0.5)
                        continue
                    if g.backend == first_choice(self.want_backend):
                        retry_at = None
                    else:
                        # it could not start, or keeps failing. It may be a
                        # mode change that passes or a rotated display that
                        # doesn't, so ask less and less often.
                        retry_at = time.monotonic() + retry_in
                        retry_in = min(2 * retry_in, self.RETRY_MAX_SEC)
                if rate != self.max_fps:
                    rate = self.max_fps
                    g.set_fps(rate)
                t = time.perf_counter()
                try:
                    raw = g.grab()
                    fails = 0
                except ResolutionChanged as e:
                    # A display mode change. Rebuild for the new size at once,
                    # on the chosen method: it is not a fault and must not
                    # count towards the GDI fallback.
                    self.log(f"capture : {e} - restarting {g.backend}")
                    g = self._close(g)
                    if time.monotonic() - resized_at < 1.0:
                        time.sleep(0.3)     # mode still settling: don't spin
                    resized_at = time.monotonic()
                    continue
                except Exception as e:
                    fails += 1
                    if fails == 1:
                        self.log(f"capture : {g.backend} grab failed: {e}")
                    if fails >= self.REBUILD_AFTER:
                        # HDR change, driver reset... start over; if this method
                        # needed that a moment ago too, use the next one for a while
                        name, now = g.backend, time.monotonic()
                        g = self._close(g)
                        if name != "gdi" and \
                                now - rebuilt.get(name, -1e9) < self.FALLBACK_WINDOW:
                            avoid.add(name)
                            self.log(f"capture : {name} keeps failing - using another "
                                     f"method, {name} again in {retry_in:.0f}s")
                        rebuilt[name], fails = now, 0
                    time.sleep(self.FAIL_SLEEP)
                    continue
                # sleeping until the next refresh is not a cost
                spent += time.perf_counter() - t - getattr(g, "waited", 0.0)
                with self._lock:
                    self._raw = raw
                self._ready.set()
                n += 1
                if n >= 20:
                    el = time.perf_counter() - t0
                    self.fps = n / el if el else 0.0
                    self.grab_ms = spent / n * 1000
                    if retry_at is None:            # the chosen method works
                        retry_in = self.RETRY_WANTED_SEC
                    n, t0, spent = 0, time.perf_counter(), 0.0
                dt = time.perf_counter() - t
                fps = min(rate, GDI_MAX_FPS) if g.backend == "gdi" else rate
                time.sleep(max(0.0, 1.0 / max(1, fps) - dt))
            except Exception as e:
                # Nothing may end this thread: if it dies, latest() hands out
                # the same frame forever and every light freezes on it.
                self.log(f"capture : error: {type(e).__name__}: {e} - restarting")
                g = self._close(g)
                time.sleep(1.0)
        self._close(g)

    @staticmethod
    def _close(g):
        if g is not None:
            try:
                g.close()
            except Exception:
                pass
        return None

    def _open(self, backend, avoid, fps):
        g, note = make_grabber(self.cols, self.rows, backend, avoid=avoid, fps=fps)
        self.backend = g.backend
        self.screen_size = (g.sw, g.sh)
        line = f"capture : {g.backend}" + (f" - {note}" if note else "")
        if not note or line != self._opened:    # don't repeat a failed retry
            self.log(line)
        self._opened = line
        return g

    def latest(self):
        with self._lock:
            return self._raw

    def wait_ready(self, timeout=3.0):
        return self._ready.wait(timeout)

    def set_backend(self, backend):
        """Switch capture method live ("auto" | "wgc" | "dxgi" | "gdi")."""
        if backend != self.want_backend:
            self.want_backend = backend
            self._switch.set()

    def pause(self, on=True):
        (self._paused.set if on else self._paused.clear)()

    def stop(self):
        self._halt.set()
