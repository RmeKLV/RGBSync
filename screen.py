"""Screen capture via GDI StretchBlt -> small RGB grid. No dependencies.

The grab costs ~12.5ms regardless of grid size (it reads back from the GPU),
so CaptureThread runs it on its own thread and publishes the latest frame.
That lets device writes overlap with capture instead of queueing behind it.
"""
import ctypes, threading, time
from ctypes import wintypes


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

    def prepare(self, raw):
        """Precompute linear values + weights once, amortised over every device."""
        if self.mode == "mean" or raw is None:
            self._lr = None
            return
        n = self.cols * self.rows
        lr = [0] * n; lg = [0] * n; lb = [0] * n
        L = TO_LINEAR
        k = self.vividness if self.mode == "vivid" else 0.0
        w = [1.0] * n
        for i in range(n):
            j = i << 2
            b = raw[j]; g = raw[j + 1]; r = raw[j + 2]
            lr[i] = L[r]; lg[i] = L[g]; lb[i] = L[b]
            if k:
                mx = r if r > g else g
                if b > mx: mx = b
                mn = r if r < g else g
                if b < mn: mn = b
                # HSV saturation alone rates (3,1,1) as 67% saturated, so
                # near-black capture noise outvoted real colour in dark
                # scenes. Fade the boost in over the bottom quarter.
                if mx:
                    w[i] = 1.0 + k * ((mx - mn) / mx) * (mx / 64.0 if mx < 64 else 1.0)
        self._lr, self._lg, self._lb, self._w = lr, lg, lb, w

    def region(self, raw, x0, y0, x1, y1):
        c, r = self.cols, self.rows
        x0 = max(0, min(c - 1, int(x0))); x1 = max(x0 + 1, min(c, int(x1)))
        y0 = max(0, min(r - 1, int(y0))); y1 = max(y0 + 1, min(r, int(y1)))

        if self._lr is None:                       # plain sRGB mean
            rr = gg = bb = 0
            n = (x1 - x0) * (y1 - y0)
            for y in range(y0, y1):
                base = y * c
                for x in range(x0, x1):
                    i = (base + x) * 4
                    rr += raw[i + 2]; gg += raw[i + 1]; bb += raw[i]
            return (rr // n, gg // n, bb // n)

        lr, lg, lb, wt = self._lr, self._lg, self._lb, self._w
        ar = ag = ab = 0.0
        wsum = 0.0
        for y in range(y0, y1):
            base = y * c
            for x in range(x0, x1):
                i = base + x
                w = wt[i]
                ar += lr[i] * w; ag += lg[i] * w; ab += lb[i] * w
                wsum += w
        if wsum <= 0:
            return (0, 0, 0)
        s = _INV_N - 1
        return (TO_SRGB[min(s, int(ar / wsum * s / _LIN_SCALE))],
                TO_SRGB[min(s, int(ag / wsum * s / _LIN_SCALE))],
                TO_SRGB[min(s, int(ab / wsum * s / _LIN_SCALE))])


class ScreenGrabber:
    """Downsamples the primary monitor to a cols x rows BGRA grid. GDI path:
    the fallback when DXGI Desktop Duplication (dxgi_capture.py) can't run."""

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

    def close(self):
        try:
            gdi32.DeleteObject(self.hbm)
            gdi32.DeleteDC(self.hdc_mem)
            user32.ReleaseDC(0, self.hdc_screen)
        except Exception:
            pass


def make_grabber(cols, rows, backend="auto"):
    """-> (grabber, note). DXGI when it works, GDI otherwise.

    note says why DXGI was not used, for the log; empty when it was.
    """
    wgc_note = ""
    if backend == "wgc":
        try:
            from wgc_capture import WGCGrabber
            return WGCGrabber(cols, rows), ""
        except Exception as e:
            wgc_note = f"WGC unavailable ({e}) - "
            backend = "auto"
    if backend in ("auto", "dxgi"):
        try:
            from dxgi_capture import DXGIGrabber
            return DXGIGrabber(cols, rows), wgc_note.rstrip(" -")
        except Exception as e:
            note = f"{wgc_note}DXGI unavailable ({e}) - using GDI"
    else:
        note = "GDI (set in config)"
    return ScreenGrabber(cols, rows), note


class CaptureThread(threading.Thread):
    """Grabs continuously; `latest()` returns the most recent frame.

    The grabber is created inside run() so its GDI objects / D3D11 context
    belong to this thread - neither may be used from any other.

    Every grab makes DWM hand the composited desktop back from the GPU and
    scales it on the CPU, so this is the one part of the app a game can feel.
    The engine sets max_fps to its own frame rate each tick - this used to run
    at a fixed 120/s while the engine consumed 30-60 - and pauses it outright
    while the lights are held dark.
    """

    REBUILD_AFTER = 10      # consecutive failed grabs before recreating the grabber
    FALLBACK_WINDOW = 60.0  # a second rebuild within this many seconds -> GDI
    RETRY_WANTED_SEC = 30.0 # on a GDI fallback, try the chosen method again this often

    def __init__(self, cols=48, rows=27, max_fps=30, backend="auto", log=None):
        super().__init__(daemon=True)
        self.cols, self.rows = cols, rows
        self.max_fps = max_fps
        self.want_backend = backend
        self.backend = ""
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
        # A GDI fallback used to be permanent: the second rebuild of a session
        # dropped to GDI for good. A game that runs at its own resolution
        # (CS2 at 1440x1080) changes display mode on every launch and alt-tab,
        # so a couple of alt-tabs left the app on GDI - slow enough to make
        # the game stutter, and blind to some fullscreen games.
        rebuilt_at = -1e9           # last rebuild after repeated failures
        fallback_at = 0.0           # when we fell back to GDI; 0 = not on a fallback
        resized_at = 0.0            # last rebuild for a resolution change
        while not self._halt.is_set():
            try:
                if self._switch.is_set():
                    # method changed from the settings: drop the old grabber and
                    # let the reopen below build the new one, with a fresh
                    # fallback budget
                    self._switch.clear()
                    g = self._close(g)
                    fails, rebuilt_at, fallback_at = 0, -1e9, 0.0
                if self._paused.is_set():
                    # Let go of the screen entirely. A live Desktop Duplication
                    # keeps DWM compositing for it even if nobody acquires
                    # frames, and that is what costs a game its direct path.
                    g = self._close(g)
                    self.fps = 0.0
                    time.sleep(0.1)
                    n, t0, spent = 0, time.perf_counter(), 0.0
                    continue
                if g is not None and fallback_at and                         time.time() - fallback_at > self.RETRY_WANTED_SEC:
                    # GDI was a stopgap: give the chosen method another go
                    # (a further failure soon after falls back again)
                    g = self._close(g)
                    fallback_at = 0.0
                if g is None:
                    try:
                        g = self._open("gdi" if fallback_at else self.want_backend)
                    except Exception as e:
                        self.log(f"capture : reopen failed: {e}")
                        time.sleep(0.5)
                        continue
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
                    if time.time() - resized_at < 1.0:
                        time.sleep(0.3)     # mode still settling: don't spin
                    resized_at = time.time()
                    continue
                except Exception as e:
                    fails += 1
                    if fails == 1:
                        self.log(f"capture : {g.backend} grab failed: {e}")
                    if fails >= self.REBUILD_AFTER:
                        # HDR change, driver reset... start over; if DXGI/WGC
                        # needed a rebuild a moment ago too, use GDI for a while
                        backend = g.backend
                        g = self._close(g)
                        now = time.time()
                        if backend in ("dxgi", "wgc") and                                 now - rebuilt_at < self.FALLBACK_WINDOW:
                            fallback_at = now
                            self.log(f"capture : {backend} keeps failing - GDI for "
                                     f"{self.RETRY_WANTED_SEC:.0f}s, then {backend} again")
                        rebuilt_at, fails = now, 0
                    time.sleep(0.2)
                    continue
                spent += time.perf_counter() - t
                with self._lock:
                    self._raw = raw
                self._ready.set()
                n += 1
                if n >= 20:
                    el = time.perf_counter() - t0
                    self.fps = n / el if el else 0.0
                    self.grab_ms = spent / n * 1000
                    n, t0, spent = 0, time.perf_counter(), 0.0
                dt = time.perf_counter() - t
                time.sleep(max(0.0, 1.0 / max(1, self.max_fps) - dt))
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

    def _open(self, backend):
        g, note = make_grabber(self.cols, self.rows, backend)
        self.backend = g.backend
        self.screen_size = (g.sw, g.sh)
        self.log(f"capture : {g.backend}" + (f" - {note}" if note else ""))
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
