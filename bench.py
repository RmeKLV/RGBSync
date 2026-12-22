"""Measure what RGB Sync costs the rest of the PC.

    python bench.py                 every capture method against no capture
    python bench.py --engine        ... and the full engine driving your devices
    python bench.py --seconds 20    longer phases, steadier numbers

Close the GUI first (two copies would fight over the devices) and leave the
desktop alone while it runs. A small window in the corner keeps the screen
changing. Every phase reports:

  screen Hz   how often Windows updated the screen, and the share of updates
              that came late. This is "my 240 Hz looks like 60": below the
              monitor's refresh rate means the whole desktop is stuttering.
  app cpu     CPU the app used, as % of ONE core (all its threads together)
  grab ms     work per screen capture, not counting the wait for a new frame
  latency     how late a normal-priority thread in ANOTHER process wakes from
              a 1 ms sleep, mean / 99th percentile / worst: a stand-in for a
              game's threads.

The first phase is the baseline with nothing running. For the effect inside one
of your games use Games... > Test methods in the app.

Results are also written to logs/bench-<time>.txt.
"""
import os, sys, time, threading, subprocess, statistics, argparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Both run in their own interpreter so they never queue behind our GIL.
# PROBE measures the OS scheduler, the way a game thread would experience it.
PROBE = r"""
import time, sys
end = time.perf_counter() + float(sys.argv[1])
late = []
while time.perf_counter() < end:
    t = time.perf_counter()
    time.sleep(0.001)
    late.append((time.perf_counter() - t - 0.001) * 1000)
late.sort()
n = len(late)
print(f"{sum(late)/n:.3f} {late[int(n*0.99)]:.3f} {late[-1]:.3f} {n}")
"""

# SCREEN times Windows' compositor: DwmFlush returns once per screen update.
# Its little window keeps something changing, so there is something to update.
SCREEN = r"""
import ctypes, sys, threading, time, tkinter as tk
secs = float(sys.argv[1])
dwm = ctypes.WinDLL("dwmapi")
gaps = []
def watch():
    dwm.DwmFlush()
    t = time.perf_counter()
    end = t + secs
    while t < end:
        dwm.DwmFlush()
        now = time.perf_counter()
        gaps.append(now - t)
        t = now
root = tk.Tk()
root.overrideredirect(True)
root.attributes("-topmost", True)
root.geometry(f"160x90+{root.winfo_screenwidth() - 180}+{root.winfo_screenheight() - 160}")
bar = tk.Frame(root, bg="#5b8cff")
root.configure(bg="#16181d")
th = threading.Thread(target=watch, daemon=True)
def move(i=0):
    if not th.is_alive() and i:
        root.destroy()
        return
    bar.place(x=i % 140, y=0, width=20, height=90)
    root.after(4, move, i + 1)
th.start()
move()
root.mainloop()
gaps.sort()
usual = gaps[len(gaps) // 2]
print(f"{len(gaps) / sum(gaps):.1f} {100 * sum(g > 1.5 * usual for g in gaps) / len(gaps):.2f}")
"""


def probe(seconds):
    """Start both probes in child processes; returns a 'collect' fn giving
    ((mean, p99, worst) latency, (screen updates a second, % late))."""
    ps = [subprocess.Popen([sys.executable, "-c", code, str(seconds)],
                           stdout=subprocess.PIPE, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
          for code in (PROBE, SCREEN)]

    def collect():
        lat, scr = ([float(v) for v in p.communicate(timeout=seconds + 15)[0].split()]
                    for p in ps)
        return tuple(lat[:3]), tuple(scr)
    return collect


def pct(vals, q):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(len(vals) * q))] if vals else 0.0


def phase_idle(seconds):
    collect = probe(seconds)
    c0, t0 = time.process_time(), time.perf_counter()
    time.sleep(seconds)
    cpu = 100 * (time.process_time() - c0) / (time.perf_counter() - t0)
    return {"cpu": cpu, "grab": None, "probes": collect()}


def phase_capture(seconds, fps, method):
    """The capture loop alone, as CaptureThread runs it, plus sampling."""
    import screen
    cols, rows = 48, 27
    g = screen.OPENERS[method](cols, rows, fps)
    sampler = screen.Sampler(cols, rows, "vivid", 4.0)
    grabs = []
    collect = probe(seconds)
    c0, t0 = time.process_time(), time.perf_counter()
    end = t0 + seconds
    try:
        while time.perf_counter() < end:
            t = time.perf_counter()
            raw = g.grab()
            grabs.append((time.perf_counter() - t - getattr(g, "waited", 0.0)) * 1000)
            sampler.prepare(raw)
            for i in range(48):                      # roughly one frame's regions
                sampler.region(raw, i, 20, i + 1, 27)
            time.sleep(max(0.0, 1.0 / fps - (time.perf_counter() - t)))
    finally:
        g.close()
    cpu = 100 * (time.process_time() - c0) / (time.perf_counter() - t0)
    return {"cpu": cpu, "grab": (statistics.mean(grabs), pct(grabs, 0.95)),
            "probes": collect(), "rate": len(grabs) / seconds}


def phase_engine(seconds):
    import ambient
    ambient.load_config()
    lines = []
    eng = ambient.Engine(log=lines.append)
    th = threading.Thread(target=eng.run, daemon=True)
    collect = probe(seconds)
    c0, t0 = time.process_time(), time.perf_counter()
    th.start()
    grabs = []
    end = t0 + seconds
    while time.perf_counter() < end:
        time.sleep(0.5)
        if eng.cap.grab_ms:
            grabs.append(eng.cap.grab_ms)
    cpu = 100 * (time.process_time() - c0) / (time.perf_counter() - t0)
    fps = eng.fps_actual
    eng.stop()
    th.join(3)
    eng.close()
    return {"cpu": cpu, "grab": (statistics.mean(grabs), pct(grabs, 0.95)) if grabs else None,
            "probes": collect(), "rate": fps, "backend": eng.cap.backend,
            "devices": [k for k, v in eng.found.items() if v]}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--engine", action="store_true",
                    help="also run the real engine against your devices")
    a = ap.parse_args()
    s = a.seconds

    from screen import GDI_MAX_FPS
    plan = [("no capture (baseline)", lambda: phase_idle(s)),
            ("Desktop Duplication 30/s", lambda: phase_capture(s, 30, "dxgi")),
            ("Desktop Duplication 60/s", lambda: phase_capture(s, 60, "dxgi")),
            ("Graphics Capture 30/s", lambda: phase_capture(s, 30, "wgc")),
            (f"GDI {GDI_MAX_FPS}/s (the app's limit)", lambda: phase_capture(s, GDI_MAX_FPS, "gdi")),
            ("GDI 30/s (old versions)", lambda: phase_capture(s, 30, "gdi"))]
    if a.engine:
        plan.append(("full engine, your config", lambda: phase_engine(s)))

    out = [f"RGB Sync benchmark  {time.strftime('%Y-%m-%d %H:%M:%S')}  "
           f"{s:.0f}s per phase", ""]
    head = (f"{'phase':28} {'rate':>5} {'screen Hz':>10} {'late':>6} {'app cpu':>8} "
            f"{'grab ms':>11} {'latency ms':>16}")
    out += [head, f"{'':28} {'/s':>5} {'':>10} {'':>6} {'% core':>8} {'mean/p95':>11} "
                  f"{'mean/p99/worst':>16}"]
    print("\n".join(out), flush=True)
    for name, fn in plan:
        try:
            r = fn()
        except Exception as e:
            line = f"{name:28} failed: {type(e).__name__}: {e}"
        else:
            rate = f"{r['rate']:.0f}" if r.get("rate") else "-"
            grab = f"{r['grab'][0]:.1f}/{r['grab'][1]:.1f}" if r["grab"] else "-"
            lat, (hz, late) = r["probes"]
            lat = "{:.2f}/{:.2f}/{:.1f}".format(*lat)
            line = (f"{name:28} {rate:>5} {hz:10.1f} {late:5.1f}% {r['cpu']:7.1f}% "
                    f"{grab:>11} {lat:>16}")
            if r.get("devices") is not None:
                line += (f"   capture: {r['backend']}   devices: "
                         + (", ".join(r["devices"]) or "none"))
        print(line, flush=True)
        out.append(line)

    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    path = os.path.join(HERE, "logs", time.strftime("bench-%Y%m%d-%H%M%S.txt"))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print(f"\nsaved to {path}")


if __name__ == "__main__":
    main()
