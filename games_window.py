"""Games window - per-game capture rules and the Test methods run."""
import re
import time
import tkinter as tk
import webbrowser
from tkinter import ttk

import gametest
import presentmon
from ambient import CFG, Engine
from games import METHODS, clean_rules

BG, PANEL, FG, MUTED = "#16181d", "#1e2128", "#e6e8ec", "#8b93a1"
ACCENT = "#5b8cff"

# the same names as the radio buttons on the Behaviour tab
LABELS = {"wgc": "Graphics Capture", "dxgi": "Desktop Duplication", "gdi": "GDI", "off": "Off"}
BY_LABEL = {v: k for k, v in LABELS.items()}
EXE_RE = re.compile(r"^[\w.\- ]+\.exe$", re.I)
COLUMNS = (("method", "Method", 210), ("avg", "Avg", 55), ("low1", "1% low", 60),
           ("low01", "0.1% low", 65), ("min", "Min", 50), ("max", "Max", 50),
           ("stut", "Stutter/min", 85), ("direct", "Direct", 60))


def ago(t, now=None):
    s = (now or time.time()) - t
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    return f"{int(s // 3600)} h ago"


class GamesWindow(tk.Toplevel):
    def __init__(self, master, get_engine):
        super().__init__(master)
        self.get_engine = get_engine
        self.title("Games")
        self.configure(bg=BG)
        self.geometry("780x640")
        self.minsize(660, 560)
        self._style()
        self._pm = presentmon.find_presentmon(CFG.get("presentmon_path", ""))
        self._results = {}
        self._last_state = None
        self._last_recent = 0.0

        wrap = ttk.Frame(self, padding=16)
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="Games", style="Title.TLabel").pack(anchor="w")
        ttk.Label(wrap, style="Muted.TLabel", font=("Segoe UI", 8),
                  text="A capture method per game, used while that game is in front. "
                       "Everything else uses the method on the Behaviour tab.").pack(
                      anchor="w", pady=(2, 0))

        # ------------------------------------------------------------ rules --
        ttk.Label(wrap, text="PER-GAME CAPTURE", style="Head.TLabel").pack(anchor="w", pady=(14, 4))
        card = ttk.Frame(wrap, style="Card.TFrame", padding=12)
        card.pack(fill="x")
        self.rules_box = ttk.Frame(card, style="Card.TFrame")
        self.rules_box.pack(fill="x")
        add = ttk.Frame(card, style="Card.TFrame")
        add.pack(fill="x", pady=(8, 0))
        self.add_var = tk.StringVar()
        self.add_box = ttk.Combobox(add, textvariable=self.add_var, width=34,
                                    style="Games.TCombobox")
        self.add_box.pack(side="left")
        ttk.Button(add, text="Add", style="Ghost.TButton",
                   command=self._add).pack(side="left", padx=(8, 0))
        self.add_hint = ttk.Label(card, style="Card.TLabel", foreground=MUTED,
                                  font=("Segoe UI", 8),
                                  text="Pick a program that was in front recently, or type "
                                       "its exe name.")
        self.add_hint.pack(anchor="w", pady=(4, 0))

        # ------------------------------------------------------------- test --
        ttk.Label(wrap, text="TEST METHODS", style="Head.TLabel").pack(anchor="w", pady=(14, 4))
        tcard = ttk.Frame(wrap, style="Card.TFrame", padding=12)
        tcard.pack(fill="both", expand=True)
        row = ttk.Frame(tcard, style="Card.TFrame")
        row.pack(fill="x")
        self.test_var = tk.StringVar()
        self.test_box = ttk.Combobox(row, textvariable=self.test_var, width=24,
                                     style="Games.TCombobox")
        self.test_box.pack(side="left")
        self.test_box.bind("<<ComboboxSelected>>", lambda _e: self._show_results())
        self.test_box.bind("<FocusOut>", lambda _e: self._show_results())
        self.btn_test = ttk.Button(row, text="Test methods", style="Accent.TButton",
                                   command=self._start_test)
        self.btn_test.pack(side="left", padx=(8, 0))
        self.btn_cancel = ttk.Button(row, text="Cancel", style="Ghost.TButton",
                                     command=self._cancel_test)
        self.btn_cancel.pack(side="left", padx=(8, 0))

        pm = ttk.Frame(tcard, style="Card.TFrame")
        pm.pack(fill="x", pady=(6, 0))
        if self._pm:
            ttk.Label(pm, style="Card.TLabel", foreground=MUTED, font=("Segoe UI", 8),
                      text=f"PresentMon {self._pm[1] or ''} found").pack(side="left")
        else:
            ttk.Label(pm, style="Card.TLabel", foreground=MUTED, font=("Segoe UI", 8),
                      text="PresentMon not found - it measures the frames. Get it from ").pack(
                          side="left")
            link = ttk.Label(pm, style="Card.TLabel", foreground=ACCENT, cursor="hand2",
                             font=("Segoe UI", 8, "underline"), text="its releases page")
            link.pack(side="left")
            link.bind("<Button-1>", lambda _e: webbrowser.open(presentmon.RELEASES_URL))
        ttk.Label(tcard, style="Card.TLabel", foreground=MUTED, font=("Segoe UI", 8),
                  wraplength=640, justify="left",
                  text="About 5 minutes of play: each method runs twice for 30 s. Start the "
                       "test, then play a match. Lights change and go dark during the Off "
                       "steps. Alt-tab pauses the test.").pack(anchor="w", pady=(2, 0))
        self.status = ttk.Label(tcard, style="Card.TLabel", text="", font=("Segoe UI", 9, "bold"))
        self.status.pack(anchor="w", pady=(8, 4))

        self.table = ttk.Treeview(tcard, columns=[c for c, _, _ in COLUMNS], show="headings",
                                  height=4, style="Games.Treeview", selectmode="browse")
        for col, text, width in COLUMNS:
            self.table.heading(col, text=text)
            self.table.column(col, width=width, anchor="w" if col == "method" else "e",
                              stretch=col == "method")
        self.table.tag_configure("best", foreground=ACCENT)
        self.table.tag_configure("thin", foreground=MUTED)
        self.table.pack(fill="x")
        self.table.bind("<Double-1>", lambda _e: self._use_selected())
        foot = ttk.Frame(tcard, style="Card.TFrame")
        foot.pack(fill="x", pady=(6, 0))
        self.when = ttk.Label(foot, style="Card.TLabel", foreground=MUTED, font=("Segoe UI", 8))
        self.when.pack(side="left")
        self.btn_use = ttk.Button(foot, text="Use selected method", style="Ghost.TButton",
                                  command=self._use_selected)
        self.btn_use.pack(side="right")

        self._build_rules()
        self._refresh_choices()
        self._load_results()
        self._tick()

    # ------------------------------------------------------------- helpers --
    def _style(self):
        s = ttk.Style(self)
        s.configure("Games.Treeview", background=PANEL, fieldbackground=PANEL,
                    foreground=FG, borderwidth=0, rowheight=22)
        s.configure("Games.Treeview.Heading", background=BG, foreground=MUTED,
                    borderwidth=0, font=("Segoe UI", 8, "bold"))
        s.map("Games.Treeview", background=[("selected", "#2a3550")],
              foreground=[("selected", FG)])
        s.configure("Games.TCombobox", fieldbackground=BG, background=PANEL,
                    foreground=FG, arrowcolor=FG)
        s.map("Games.TCombobox", fieldbackground=[("readonly", BG)],
              foreground=[("readonly", FG)])

    def _engine(self):
        eng = self.get_engine()
        return eng if eng is not None and getattr(eng, "running", False) else None

    def _rules(self):
        return clean_rules(CFG.get("game_rules"))

    def _set_rules(self, rules):
        # a new dict, not an edit in place: the engine reads it every second
        CFG["game_rules"] = dict(rules)

    @staticmethod
    def _exe_of(text):
        return (text or "").strip().split("  ")[0].strip().lower()

    # --------------------------------------------------------------- rules --
    def _build_rules(self):
        for w in self.rules_box.winfo_children():
            w.destroy()
        rules = self._rules()
        if not rules:
            ttk.Label(self.rules_box, style="Card.TLabel", foreground=MUTED,
                      text="No games yet.").pack(anchor="w")
        for exe, method in sorted(rules.items()):
            r = ttk.Frame(self.rules_box, style="Card.TFrame")
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=exe, style="Card.TLabel", width=26).pack(side="left")
            var = tk.StringVar(value=LABELS[method])
            box = ttk.Combobox(r, textvariable=var, values=[LABELS[m] for m in METHODS],
                               state="readonly", width=18, style="Games.TCombobox")
            box.pack(side="left")
            box.bind("<<ComboboxSelected>>",
                     lambda _e, x=exe, v=var: self._set_method(x, BY_LABEL[v.get()]))
            ttk.Button(r, text="Remove", style="Ghost.TButton",
                       command=lambda x=exe: self._remove(x)).pack(side="left", padx=(8, 0))

    def _set_method(self, exe, method):
        rules = self._rules()
        rules[exe] = method
        self._set_rules(rules)

    def _remove(self, exe):
        rules = self._rules()
        rules.pop(exe, None)
        self._set_rules(rules)
        self._build_rules()
        self._refresh_choices()

    def _add(self):
        exe = self._exe_of(self.add_var.get())
        if not EXE_RE.match(exe):
            self.add_hint.config(text="That isn't an exe name - like cs2.exe.", foreground=ACCENT)
            return
        rules = self._rules()
        if exe not in rules:
            cap = CFG.get("capture", "auto")
            rules[exe] = cap if cap in METHODS else "dxgi"
            self._set_rules(rules)
        self.add_var.set("")
        self.add_hint.config(text=f"Added {exe}. Pick its method above.", foreground=MUTED)
        self._build_rules()
        self._refresh_choices()
        if not self.test_var.get():
            self.test_var.set(exe)
            self._show_results()

    def _refresh_choices(self):
        eng = self.get_engine()
        recent = []
        try:
            recent = eng.recent.items() if eng is not None else []
        except Exception:
            pass
        rules = self._rules()
        now = time.time()
        self.add_box.config(values=[f"{exe}  (seen {ago(t, now)})" for exe, t in recent
                                    if exe not in rules])
        games = sorted(rules) + [exe for exe, _ in recent if exe not in rules]
        self.test_box.config(values=games)
        self._last_recent = now

    # ---------------------------------------------------------------- test --
    def _start_test(self):
        eng = self._engine()
        exe = self._exe_of(self.test_var.get())
        if eng is None or not EXE_RE.match(exe):
            return
        self.btn_test.config(state="disabled")
        fut = eng.call(lambda: eng.start_test(exe))

        def done(f):
            try:
                err = f.result()
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
            self.after(0, lambda: self.status.config(text=err) if err else None)
        fut.add_done_callback(done)

    def _cancel_test(self):
        eng = self.get_engine()
        if eng is not None:
            eng.call(lambda: eng.cancel_test("cancelled from the Games window"))

    def _load_results(self):
        self._results = gametest.load_results(Engine.TEST_RESULTS)
        self._show_results()

    def _show_results(self):
        self.table.delete(*self.table.get_children())
        exe = self._exe_of(self.test_var.get())
        rec = self._results.get(exe)
        if not rec:
            self.when.config(text=f"No test for {exe} yet." if exe else "")
            return
        methods = rec.get("methods", {})
        best = gametest.best_method(methods)
        for m in METHODS:
            r = methods.get(m)
            if not r:
                continue
            name = "Off (no capture)" if m == "off" else LABELS[m]
            tags = ()
            if not r.get("enough"):
                name += " - not enough data"
                tags = ("thin",)
            elif m == best:
                name += " - best"
                tags = ("best",)
            self.table.insert("", "end", iid=m, tags=tags, values=(
                name, f"{r['avg']:.0f}", f"{r['low1']:.0f}", f"{r['low01']:.0f}",
                f"{r['min']:.0f}", f"{r['max']:.0f}", f"{r['stutters_per_min']:.1f}",
                f"{r['direct_pct']:.0f}%"))
        self.when.config(text=f"Last test: {rec.get('date', '?')}")

    def _use_selected(self):
        sel = self.table.selection()
        exe = self._exe_of(self.test_var.get())
        if not sel or not EXE_RE.match(exe):
            return
        self._set_method(exe, sel[0])
        self._build_rules()
        self._refresh_choices()
        self.when.config(text=f"{exe} now uses {LABELS[sel[0]]}.")

    def _tick(self):
        if not self.winfo_exists():
            return
        try:
            self._update()
        finally:
            # always reschedule: one failed update must not freeze the window
            self.after(500, self._tick)

    def _focused(self):
        try:
            return self.focus_get() is not None
        except (KeyError, tk.TclError):
            return True             # an open dropdown list: treat as focused

    def _update(self):
        eng = self._engine()
        t = getattr(eng, "test", None) if eng else None
        active = bool(t and t.active)
        if eng is None:
            self.status.config(text="Start RGB Sync first to run a test.")
        elif t is not None:
            self.status.config(text=t.status)
            if t.state != self._last_state and t.state == "done":
                self.test_var.set(t.exe)
                self._load_results()
            self._last_state = t.state
        elif not self.status.cget("text"):
            self.status.config(text="")
        can_test = eng is not None and self._pm is not None and not active
        self.btn_test.config(state="normal" if can_test else "disabled")
        self.btn_cancel.config(state="normal" if active else "disabled")
        if time.time() - self._last_recent > 2.0 and not self._focused():
            self._refresh_choices()
