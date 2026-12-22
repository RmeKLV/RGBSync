"""Run a hidlib.Streamer in its own process.

Why a process and not just a high-priority thread: Python runs one thread at
a time (the GIL). The stream thread was time-critical, but to run any Python
after waking it must take the GIL from whichever of our other threads
(capture, engine, GUI) holds it - and those run below normal. With a game
holding every core they get no CPU, so they can't hand the GIL over, and the
"time-critical" thread waited behind them for 1-4 s. The Fifine pair then fell
back to their own effect (arm) or blinked off (mic) every time.
Measured under full above-normal load: 1285 ms worst gap in-process, 63 ms
(target 50) in a separate HIGH-priority process. The child uses next to no CPU:
a few small USB writes a second.

ProcStreamer has the Streamer surface the engine uses: set_colors, fill,
set_light, take_stall, close. The child keeps streaming the last colours it
got, so a starved engine only means stale colours, never a dark device.
"""
import multiprocessing
import threading

HIGH_PRIORITY_CLASS = 0x80
# Windows closes processes from high shutdown level to low; the default is
# 0x280. Below that, the child is still there when the app turns the lights
# off - it used to be gone already, so the mic's "stay dark" never arrived.
SHUTDOWN_LEVEL = 0x180
REPLY_TIMEOUT = 3.0


def _child(factory, name, conn):
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.SetPriorityClass(k32.GetCurrentProcess(), HIGH_PRIORITY_CLASS)
        k32.SetProcessShutdownParameters(SHUTDOWN_LEVEL, 0)
    except Exception:
        pass
    from hidlib import Streamer
    try:
        s = Streamer(factory(), name)
    except Exception as e:
        conn.send(("fail", f"{type(e).__name__}: {e}"))
        return
    conn.send(("ok", None))
    told = None                             # the write error the parent knows of
    try:
        while True:
            try:
                # unasked, because a still screen sends us nothing for minutes;
                # often while failing, so a recovery is known at once
                if s.error != told:
                    told = s.error
                    conn.send(("err", told))
                if not conn.poll(0.25 if told is None else 0.02):
                    continue
                cmd, arg = conn.recv()
            except (EOFError, OSError):
                break                                   # parent gone
            if cmd == "colors":
                try:
                    s.set_colors(arg)
                except Exception:
                    pass                                # s.error, reported above
                continue
            if cmd == "close":
                break
            try:
                if cmd == "fill":
                    val = s.fill(*arg)
                elif cmd == "light":
                    val = s.set_light(arg)
                elif cmd == "stall":
                    val = s.take_stall()
                else:
                    raise ValueError(f"unknown command {cmd!r}")
                conn.send(("ret", val))
            except Exception as e:
                conn.send(("raise", f"{type(e).__name__}: {e}"))
    finally:
        s.close()
        try:
            conn.send(("closed", None))
        except Exception:
            pass


class ProcStreamer:
    def __init__(self, factory, name="stream"):
        """factory: a module-level callable that opens the device (it is
        called in the child, so it must be importable by name). Raises like
        the device constructor would when the device isn't there."""
        ctx = multiprocessing.get_context("spawn")
        self._conn, child = ctx.Pipe()
        self._proc = ctx.Process(target=_child, args=(factory, name, child),
                                 daemon=True, name=f"rgbsync-{name}")
        self._proc.start()
        child.close()
        self._lock = threading.Lock()
        self._error = None          # why the child's writes are failing, or None
        self._sent = None           # the colours the child is streaming now
        try:
            if not self._conn.poll(10.0):
                raise RuntimeError("stream process did not start")
            kind, msg = self._conn.recv()
        except Exception:
            self._kill()
            raise
        if kind != "ok":
            self._kill()
            raise RuntimeError(msg)

    def _drain(self):
        """Read whatever the child sent unasked; keep up with its error state."""
        while self._conn.poll():
            kind, msg = self._conn.recv()
            if kind == "err":
                self._error = msg
            elif kind == "closed":
                self._error = "stream process stopped"
            else:
                return kind, msg
        return None

    def _ask(self, cmd, arg=None):
        with self._lock:
            self._conn.send((cmd, arg))
            while True:
                if not self._conn.poll(REPLY_TIMEOUT):
                    raise TimeoutError(f"stream process did not answer {cmd!r}")
                got = self._drain()
                if got is None:
                    continue
                kind, msg = got
                if kind == "raise":
                    raise IOError(msg)
                return msg

    def set_colors(self, colors, force=False):
        with self._lock:
            self._drain()
            if not self._proc.is_alive():
                raise IOError("stream process died")
            colors = [tuple(c) for c in colors]
            if colors != self._sent:        # the child repeats them by itself
                self._conn.send(("colors", colors))
                self._sent = colors
            if self._error is not None:
                raise IOError(self._error)
        return 0

    def fill(self, r, g, b):
        self._sent = None
        return self._ask("fill", (r, g, b))

    def set_light(self, on):
        return self._ask("light", bool(on))

    def take_stall(self):
        try:
            return tuple(self._ask("stall"))
        except Exception:
            return 0.0, 0.0

    def close(self):
        try:
            with self._lock:
                self._conn.send(("close", None))
            self._proc.join(2.0)
        except Exception:
            pass
        self._kill()

    def _kill(self):
        if self._proc.is_alive():
            self._proc.kill()
            self._proc.join(1.0)
        try:
            self._conn.close()
        except Exception:
            pass
