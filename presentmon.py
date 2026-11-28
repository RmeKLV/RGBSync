"""PresentMon: a game's real frame times, for the capture-method test.

PresentMon reads Windows' own present events (ETW). Nothing is injected into
the game, so it is safe with anti-cheat. It needs no admin for the user's own
processes when the account is in "Performance Log Users".

RGB Sync never downloads it: RivaTuner and AMD's software ship a copy, and
find_presentmon() looks for those.
"""
import math
import os
import re
import statistics
import subprocess
import threading

KNOWN_DIRS = (
    r"C:\Program Files (x86)\RivaTuner Statistics Server\Plugins\Client\PresentMonDataProvider",
    r"C:\Program Files\AMD\CNext\CNext",
)
APP_DIR = os.path.dirname(os.path.abspath(__file__))
SESSION = "RGBSyncTest"
RELEASES_URL = "https://github.com/GameTechDev/PresentMon/releases"

_VER = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def _version(name):
    m = _VER.search(name)
    if not m:
        return ()
    return tuple(int(x) for x in m.groups() if x is not None)


def _candidates(folder):
    """PresentMon console builds in `folder`. Skips RTSS's DataProvider
    wrapper and the DLSS4 variant."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    out = []
    for n in names:
        low = n.lower()
        if (low.startswith("presentmon") and low.endswith(".exe")
                and "dataprovider" not in low and "dlss4" not in low):
            out.append(os.path.join(folder, n))
    return out


def find_presentmon(config_path="", app_dir=APP_DIR, dirs=KNOWN_DIRS, use_path=True):
    """-> (exe path, version text) or None.

    Order: config path, then this app's folder, then the known install
    folders, then PATH. Within the first folder that has one, the newest 2.x
    (or later) wins over 1.x.
    """
    if config_path and os.path.isfile(config_path):
        return config_path, ".".join(map(str, _version(os.path.basename(config_path))))
    folders = [app_dir, *dirs]
    if use_path:
        folders += [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for folder in folders:
        found = _candidates(folder)
        if found:
            best = max(found, key=lambda p: (_version(os.path.basename(p)) >= (2,),
                                             _version(os.path.basename(p))))
            return best, ".".join(map(str, _version(os.path.basename(best))))
    return None


class CsvReader:
    """PresentMon's stdout CSV, one line at a time -> (app, ms, present mode).

    Columns are found by header name: 1.x and 2.x order them differently.
    """

    def __init__(self):
        self.cols = None

    def feed(self, line):
        parts = line.rstrip("\r\n").split(",")
        if self.cols is None:
            if "MsBetweenPresents" in parts and "Application" in parts:
                self.cols = (parts.index("Application"), parts.index("MsBetweenPresents"),
                             parts.index("PresentMode"))
            return None
        a, f, m = self.cols
        if len(parts) <= max(a, f, m):
            return None
        try:
            ms = float(parts[f])
        except ValueError:
            return None                     # "NA": not a complete frame
        if not ms > 0 or math.isinf(ms):
            return None
        return parts[a].lower(), ms, parts[m]


def _pct(sorted_ft, p):
    """Nearest-rank percentile of an ascending list."""
    rank = max(1, math.ceil(p / 100.0 * len(sorted_ft)))
    return sorted_ft[min(rank, len(sorted_ft)) - 1]


def metrics(frames):
    """frames: [(frame time ms, present mode)] -> the numbers the test shows.

    avg       frames / total time
    low1      1000 / 99th-percentile frame time    (the "1% low")
    low01     1000 / 99.9th-percentile frame time  (the "0.1% low")
    min/max   1000 / longest frame, 1000 / 0.1th-percentile frame time
              (the single shortest frame is noise)
    stutters  a frame over 2x the median of the 20 before it, and at least
              4 ms over it; reported per minute
    direct    % of frames on the hardware (independent flip) path - capture
              usually forces Windows to compose the game instead
    """
    ft = [f for f, _ in frames]
    n = len(ft)
    if n == 0:
        return {"frames": 0, "seconds": 0.0, "avg": 0.0, "low1": 0.0, "low01": 0.0,
                "min": 0.0, "max": 0.0, "stutters_per_min": 0.0, "direct_pct": 0.0,
                "enough": False}
    total = sum(ft)
    s = sorted(ft)
    stutters = 0
    for i in range(20, n):
        med = statistics.median(ft[i - 20:i])
        if ft[i] > 2 * med and ft[i] - med >= 4:
            stutters += 1
    direct = sum(1 for _, mode in frames if mode.startswith("Hardware"))
    return {
        "frames": n,
        "seconds": total / 1000.0,
        "avg": 1000.0 * n / total,
        "low1": 1000.0 / _pct(s, 99),
        "low01": 1000.0 / _pct(s, 99.9),
        "min": 1000.0 / s[-1],
        "max": 1000.0 / _pct(s, 0.1),
        "stutters_per_min": stutters / (total / 60000.0),
        "direct_pct": 100.0 * direct / n,
        "enough": n >= 200,
    }


class PresentMonRun:
    """One PresentMon process for one game's test, read on its own thread.
    `exe` is the game under test (kept for logs; filtering is the caller's).

    drain() hands over every row since the last call - all apps, so the
    test can name what PresentMon did see when the game itself shows nothing.
    """

    CREATE_NO_WINDOW = 0x08000000

    def __init__(self, path, exe):
        self.path, self.exe = path, exe
        self.proc = None
        self._rows = []
        self._err = []                  # last stderr lines, for exit_info
        self._code = None
        self._lock = threading.Lock()

    def start(self):
        self.proc = subprocess.Popen(
            # every app, not --process_name: the test filters for the game
            # itself, and when the game shows nothing it can name what did
            # present (a launcher, a differently named exe)
            [self.path, "--output_stdout",
             "--no_console_stats", "--stop_existing_session", "--session_name", SESSION],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            text=True, bufsize=1, creationflags=self.CREATE_NO_WINDOW)
        threading.Thread(target=self._read, daemon=True, name="presentmon").start()
        threading.Thread(target=self._read_err, daemon=True, name="presentmon-err").start()

    def _read_err(self):
        try:
            for line in self.proc.stderr:
                # skip the elevated-privilege warning it prints on every run
                # (a "warning:" line plus indented continuation lines)
                if not line.strip() or line[0].isspace() or line.startswith("warning:"):
                    continue
                self._err = (self._err + [line.strip()])[-3:]
        except (OSError, ValueError, AttributeError):
            pass

    @property
    def exit_info(self):
        """"exit code N: <last stderr lines>" once PresentMon has exited."""
        code = self._code if self.proc is None else self.proc.poll()
        if code is None:
            return ""
        return f"exit code {code}" + (f": {' '.join(self._err)}" if self._err else "")

    def _read(self):
        reader = CsvReader()
        try:
            for line in self.proc.stdout:
                row = reader.feed(line)
                if row:
                    with self._lock:
                        self._rows.append(row)
        except (OSError, ValueError):
            pass

    def drain(self):
        with self._lock:
            rows, self._rows = self._rows, []
        return rows

    @property
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        """Kill it, then end its ETW session: a killed PresentMon leaves the
        session running until something stops it."""
        p, self.proc = self.proc, None
        if p is None:
            return
        self._code = p.poll()
        try:
            p.terminate()
            p.wait(2)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            subprocess.run([self.path, "--terminate_existing_session", "--session_name", SESSION],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=5,
                           creationflags=self.CREATE_NO_WINDOW)
        except Exception:
            pass
