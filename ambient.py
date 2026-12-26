"""Screen-ambient sync engine.

  OpenRGB SDK  -> motherboard (and an RGB mouse, if there is one - off by
                  default: the Razer Viper on this desk has no LEDs to drive)
  direct HID   -> SteelSeries Apex 3 TKL, ASUS XG248Q backlight,
                  Fifine BM38 arm, Fifine AM8 Pro mic

The Apex 3 TKL is always driven by apex3tkl.py, even when OpenRGB lists it.
OpenRGB is normally installed as a LocalSystem service, and a service scans for
devices once at boot and never again: a keyboard that has reconnected since is
still listed, still accepts colours, and shows none of them. Other Apex models
go through OpenRGB.

Two things run on their own timers alongside the frame loop, both because a
device can stop responding without anything reporting an error:

  * Direct mode is checked every few seconds and re-asserted if something has
    moved a device out of it. Vendor software pulls devices back onto its own
    profile; OpenRGB keeps accepting colour writes afterwards and returns
    success, so the device reads as healthy while sitting unlit. The check
    matters: UPDATEMODE is a real mode switch on the hardware, so re-sending it
    unconditionally is a visible blip every few seconds.
  * Missing devices are retried. Plugging something in, or starting OpenRGB
    late, no longer means restarting the app.

Each device samples its own rectangle of the screen (CFG["regions"]); edit those
visually with rgbsync_gui.py -> "Screen layout".

Capture runs on its own thread so device writes overlap with it rather than
queueing behind it.

Staying dark. The Fifine pair only show our colours while a stream of frames
keeps arriving; the moment it stops they fall back to their onboard effect. So
"off" has to be an active state, not the absence of writes: while paused
(locked, display asleep, or Stop pressed) the engine keeps streaming black.
Shutdown and sleep are caught by power.PowerWatcher and blacked out before
Windows carries on. What happens after the process is gone is down to the
hardware - see the README's "Dark when the PC is off".
"""
import time, sys, json, os, signal, atexit, shutil, threading, queue
from concurrent.futures import Future

from screen import CaptureThread, Sampler, _srgb_to_linear
from orgb import OpenRGBClient
from xg248q import XG248Q
from fifine import BM38, AM8Pro
from streamproc import ProcStreamer
from apex3tkl import Apex3TKL
from letterbox import Letterbox
import logbook
import session
import games
import gametest
import presentmon

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

GRID_C, GRID_R = 48, 27

# axis: "x" left-to-right gradient | "y" top-to-bottom | "avg" one flat colour
#       | "grid" 6x3 canvas (AM8 Pro ring)
DEFAULT_REGIONS = {
    "mobo":    {"x": 0.00, "y": 0.00, "w": 1.00, "h": 1.00, "axis": "avg", "reverse": False},
    "kbd":     {"x": 0.00, "y": 0.62, "w": 1.00, "h": 0.38, "axis": "x",   "reverse": False},
    "mouse":   {"x": 0.00, "y": 0.00, "w": 1.00, "h": 1.00, "axis": "avg", "reverse": False},
    "monitor": {"x": 0.00, "y": 0.00, "w": 1.00, "h": 1.00, "axis": "x",   "reverse": False},
    "bm38":    {"x": 0.00, "y": 0.00, "w": 1.00, "h": 0.45, "axis": "x",   "reverse": False},
    "am8":     {"x": 0.00, "y": 0.00, "w": 1.00, "h": 1.00, "axis": "grid", "reverse": False},
}

DEVICE_KEYS = ("mobo", "kbd", "mouse", "monitor", "bm38", "am8")

# Per-device look. link=True follows the master sliders; set it False to give
# a device its own saturation/gamma/brightness. gain is RGB white balance.
def _dev_defaults(gain=(1.0, 1.0, 1.0)):
    return {"link": True, "saturation": 1.45, "gamma": 0.85,
            "brightness": 1.00, "gain": list(gain)}


DEFAULT_DEVICE = {k: _dev_defaults() for k in DEVICE_KEYS}
DEFAULT_DEVICE["monitor"]["gain"] = [0.80, 1.00, 1.00]   # its white reads pink

DEFAULTS = {
    "fps":        30,          # no device takes colour faster than 30/s, and
                               # every extra frame is an extra screen capture
    "quality":    "vivid",     # "mean" | "linear" | "vivid" - see screen.Sampler
    "vividness":  4.0,
    "grid":       [48, 27],    # capture grid; costs ~nothing until regions get small
    "letterbox":  False,       # crop black bars in films (heuristic - see letterbox.py)
    "pause_on_lock": True,     # blackout while the session is locked
    "idle_timeout": 0,         # seconds of no input before blackout; 0 = never
    "smoothing":  0.35,
    "saturation": 1.45,
    "gamma":      0.85,
    "brightness": 1.00,
    "black_floor": 6,          # screen levels below this have no trustworthy hue
    "monitor_hz": 30,
    "orgb_hz": 30,             # cap on UPDATELEDS per second, per OpenRGB device.
                               # The HID drivers have always had one (StreamDevice
                               # .MAX_FPS); the SDK path did not, so "fps": 60 meant
                               # 60 writes/s at an Aura controller on SMBus. Drop to
                               # 15-20 if the motherboard still flickers.
    "mode_verify": True,       # check what mode a device is in before re-asserting
                               # Direct. UPDATEMODE is a real mode switch on the
                               # hardware, so an unconditional re-assert blips every
                               # device every mode_refresh_sec. False re-asserts
                               # blind, the way this used to.
    "mode_refresh_sec": 5,     # re-assert Direct mode this often; 0 = never.
                               # Vendor software (Synapse) steals devices back
                               # out of Direct and OpenRGB reports no error.
    "rescan_sec": 20,          # re-look for missing devices this often; 0 = never
    "kbd_brightness": 16,      # Apex 3 TKL master level, 0-16, when driven by HID
    "hue_correct": True,       # mix LED colours in linear light - see grade()
    "pause_on_display_off": True,  # blackout while Windows has the monitor off
    "dark_when_stopped": True, # Stop keeps streaming black instead of letting go;
                               # otherwise the mic and arm fall back to their own
                               # rainbow the moment the stream ends
    "capture":    "auto",      # "auto" / "dxgi" (Desktop Duplication, then WGC, then
                               # GDI) | "wgc" (Windows Graphics Capture first)
                               # | "gdi" (makes the whole screen stutter)
    "am8_light_off": True,     # switch the AM8 Pro's own lighting off whenever
                               # we let go (exit, shutdown, sleep), so it stays
                               # dark; back on when we take over. The BM38 has
                               # no such command.
    "close_to_background": True,  # GUI: closing the window hides it and holds
                               # the lights dark instead of exiting (the BM38
                               # arm can only be kept dark by a running app)
    "low_priority": True,      # run below normal priority so a game always wins
    "pause_in_games": True,    # an exclusive-fullscreen game with no rule in
                               # game_rules: release the screen capture entirely
                               # and hold the lights dark, so nothing at all is
                               # captured while it runs.
    "game_rules": {},          # exe name -> "wgc" | "dxgi" | "gdi" | "off", applied
                               # while that program is in front - see games.py
    "config_version": 4,
    "enabled": {k: (k != "mouse") for k in DEVICE_KEYS},
    "device":  json.loads(json.dumps(DEFAULT_DEVICE)),
    "regions": json.loads(json.dumps(DEFAULT_REGIONS)),
}

CFG = json.loads(json.dumps(DEFAULTS))

AM8_POSITIONS = [(0, 1), (0, 0), (0, 0), (2, 0), (5, 0), (5, 0),
                 (5, 1), (5, 2), (5, 2), (2, 2), (0, 2), (0, 2)]

ORGB_KEYS = ("mobo", "kbd", "mouse")
HID_KEYS = ("monitor", "bm38", "am8")


# Old saturation settings were compensating for LEDs being fed sRGB values, which
# washes mixed colours out. hue_correct fixes that at the source, so carried-over
# saturation would land roughly this much too strong - see _migrate().
HUE_CORRECT_SAT_FACTOR = 1.6


def _migrate(saved):
    """Bring a config written by an older version up to the current one.

    Runs after the saved values are loaded into CFG. The file on disk is copied
    to config.v<old>.json first, so nothing tuned by hand is lost.
    """
    ver = saved.get("config_version", 1)
    if ver >= DEFAULTS["config_version"]:
        return
    try:
        shutil.copyfile(CONFIG_PATH, CONFIG_PATH[:-len(".json")] + f".v{ver}.json")
    except OSError:
        pass
    if ver < 2:
        _migrate_v2(saved)
    if ver < 3:
        # Above 30 fps bought nothing - every device is capped at 30 or below
        # - and cost a screen capture per frame, which is what games feel.
        if CFG.get("fps", 30) > 30:
            CFG["fps"] = 30
    if ver < 4:
        # game_processes -> game_rules. It is no longer a CFG key, so
        # load_config left it out: read it from the saved file.
        old = {"pause_in_games": CFG.get("pause_in_games", True),
               "capture": CFG.get("capture", "auto"),
               "game_processes": saved.get("game_processes"),
               "game_rules": CFG.get("game_rules")}
        games.migrate_v4(old)
        CFG["game_rules"] = old["game_rules"]
    CFG["config_version"] = DEFAULTS["config_version"]
    print(f"config migrated to v{CFG['config_version']} "
          f"(previous saved as config.v{ver}.json)")


def _migrate_v2(saved):
    # The mouse slot was a DeathAdder V2; the Viper that replaced it has no RGB.
    CFG["enabled"]["mouse"] = False
    if "hue_correct" not in saved:
        CFG["hue_correct"] = True
        def tame(s):        # only ever reduce, never below neutral
            return s if s <= 1.0 else round(max(1.0, s / HUE_CORRECT_SAT_FACTOR), 3)
        CFG["saturation"] = tame(CFG["saturation"])
        for d in CFG["device"].values():
            if "saturation" in d:
                d["saturation"] = tame(d["saturation"])


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        # migrate pre-per-device configs: {"gain": {"orgb": [...], ...}}
        old_gain = saved.pop("gain", None)
        if isinstance(old_gain, dict):
            bucket = {"mobo": "orgb", "kbd": "orgb", "mouse": "orgb",
                      "monitor": "monitor", "bm38": "bm38", "am8": "am8"}
            for dk, bk in bucket.items():
                if bk in old_gain:
                    CFG["device"][dk]["gain"] = list(old_gain[bk])
        for k, v in saved.items():
            if k in ("regions", "device") and isinstance(v, dict):
                for dk, dv in v.items():
                    if dk in CFG[k] and isinstance(dv, dict):
                        CFG[k][dk].update(dv)
            elif isinstance(v, dict) and isinstance(CFG.get(k), dict):
                CFG[k].update(v)
            elif k in CFG:
                CFG[k] = v
        _migrate(saved)
    except FileNotFoundError:
        pass
    except Exception as e:
        print("config load failed:", e)
    return CFG


def save_config():
    """Write via a temp file and an atomic rename, so a crash or power cut
    mid-write can never leave a half-written config.json behind (which would
    load as nothing and silently reset every setting)."""
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def reset_regions():
    CFG["regions"] = json.loads(json.dumps(DEFAULT_REGIONS))


def reset_tuning():
    CFG["device"] = json.loads(json.dumps(DEFAULT_DEVICE))


def settings_for(key):
    """(saturation, gamma, brightness, gain) for a device, master or its own."""
    d = CFG["device"].get(key) or _dev_defaults()
    if d.get("link", True):
        return CFG["saturation"], CFG["gamma"], CFG["brightness"], d.get("gain", [1, 1, 1])
    return (d.get("saturation", CFG["saturation"]),
            d.get("gamma", CFG["gamma"]),
            d.get("brightness", CFG["brightness"]),
            d.get("gain", [1, 1, 1]))


def grade(c, key):
    """Colour grading for one LED, in floats.

    Quantisation is deliberately not done here - see Smoother. After the gamma
    curve a dark screen only reaches output levels 0-2, so each channel is
    effectively one bit and the discarded fraction is the whole difference
    between a neutral dark grey and a saturated corner: (8,7,9) on screen is a
    dark blue-grey, but rounded here it leaves as (1,0,1), magenta. Keep the
    fraction and let Smoother spend it.
    """
    r, g, b = c
    s, gm, br, gain = settings_for(key)

    # Near-black hue is capture noise, not content - a region averaging (3,2,2)
    # has no colour worth reproducing. Fade to grey below the floor so gamma
    # cannot amplify that noise into a visible tint.
    floor = CFG.get("black_floor", 0)
    mx = max(r, g, b)
    if floor > 0 and mx < floor:
        t = mx / float(floor)
        m = (r + g + b) / 3.0
        r, g, b = (m + (v - m) * t for v in (r, g, b))

    grey = (r + g + b) / 3.0
    sat = [max(0.0, min(255.0, grey + (v - grey) * s)) for v in (r, g, b)]
    if CFG.get("hue_correct", True):
        sat = hue_correct(sat)
    out = []
    for v, k in zip(sat, gain):
        v = 255.0 * (v / 255.0) ** gm
        out.append(max(0.0, min(255.0, v * br * k)))
    return tuple(out)


def hue_correct(c):
    """Give an LED the channel ratios the screen actually emits.

    Screen values are sRGB-encoded: 128 is ~22% of full light, not 50%. LED
    PWM is linear, so sending the byte straight through makes every mixed
    colour's weaker channels far too strong - orange drifts to yellow, teal to
    cyan, everything goes pastel - which is what the old high saturation
    settings were papering over, with the hue still wrong.

    Ratios come from linear light; the brightest channel keeps its sRGB level,
    so overall brightness (and dark scenes) are unchanged. Greys and pure
    primaries pass through untouched.
    """
    mx = max(c)
    if mx <= 0.0:
        return c
    lin = [_srgb_to_linear(v) for v in c]
    lmx = max(lin)
    if lmx <= 0.0:
        return c
    return [mx * v / lmx for v in lin]


def enhance(c, key):
    """grade() rounded to 8-bit, for callers that just want a plain colour."""
    return tuple(int(round(v)) for v in grade(c, key))


class Smoother:
    """Exponential smoothing kept in float, rounded on the way out.

    The state must not be rounded. Rounding inside the feedback loop is a
    permanent bias, not a rounding error: feed the old int() version a constant
    (9,8,7) and it settles on (8,7,6) and stays there forever.

    Output is rounded, not truncated, and deliberately NOT temporally dithered.
    Dithering does reproduce sub-LSB colour exactly on average, but it only ever
    engages at the bottom of the range - and down there one code is a ~50%
    brightness step, not a 1% one, so on a still image it reads as the LED
    blinking. Stability wins; rounding alone already kills the hue flip that
    truncation caused.
    """

    def __init__(self, n):
        self.n = n
        self.reset()

    def reset(self):
        """Drop smoothing state (used on blackout)."""
        self.prev = [(0.0, 0.0, 0.0)] * self.n
        self._settled = None        # (input, smoothing) that no longer moves
        self._out = []

    def __call__(self, colors):
        a = CFG["smoothing"]
        if self._settled is not None and self._settled[0] is colors \
                and self._settled[1] == a:
            return self._out
        if len(colors) != len(self.prev):
            self.n = len(colors)
            self.reset()
        prev = self.prev
        nxt, out = [], []
        for i, c in enumerate(colors):
            p = prev[i]
            s = (p[0] * a + c[0] * (1 - a),
                 p[1] * a + c[1] * (1 - a),
                 p[2] * a + c[2] * (1 - a))
            nxt.append(s)
            out.append(tuple(0 if v < 0 else (255 if v > 255 else int(round(v)))
                            for v in s))
        self._settled = (colors, a) if nxt == prev else None
        self.prev, self._out = nxt, out
        return out


def _fifine_stream(cls, name):
    """Stream a Fifine device from its own process (see streamproc for why).
    Opened here first so a missing device fails fast, without spawning a
    process on every rescan."""
    cls().close()
    return ProcStreamer(cls, name)


def set_low_priority(log=print):
    """BELOW_NORMAL for the whole process, so the scheduler always picks a
    game's threads first. A few ms late on an LED is invisible; a few ms late
    on a game frame is a stutter."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        if k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000):   # BELOW_NORMAL
            log("priority: below normal")
    except Exception:
        pass


class Engine:
    MAX_FAULTS = 5          # consecutive write failures before a device is dropped
    ORGB_REFRESH_SEC = 2.0  # re-send an unchanged frame to an SDK device this often

    def __init__(self, log=print):
        self.log = log
        self.running = False
        self.fps_actual = 0.0
        self.worst_ms = 0.0
        self.preview = {}
        self.found = {}
        self.faults = {}
        self.dead = set()
        self.last_raw = None
        self.paused = False
        self.pause_reason = ""
        self._last_session_check = 0.0
        self._session_reason = ""
        # per-game capture (games.py): the method in force this second, the
        # program in front, and what was recently in front for the Games window
        self.method = CFG.get("capture", "auto")
        self.fg_exe = ""
        self.recent = games.RecentPrograms()
        self._rule_note = None
        self._bad_rules = None
        self.test = None            # gametest.TestRun while/after a capture test
        self._test_pm = ("", "")    # (PresentMon path, version) of that test
        self._test_logged = None
        # pause reasons pushed in from outside the frame loop: "shutdown",
        # "suspend", "display off" (power.PowerWatcher) and "stopped" (hold())
        self._ext = set()
        self._ext_lock = threading.Lock()
        self._need_dark = False
        self._dark_ack = threading.Event()
        self._thread = None
        self._calls = queue.SimpleQueue()   # see call()

        grid = CFG.get("grid") or [GRID_C, GRID_R]
        self.C, self.R = int(grid[0]), int(grid[1])
        self.grab = Sampler(self.C, self.R, CFG.get("quality", "vivid"),
                            CFG.get("vividness", 4.0))
        self.letterbox = Letterbox(self.C, self.R)
        self.content = (0, 0, self.C, self.R)
        if CFG.get("low_priority", True):
            set_low_priority(self.log)
        self.cpu_pct = 0.0
        self.cap = CaptureThread(self.C, self.R, max_fps=CFG["fps"],
                                 backend=CFG.get("capture", "auto"), log=self.log)
        self.cap.start()
        if not self.cap.wait_ready(3.0):
            self.log("WARNING: no screen frame yet")
        else:
            w, h = self.cap.screen_size
            self.log(f"capture : {w}x{h} -> {self.C}x{self.R} "
                     f"({CFG.get('quality', 'vivid')})")

        # OpenRGB is optional: the monitor, the keyboard and both Fifine devices
        # are driven over raw HID and work fine without it.
        self.orgb = None
        self.mobo = self.kbd = self.mouse = None
        self.kbd_hid = None
        self._connect_orgb(first=True)
        self._discover_kbd_hid()        # before OpenRGB: ours wins, see there
        self._discover_orgb()

        self.monitor = self._try("monitor", "XG248Q backlight (3)", XG248Q)
        # 0x000C is correct despite the strings: the BM38 exposes iface 1 on
        # usage_page 0x000C reporting product 'IAP' and iface 0 on 0x00FF
        # reporting 'LED'. The LEDs answer on the 'IAP' one - verified on
        # hardware. Do not "fix" this to 0x00FF.
        self.bm38 = self._try("bm38", "Fifine BM38 arm (48)",
                              lambda: _fifine_stream(BM38, "bm38"))
        self.am8 = self._try("am8", "Fifine AM8 Pro (12)",
                             lambda: _fifine_stream(AM8Pro, "am8"))
        self._am8_light(True)

        self.counts = {
            "mobo": self.mobo.led_count if self.mobo else 4,
            "kbd": self.kbd.led_count if self.kbd else Apex3TKL.LEDS,
            "mouse": self.mouse.led_count if self.mouse else 2,
            "monitor": 3, "bm38": 48, "am8": 12,
        }
        self.sm = {k: Smoother(n) for k, n in self.counts.items()}
        self._graded = {}           # key -> (frame, settings, colours), see _colors
        self._orgb_last = {k: None for k in ORGB_KEYS}   # last frame we sent
        self._orgb_sent = {k: 0.0 for k in ORGB_KEYS}    # when we sent it
        self._last_mon = 0.0
        self._last_mode_refresh = time.time()
        self._last_rescan = time.time()
        missing = self.missing()
        if missing:
            self.log(f"missing : {', '.join(missing)} - retrying every "
                     f"{CFG.get('rescan_sec', 20)}s")
        atexit.register(self._atexit)

        self.power = None
        try:
            import power
            self.power = power.PowerWatcher(self.on_power, log=self.log)
            self.power.start()
            self.power.wait_ready()
        except Exception as e:
            self.log(f"power   : no shutdown/sleep notifications ({e})")

    def call(self, fn):
        """Run fn on the engine thread; -> concurrent.futures.Future.

        Device handles and the OpenRGB socket belong to the frame loop. The
        GUI's Rescan and device checkboxes used to act on them from other
        threads while the loop was mid-write - two writers on one OpenRGB
        socket can interleave packets and desync the protocol. Queued here,
        they run between frames instead. Runs immediately when no loop is
        running.
        """
        fut = Future()
        loop = self._thread
        if (not self.running or loop is None or not loop.is_alive()
                or loop is threading.current_thread()):
            self._run_call(fn, fut)
        else:
            self._calls.put((fn, fut))
        return fut

    @staticmethod
    def _run_call(fn, fut):
        try:
            fut.set_result(fn())
        except Exception as e:
            fut.set_exception(e)

    def _run_calls(self):
        while True:
            try:
                fn, fut = self._calls.get_nowait()
            except queue.Empty:
                return
            self._run_call(fn, fut)

    def _am8_light(self, on):
        """The mic's own lighting switch (see AM8Pro.set_light). Engine thread only."""
        if not (self.am8 and CFG.get("am8_light_off", True) and self.on("am8")):
            return
        try:
            self.am8.set_light(on)
        except Exception as e:
            self.log(f"am8: lighting switch failed: {type(e).__name__}: {e}")

    def missing(self):
        """Enabled devices we have not found. A disabled one is not 'missing'."""
        return [k for k in DEVICE_KEYS
                if CFG["enabled"].get(k, True) and not self.found.get(k)]

    # -------------------------------------------------------- staying dark --
    def on_power(self, event):
        """PowerWatcher callback (its own thread). Blocks until we are dark."""
        if event == "shutdown":
            self.log("power   : Windows is shutting down - lights off")
            self._request_dark("shutdown")
        elif event == "shutdown_cancelled":
            self.log("power   : shutdown cancelled")
            self._release("shutdown")
        elif event == "suspend":
            self.log("power   : going to sleep - lights off")
            self._request_dark("suspend")
        elif event == "resume":
            self._release("suspend")
        elif event == "display_off":
            if CFG.get("pause_on_display_off", True):
                self._request_dark("display off", wait=False)
        elif event == "display_on":
            self._release("display off")

    def hold(self, on=True):
        """Stop syncing but keep every device dark (the GUI's Stop button).

        Letting go is not the same as off: the Fifine mic and arm fall back to
        their onboard rainbow as soon as frames stop arriving. Held, the loop
        keeps streaming black at them until resumed or closed.
        """
        if on:
            self._request_dark("stopped", wait=False)
        else:
            self._release("stopped")

    @property
    def held(self):
        return "stopped" in self._ext

    def _request_dark(self, reason, wait=True, timeout=3.0):
        with self._ext_lock:
            self._ext.add(reason)
            self._need_dark = True
            self._dark_ack.clear()
        if not wait:
            return
        loop = self._thread
        if self.running and loop is not None and loop.is_alive() \
                and loop is not threading.current_thread():
            # the frame loop owns the device handles; let it do the blackout
            if self._dark_ack.wait(timeout):
                return
        try:
            self.blackout()
        except Exception:
            pass

    def _release(self, reason):
        with self._ext_lock:
            self._ext.discard(reason)

    def _take_dark_request(self):
        """-> (outside reason or "", blackout requested), clearing the request.

        One step under the lock: read separately, a shutdown arriving between
        the two was marked as handled without anyone having seen it."""
        with self._ext_lock:
            need, self._need_dark = self._need_dark, False
            for r in ("shutdown", "suspend", "stopped", "display off"):
                if r in self._ext:
                    return r, need
        return "", need

    def _ack_dark(self):
        """Tell _request_dark we are dark - unless a new request just came in."""
        with self._ext_lock:
            if not self._need_dark:
                self._dark_ack.set()

    def keep_dark(self):
        """One keep-alive frame of black for everything we drive.

        The HID drivers skip identical frames on their own (and the Fifine pair
        are never skipped, which is the point); the SDK devices go through the
        same rate limit and periodic re-send as a normal frame.
        """
        for key in ORGB_KEYS:
            d = self.dev(key)
            if d and self.orgb and self.on(key):
                self._guard(key, lambda d=d, k=key:
                            self._push_orgb(k, d, [(0, 0, 0)] * d.led_count))
        if self.kbd_hid and self.kbd is None and self.on("kbd"):
            self._guard("kbd", lambda: self.kbd_hid.set_colors(
                [(0, 0, 0)] * Apex3TKL.LEDS))
        for key in HID_KEYS:
            d = self.dev(key)
            if d and self.on(key):
                self._guard(key, lambda d=d, k=key: d.set_colors(
                    [(0, 0, 0)] * self.counts[k]))

    # ------------------------------------------------------------ discovery --
    def _connect_orgb(self, first=False):
        """Open the OpenRGB SDK socket. Returns True if we have one."""
        if self.orgb:
            return True
        try:
            self.orgb = OpenRGBClient(name="rgb-screen-sync")
            if not first:
                self.log("OpenRGB : connected")
            return True
        except Exception as e:
            if first:
                self.log(f"OpenRGB : not available ({e})")
                self.log("OpenRGB : motherboard/mouse will be skipped")
            return False

    # Several plausible names per device: OpenRGB renames controllers between
    # releases, and a rename should degrade to "keeps working", not "not found".
    ORGB_NAMES = {
        "mobo":  [("ASUS", "B760"), ("TUF", "B760"), ("B760",)],
        "kbd":   [("Apex 3",), ("Apex",)],
        "mouse": [("Deathadder",), ("Death Adder",)],
    }

    def _find_orgb(self, key):
        for pattern in self.ORGB_NAMES[key]:
            d = self.orgb.find(*pattern)
            if d:
                return d
        return None

    def _discover_orgb(self):
        """(Re)bind the OpenRGB-backed devices and put them in Direct mode."""
        if not self.orgb:
            for key in ORGB_KEYS:
                self.found.setdefault(key, None)
            return
        for key in ORGB_KEYS:
            if getattr(self, key) is not None:
                continue
            if key == "kbd" and self.kbd_hid is not None:
                continue        # already ours over HID; two writers = flicker
            if not CFG["enabled"].get(key, True):
                # don't put a device we were told to leave alone into Direct
                self.found.setdefault(key, None)
                continue
            d = self._find_orgb(key)
            if key == "kbd" and d and "apex 3 tkl" in d.name.lower():
                d = None        # only we drive this one: OpenRGB lists it even
                                # when it is unplugged (see _discover_kbd_hid)
            setattr(self, key, d)
            if d:
                mode = self.orgb.set_direct(d)
                self.found[key] = f"{d.name} ({d.led_count} LEDs)"
                self.dead.discard(key)
                self.faults[key] = 0
                self.log(f"OpenRGB : {self.found[key]} -> {mode}")
            else:
                self.found[key] = None

    def _discover_kbd_hid(self):
        """Talk to the Apex 3 TKL ourselves, whether or not OpenRGB lists it.

        OpenRGB used to be preferred. As a LocalSystem service it detects once
        at boot, so after the keyboard reconnects its handle is dead - and it
        still lists the keyboard and accepts colours without an error, so there
        is nothing to notice and fall back on. On our own handle the write
        fails, and rescan reopens it.
        """
        if self.kbd is not None or self.kbd_hid is not None:
            return
        try:
            self.kbd_hid = Apex3TKL(brightness=CFG.get("kbd_brightness", 16))
            self.found["kbd"] = f"Apex 3 TKL, direct HID ({Apex3TKL.LEDS} zones)"
            self.dead.discard("kbd")
            self.faults["kbd"] = 0
            self.log(f"HID     : {self.found['kbd']}")
        except Exception as e:
            self.found["kbd"] = None
            self.log(f"HID     : Apex 3 TKL unavailable ({e})")

    def rescan(self):
        """Retry everything that is missing. Safe to call at any time."""
        self._last_rescan = time.time()
        before = {k: bool(self.found.get(k)) for k in DEVICE_KEYS}
        for key in list(self.dead):
            self.dead.discard(key)
            self.faults[key] = 0
        if not self.orgb:
            self._connect_orgb()
        self._discover_kbd_hid()
        self._discover_orgb()
        if self.monitor is None:
            self.monitor = self._try("monitor", "XG248Q backlight (3)", XG248Q)
        if self.bm38 is None:
            self.bm38 = self._try("bm38", "Fifine BM38 arm (48)",
                              lambda: _fifine_stream(BM38, "bm38"))
        if self.am8 is None:
            self.am8 = self._try("am8", "Fifine AM8 Pro (12)",
                             lambda: _fifine_stream(AM8Pro, "am8"))
            self._am8_light(True)
        gained = [k for k in DEVICE_KEYS if self.found.get(k) and not before[k]]
        for k in gained:
            n = self._count_for(k)
            if self.counts.get(k) != n:
                self.counts[k] = n
                self.sm[k] = Smoother(n)
        if gained:
            self.log(f"rescan  : picked up {', '.join(gained)}")
        return gained

    def _count_for(self, key):
        d = getattr(self, key, None)
        if key in ORGB_KEYS and d is not None:
            return d.led_count
        return self.counts.get(key, 1)

    def _refresh_modes(self):
        """Put back into Direct anything that has been moved out of it.

        Vendor software - Razer Synapse in particular - quietly pulls a device
        back out of Direct and onto its own profile. Nothing surfaces: OpenRGB
        keeps accepting UPDATELEDS over the socket and returns no error, so the
        device still reads as present and enabled while sitting there unlit.
        That is why stopping and starting the app "fixes" it - a fresh Engine
        re-sends the mode.

        This used to re-send the mode unconditionally on that timer. UPDATEMODE
        is a real mode switch on the hardware, not a no-op when the device is
        already in Direct: the controller reloads the mode and shows its own
        default until the next colour frame lands. On a timer that is a
        guaranteed blip on every device every few seconds - on a static screen
        as much as a moving one. Ask what mode it is in first, and only pay for
        the switch when the answer is wrong.
        """
        every = CFG.get("mode_refresh_sec", 5)
        if not every:
            return
        if time.time() - self._last_mode_refresh < every:
            return
        self._last_mode_refresh = time.time()
        if self.orgb:
            self._repair_modes()
        # the keyboard's own brightness is moved by Fn+F11/F12, so re-assert it
        if self.kbd_hid and self.kbd is None and self.on("kbd"):
            try:
                self.kbd_hid.brightness = None
                self.kbd_hid.set_brightness(CFG.get("kbd_brightness", 16))
            except Exception:
                pass

    def _repair_modes(self):
        """One readback for every SDK device; re-assert Direct on the strays."""
        live = [(k, self.dev(k)) for k in ORGB_KEYS if self.dev(k) and self.on(k)]
        if not live:
            return
        verify = CFG.get("mode_verify", True)
        if verify:
            try:
                self.orgb.sync_active_modes([d for _k, d in live])
            except Exception as e:
                # readback is the cheap path, not the safe one: if it fails, do
                # what this did before and re-assert blind
                self.log(f"mode readback failed ({type(e).__name__}: {e}) "
                         f"- re-asserting blind")
                verify = False
        for key, d in live:
            if verify and d.active_mode == d.direct_mode_index():
                continue
            was = d.active_mode_name()
            try:
                mode = self.orgb.set_direct(d)
            except Exception as e:
                self.log(f"{key}: mode refresh failed: {type(e).__name__}: {e}")
                continue
            d.active_mode = d.direct_mode_index()
            if verify:
                self.log(f"{key}: found in {was} - back to {mode}")
            # the switch leaves the controller showing the mode's own default
            # until a colour frame arrives; send the last one now rather than
            # waiting out the rest of the tick
            last = self._orgb_last.get(key)
            if last:
                try:
                    self.orgb.update_leds(d, last)
                    self._orgb_sent[key] = time.time()
                except Exception:
                    pass

    def _atexit(self):
        try:
            self.blackout()
        except Exception:
            pass

    def _try(self, key, label, ctor):
        try:
            d = ctor()
            self.found[key] = label
            self.log(f"HID     : {label}")
            return d
        except Exception as e:
            self.found[key] = None
            self.log(f"HID     : {label} unavailable ({e})")
            return None

    def on(self, key):
        return CFG["enabled"].get(key, True) and key not in self.dead

    def dev(self, key):
        return getattr(self, key, None)

    # ------------------------------------------------------------ sampling --
    def sample(self, raw, key, n):
        reg = CFG["regions"].get(key, DEFAULT_REGIONS[key])
        cx0, cy0, cx1, cy1 = self.content       # real picture, bars excluded
        cw, ch = cx1 - cx0, cy1 - cy0
        gx0 = cx0 + reg["x"] * cw
        gy0 = cy0 + reg["y"] * ch
        gw = max(1e-6, reg["w"]) * cw
        gh = max(1e-6, reg["h"]) * ch
        axis = reg.get("axis", "x")

        if axis == "avg":
            out = [self.grab.region(raw, gx0, gy0, gx0 + gw, gy0 + gh)] * n
        elif axis == "grid":
            cell = [[self.grab.region(raw,
                                      gx0 + x * gw / 6, gy0 + y * gh / 3,
                                      gx0 + (x + 1) * gw / 6, gy0 + (y + 1) * gh / 3)
                     for y in range(3)] for x in range(6)]
            out = [cell[x][y] for (x, y) in AM8_POSITIONS][:n]
            out += [out[-1]] * (n - len(out))
        elif axis == "y":
            out = [self.grab.region(raw, gx0, gy0 + i * gh / n,
                                    gx0 + gw, gy0 + (i + 1) * gh / n) for i in range(n)]
        else:
            out = [self.grab.region(raw, gx0 + i * gw / n, gy0,
                                    gx0 + (i + 1) * gw / n, gy0 + gh) for i in range(n)]

        if reg.get("reverse"):
            out = list(reversed(out))
        return out

    def _colors(self, raw, key):
        """This frame's colours for a device. Sampled and graded only when the
        screen or a setting they depend on changed; on a still screen just the
        smoothing runs, until that has settled too."""
        reg = CFG["regions"].get(key, DEFAULT_REGIONS[key])
        s, gm, br, gain = settings_for(key)
        uses = (self.content, self.counts[key], self.grab.mode, self.grab.vividness,
                tuple(reg.values()), s, gm, br, tuple(gain),
                CFG.get("black_floor", 0), CFG.get("hue_correct", True))
        was = self._graded.get(key)
        if was is None or was[0] != raw or was[1] != uses:
            seen = self.sample(raw, key, self.counts[key])
            graded = {c: grade(c, key) for c in set(seen)}      # neighbours often match
            was = self._graded[key] = (raw, uses, [graded[c] for c in seen])
        cols = self.sm[key](was[2])
        self.preview[key] = cols
        return cols

    def _push_orgb(self, key, dev, colors):
        """update_leds, rate-limited, skipping frames the device already holds.

        The HID drivers have done this since day one (hidlib.StreamDevice); the
        SDK path had no limit at all, so "fps": 60 meant 60 UPDATELEDS a second
        per device even on a still screen. The motherboard's Aura controller sits
        behind SMBus and the mouse is shared with Synapse; neither keeps up with
        that, and what comes out the other end is the random flicker.

        Direct mode holds the last frame, so unchanged frames are safe to drop -
        with the same periodic re-send the HID devices use, in case a write is
        ever lost.
        """
        now = time.time()
        hz = CFG.get("orgb_hz", 30)
        if hz and (now - self._orgb_sent[key]) < 1.0 / hz:
            return
        if (colors == self._orgb_last[key]
                and (now - self._orgb_sent[key]) < self.ORGB_REFRESH_SEC):
            return
        self._orgb_last[key] = list(colors)
        self._orgb_sent[key] = now
        self.orgb.update_leds(dev, colors)

    def _guard(self, key, fn):
        """Run one device's update; isolate it so a failure can't kill the loop."""
        try:
            fn()
            self.faults[key] = 0
        except Exception as e:
            self.faults[key] = self.faults.get(key, 0) + 1
            if self.faults[key] == 1:
                self.log(f"{key}: {type(e).__name__}: {e}")
            if self.faults[key] >= self.MAX_FAULTS:
                self.dead.add(key)
                self.found[key] = None
                self._drop(key)
                self.log(f"{key}: lost after {self.MAX_FAULTS} failures - "
                         f"reconnecting shortly")

    def _drop(self, key):
        """Let go of a device that stopped answering, so rescan reopens it.

        Five failures in a row almost always means a stale handle: unplugged,
        or the PC slept and USB re-enumerated. The old handle used to be kept,
        and rescan only opens slots that are empty - so the device never came
        back until the app was restarted.
        """
        if key == "kbd" and self.kbd_hid is not None:
            d, self.kbd_hid = self.kbd_hid, None     # our HID handle: close it
        elif key in ORGB_KEYS:
            setattr(self, key, None)                 # SDK device: _discover_orgb rebinds
            d = None
        else:
            d = getattr(self, key, None)
            setattr(self, key, None)
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
        # retry in ~2s rather than waiting out the whole rescan interval
        self._last_rescan = time.time() - CFG.get("rescan_sec", 20) + 2

    def frame(self):
        raw = self.cap.latest()
        if raw is None:
            time.sleep(0.01)
            return
        self.last_raw = raw

        if CFG.get("letterbox"):
            was = self.letterbox.active
            self.content = self.letterbox.update(raw)
            if self.letterbox.active != was:
                self.log(f"letterbox: {self.letterbox.describe()}")
        elif self.letterbox.active or self.content != (0, 0, self.C, self.R):
            self.letterbox.reset()
            self.content = (0, 0, self.C, self.R)

        self.cap.max_fps = CFG["fps"]       # never grab frames nobody uses
        # the game rule's method, else the global one; no-op unless changed
        self.cap.set_backend(self.method if self.method in ("wgc", "dxgi", "gdi")
                             else CFG.get("capture", "auto"))
        self.grab.mode = CFG.get("quality", "vivid")
        self.grab.vividness = CFG.get("vividness", 4.0)
        self.grab.prepare(raw)

        for key in ORGB_KEYS:
            d = self.dev(key)
            if d and self.on(key):
                self._guard(key, lambda d=d, k=key: self._push_orgb(k, d, self._colors(raw, k)))

        if self.kbd_hid and self.kbd is None and self.on("kbd"):
            self._guard("kbd", lambda: self.kbd_hid.set_colors(self._colors(raw, "kbd")))

        if self.monitor and self.on("monitor") and \
                (time.time() - self._last_mon) > 1.0 / max(1, CFG["monitor_hz"]):
            self._guard("monitor", lambda: self.monitor.set_colors(self._colors(raw, "monitor")))
            self._last_mon = time.time()

        for key in ("bm38", "am8"):
            d = self.dev(key)
            if d and self.on(key):
                self._guard(key, lambda d=d, k=key: d.set_colors(self._colors(raw, k)))

    def run(self):
        self.running = True
        self._thread = threading.current_thread()
        n, t0, worst = 0, time.perf_counter(), 0.0
        cpu_t, cpu_c = time.perf_counter(), time.process_time()
        while self.running:
            t = time.perf_counter()
            self._run_calls()
            if self._check_session():
                # Paused is not idle: the Fifine pair need a steady stream of
                # black or they light back up with their own effect.
                try:
                    self.keep_dark()
                except Exception as e:
                    self.log(f"keep-dark error: {type(e).__name__}: {e}")
                self._ack_dark()
                time.sleep(0.05)
                continue
            try:
                self.frame()
                self._refresh_modes()
                self._maybe_rescan()
            except Exception as e:
                self.log(f"frame error: {type(e).__name__}: {e}")
                if not self._reconnect():
                    break
            dt = time.perf_counter() - t
            worst = max(worst, dt)
            n += 1
            if n % 15 == 0:
                el = time.perf_counter() - t0
                self.fps_actual = n / el if el else 0.0
                self.worst_ms = worst * 1000
                # whole process, every thread: % of one CPU core
                now_t, now_c = time.perf_counter(), time.process_time()
                if now_t - cpu_t > 0.5:
                    self.cpu_pct = 100.0 * (now_c - cpu_c) / (now_t - cpu_t)
                    cpu_t, cpu_c = now_t, now_c
                if n >= 300:
                    n, t0, worst = 0, time.perf_counter(), 0.0
                    self._log_stalls()
            time.sleep(max(0.0, 1.0 / max(1, CFG["fps"]) - dt))
        self.running = False
        self.cancel_test("stopped")
        self._run_calls()                    # nothing queued may be left hanging
        self.blackout()

    STALL_LOG_SEC = 0.25    # a Fifine stream gap this long gets a log line

    def _log_stalls(self):
        """Log any pause in the Fifine streams. Without frames they fall back
        to their own colours for a moment, which looks like a crash; this
        says how long the gap was and whether the USB write itself blocked
        (slow send) or the stream thread was not scheduled (gap only)."""
        for key in ("bm38", "am8"):
            d = getattr(self, key, None)
            take = getattr(d, "take_stall", None) if d is not None else None
            if take is None:
                continue
            gap, slow = take()
            if gap >= self.STALL_LOG_SEC:
                self.log(f"{key}: stream paused {gap * 1000:.0f} ms "
                         f"(slowest send {slow * 1000:.0f} ms, "
                         f"capture {self.cap.backend}, cpu {self.cpu_pct:.0f}%)")

    def _maybe_rescan(self):
        every = CFG.get("rescan_sec", 20)
        if not every:
            return
        if time.time() - self._last_rescan < every:
            return
        if not self.missing():
            self._last_rescan = time.time()
            return
        self.rescan()

    def blackout_key(self, key):
        """Turn one device off without the caller knowing how it is driven."""
        if key in ORGB_KEYS and self.dev(key) and self.orgb:
            d = self.dev(key)
            self.orgb.update_leds(d, [(0, 0, 0)] * d.led_count)
        elif key == "kbd" and self.kbd_hid:
            self.kbd_hid.fill(0, 0, 0)
        else:
            d = self.dev(key)
            if d:
                d.fill(0, 0, 0)
        if key in ORGB_KEYS:
            self._orgb_last[key] = None      # don't skip the first frame back
        sm = self.sm.get(key)
        if sm:
            sm.reset()

    def _reconnect(self):
        """OpenRGB restarted or went away - try to pick it back up."""
        if self.orgb is None:
            return True                      # nothing to reconnect to; HID keeps running
        self.log("reconnecting to OpenRGB...")
        self.orgb = None
        self.mobo = self.mouse = None
        if self.kbd_hid is None:
            self.kbd = None
        for attempt in range(3):
            time.sleep(1.0)
            try:
                if not self._connect_orgb():
                    continue
                self._discover_orgb()
                self.log("reconnected")
                return True
            except Exception:
                self.orgb = None
                continue
        # Losing OpenRGB is not fatal any more: the monitor, the keyboard and
        # both Fifine devices are ours directly, so keep those running.
        if self.kbd_hid or self.monitor or self.bm38 or self.am8:
            self.log("reconnect failed - continuing on direct-HID devices only")
            for key in ORGB_KEYS:
                if getattr(self, key) is None and not (key == "kbd" and self.kbd_hid):
                    self.found[key] = None
            return True
        self.log("reconnect failed - stopping")
        return False

    def _poll_session(self):
        """'game' / 'test' / 'locked' / 'idle' / '' from the Windows session,
        per the settings. Also settles the capture method for this second."""
        if self._resolve_method() == "off":
            return "test" if self._test_method() else "game"
        if not CFG.get("pause_on_lock", True) and not CFG.get("idle_timeout", 0):
            return ""
        try:
            pause, reason = session.should_pause(CFG.get("idle_timeout", 0))
        except Exception:
            return ""
        if pause and reason == "locked" and not CFG.get("pause_on_lock", True):
            # should_pause reports "locked" first; idle may still apply
            idle = CFG.get("idle_timeout", 0)
            try:
                return "idle" if idle and session.idle_seconds() >= idle else ""
            except Exception:
                return ""
        return reason if pause else ""

    TEST_RESULTS = os.path.join(logbook.LOG_DIR, "game_tests.json")

    def _test_method(self):
        """The method a running capture test wants now, or None."""
        return self.test.method if self.test else None

    def start_test(self, exe):
        """Begin a Test methods run for `exe`. -> "" or why it can't start."""
        exe = (exe or "").strip().lower()
        if not exe:
            return "pick a game first"
        if self.test and self.test.active:
            return f"a test for {self.test.exe} is already running"
        pm = presentmon.find_presentmon(CFG.get("presentmon_path", ""))
        if not pm:
            if CFG.get("presentmon_path"):
                self.log(f"test    : presentmon_path not found: {CFG['presentmon_path']}")
            return "PresentMon not found"
        try:
            self.test = gametest.TestRun(exe, presentmon.PresentMonRun(pm[0], exe))
        except Exception as e:
            return f"PresentMon did not start: {type(e).__name__}: {e}"
        self._test_pm, self._test_logged = pm, None
        self.log(f"test    : {exe} - PresentMon {pm[1] or '?'}, waiting for the game")
        return ""

    def cancel_test(self, why=""):
        if self.test and self.test.active:
            self.test.cancel()
            self.log(f"test    : {self.test.exe} cancelled" + (f" ({why})" if why else ""))

    def _tick_test(self, fg):
        t = self.test
        was = t.active
        t.tick(fg)
        if t.state == "running" and self._test_logged != t.step:
            self._test_logged = t.step
            self.log(t.status)
        if not was or t.active:
            return
        if t.state == "failed":
            self.log(f"test    : {t.message}")
            return
        if t.state != "done":
            return
        res = t.results()
        try:
            gametest.save_result(self.TEST_RESULTS, t.exe, self._test_pm[1], res,
                                 time.strftime("%Y-%m-%d %H:%M"))
        except OSError as e:
            self.log(f"test    : could not save results: {e}")
        for m, r in res.items():
            self.log(f"test    : {t.exe} {m:4}: avg {r['avg']:.0f}  1% {r['low1']:.0f}  "
                     f"0.1% {r['low01']:.0f}  stutter {r['stutters_per_min']:.1f}/min  "
                     f"direct {r['direct_pct']:.0f}%" + ("" if r["enough"] else "  (not enough data)"))
        best = gametest.best_method(res)
        self.log(f"test    : {t.exe} done" + (f" - best: {best}" if best else ""))

    def _resolve_method(self):
        """Pick this second's capture method from the program in front."""
        try:
            import gamedetect
            fg = gamedetect.foreground_exe()
            full = CFG.get("pause_in_games", True) and gamedetect.d3d_fullscreen()
        except Exception:
            fg, full = "", False
        self.fg_exe = fg
        self.recent.saw(fg, time.time())
        if self.test:
            try:
                self._tick_test(fg)
            except Exception as e:
                self.log(f"test    : error: {type(e).__name__}: {e}")
                self.cancel_test("error")
        raw = CFG.get("game_rules") or {}
        rules = games.clean_rules(raw)
        bad = sorted(k for k in raw if str(k).lower() not in rules)
        if bad and bad != self._bad_rules:
            self.log(f"game    : ignoring rules with an unknown method: {', '.join(bad)}")
        self._bad_rules = bad
        method = games.resolve_method(fg, rules, full, CFG.get("pause_in_games", True),
                                      CFG.get("capture", "auto"), self._test_method())
        note = (fg, method) if fg in rules else None
        if note != self._rule_note:
            if note:
                self.log(f"game    : {fg} in front - capture {method}")
            elif self._rule_note:
                self.log(f"game    : {self._rule_note[0]} left - capture {method}")
            self._rule_note = note
        self.method = method
        return method

    def _check_session(self):
        """Blackout while locked, idle, asleep, shutting down or held.

        Returns True if we should skip this frame."""
        now = time.time()
        if now - self._last_session_check >= 1.0:
            self._last_session_check = now
            self._session_reason = self._poll_session()
        ext, need_dark = self._take_dark_request()
        reason = ext or self._session_reason
        pause = bool(reason)
        if self.test and self.test.active and gametest.should_cancel(reason):
            self.cancel_test(reason)

        if pause and (not self.paused or need_dark):
            if not self.paused or reason != self.pause_reason:
                self.log(f"paused ({reason}) - lights off")
            self.paused, self.pause_reason = True, reason
            self.cap.pause(True)            # nothing to sample; stop grabbing
            try: self.blackout()
            except Exception: pass
            if reason in ("shutdown", "suspend"):
                self._am8_light(False)      # we're about to stop streaming
        elif pause and reason != self.pause_reason:
            self.pause_reason = reason
        elif not pause and self.paused:
            self.paused, self.pause_reason = False, ""
            self.cap.pause(False)
            self._am8_light(True)
            self.log("resumed")
            if self.missing():
                # a device dropped while we were dark (the monitor sleeping) is
                # not back on USB yet: retry in ~2s, not now and then in 20
                self._last_rescan = time.time() - CFG.get("rescan_sec", 20) + 2
            self._last_mode_refresh = 0.0
            self._refresh_modes()
        return self.paused

    def stop(self):
        self.running = False

    def blackout(self):
        self.preview = {}
        for sm in getattr(self, "sm", {}).values():
            sm.reset()
        last = getattr(self, "_orgb_last", {})
        for k in last:                       # else the first frame back, if it
            last[k] = None                   # matches, is skipped as unchanged
        for key in ORGB_KEYS:
            d = self.dev(key)
            if d and self.orgb:
                try:
                    self.orgb.update_leds(d, [(0, 0, 0)] * d.led_count)
                except Exception:
                    pass
        time.sleep(0.08)
        if self.kbd_hid:
            try:
                self.kbd_hid.fill(0, 0, 0)
            except Exception:
                pass
        for key in HID_KEYS:
            d = self.dev(key)
            if d:
                try:
                    d.fill(0, 0, 0)
                except Exception:
                    pass

    def close(self):
        self.cancel_test("closing")         # never leave PresentMon running
        if self.power:
            self.power.stop()
        self.blackout()
        self._am8_light(False)
        self.cap.stop()
        if self.kbd_hid:
            try:
                self.kbd_hid.close()
            except Exception:
                pass
            self.kbd_hid = None
        for key in HID_KEYS:
            d = self.dev(key)
            if d:
                try:
                    d.close()
                except Exception:
                    pass
        if self.orgb:
            try:
                self.orgb.close()
            except Exception:
                pass


if __name__ == "__main__":
    load_config()
    logbook.session_header("cli")
    logbook.snapshot()
    print("device discovery:")
    eng = Engine(log=logbook.tee(print))
    signal.signal(signal.SIGINT, lambda *a: eng.stop())
    if "--once" in sys.argv:
        eng.frame()
        print("single frame pushed")
    else:
        print(f"\nrunning at {CFG['fps']} fps - Ctrl+C to stop\n")
        eng.run()
    eng.close()
    print("done.")
