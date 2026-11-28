# Per-game Capture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A capture method (WGC / DXGI / GDI / Off) for each game exe, applied while that game is in front, plus a "Test methods" run that measures each method in a game with PresentMon.

**Architecture:** Pure logic lives in small modules with injected inputs (clock, foreground exe, frame lists) so it is unit-tested without Windows APIs: `games.py` (rules, resolver, recent programs, migration), `presentmon.py` (find, run, parse, metrics), `gametest.py` (test-run state machine, results file). `ambient.py`'s Engine wires them into its once-a-second session poll. `games_window.py` is a Tk `Toplevel` opened from the Screen capture card.

**Tech Stack:** Python 3 stdlib + ctypes, tkinter/ttk, pytest (installed: 9.0.3), PresentMon 2.x CLI (already on the PC via RTSS).

**Spec:** `docs/superpowers/specs/2026-11-28-per-game-capture-design.md`

## Global Constraints

- Method values: `"wgc" | "dxgi" | "gdi" | "off"`. Exe names stored lowercase.
- Config key `game_rules` (dict exe -> method); `game_processes` removed; `config_version` 3 -> 4.
- Foreground check: once a second, in the existing `_poll_session` pass.
- PresentMon args: `--process_name <exe> --output_stdout --no_console_stats --stop_existing_session --session_name RGBSyncTest`. Columns by header name: `Application`, `MsBetweenPresents`, `PresentMode`.
- Test schedule: two rounds of `wgc, dxgi, gdi, off`; 5 s settle (frames ignored) + 30 s measured per step.
- No frames for 15 s while the game is in front -> stop with message naming the exe PresentMon saw most.
- Under 200 frames for a method -> "not enough data".
- Results: `logs/game_tests.json`, latest test per exe only.
- Never download PresentMon; no admin; no hooks.
- Log lines: `game    : <exe> in front - capture <method>`; test progress `test <exe>: <method> <i>/8, <n> s left`.
- UI colours/styles copied from `tuning_window.py` (`BG, PANEL, FG, MUTED, ACCENT`).

## Review Focus

1. Alt-tab mid-step (including mid-settle): timer pauses, frames dropped, settle restarts on return — test in Task 3.
2. Test started while the game isn't running: stays "waiting", Cancel works, nothing saved — test in Task 3.
3. Engine paused (locked / Stop) or app closed during a test: test cancels and PresentMon is killed, no orphan process — test in Task 3 (engine hook) and Task 4 (window close does not cancel; app quit does).
4. Rule added or changed while that game is already in front: applies within ~1 s, without restart — test in Task 1.
5. A rule for an exe that is not a game (e.g. `chrome.exe`, `off`) behaves the same as any rule: lights dark while it's in front — test in Task 1.

---

### Task 1: Rules, resolver, recent programs, migration, live switching

**Files:**
- Create: `games.py`
- Modify: `ambient.py` (DEFAULTS ~L125-133, `_migrate` ~L158-176, `frame()` ~L922, `_poll_session` ~L1069-1076, `__init__` for new state)
- Modify: `gamedetect.py` (docstring: drop `game_processes`)
- Test: `tests/test_games.py`

**Interfaces:**
- Produces (`games.py`):
  - `METHODS = ("wgc", "dxgi", "gdi", "off")`
  - `resolve_method(fg_exe: str, rules: dict, d3d_full: bool, off_unlisted: bool, global_method: str, test_method: str | None = None) -> str` — precedence: test_method > rules[fg_exe] (if valid) > `"off"` when `off_unlisted and d3d_full` > global_method.
  - `clean_rules(rules) -> dict` — lowercase keys, drop invalid values (caller logs once).
  - `class RecentPrograms(limit=10, exclude=frozenset)`: `.saw(exe: str, now: float)`, `.items() -> list[tuple[str, float]]` newest first. Default exclusions: `python.exe, pythonw.exe, explorer.exe, claude.exe, ""`.
  - `migrate_v4(cfg: dict) -> None` — moves `game_processes` into `game_rules` (`"off"` if `pause_in_games` else `cfg["capture"]`), keeps existing rules, deletes `game_processes`.
- Produces (Engine): `self.method` (effective method, str), `self.recent` (`RecentPrograms`), `self.fg_exe` (str).

- [ ] **Step 1: Write failing tests** in `tests/test_games.py`:
  - `test_precedence`: `resolve_method("cs2.exe", {"cs2.exe": "dxgi"}, True, True, "wgc") == "dxgi"`; with `test_method="gdi"` -> `"gdi"`; `resolve_method("x.exe", {}, True, True, "wgc") == "off"`; `resolve_method("x.exe", {}, True, False, "wgc") == "wgc"`; `resolve_method("x.exe", {}, False, True, "wgc") == "wgc"`.
  - `test_non_game_rule`: `resolve_method("chrome.exe", {"chrome.exe": "off"}, False, False, "wgc") == "off"`.
  - `test_invalid_rule_ignored`: `clean_rules({"CS2.EXE": "dxgi", "a.exe": "bogus"}) == {"cs2.exe": "dxgi"}`.
  - `test_recent`: saw a,b,a,pythonw.exe -> `[e for e,_ in items()] == ["a.exe","b.exe"]`; 12 distinct -> 10 kept.
  - `test_migrate_v4`: `{"pause_in_games": False, "capture": "wgc", "game_processes": ["iw3mp.exe","iw3sp.exe"]}` -> `game_rules == {"iw3mp.exe":"wgc","iw3sp.exe":"wgc"}` and no `game_processes`; with `pause_in_games: True` -> both `"off"`; an existing `game_rules` entry survives.
  - `test_rule_change_applies_next_poll` (Review Focus 4): same `rules` dict, `resolve_method` -> `"wgc"`, then `rules["cs2.exe"] = "dxgi"` -> next call `"dxgi"`. Step 3 must read `CFG["game_rules"]` on every poll, never cache it.
- [ ] **Step 2:** Run `python -m pytest tests/test_games.py -q` — expect ImportError/FAIL.
- [ ] **Step 3: Implement `games.py`, then wire Engine:**
  - DEFAULTS: replace `game_processes` with `"game_rules": {}`; `config_version: 4`; keep `pause_in_games` (meaning now: unlisted exclusive-fullscreen games -> Off). `_migrate`: `if ver < 4: games.migrate_v4(CFG)`. Note `load_config` already merged saved `game_processes` into CFG only if the key is in CFG — so read it from `saved` instead: call `migrate_v4` on a dict built from `saved` + current CFG values, then write `game_rules` back to CFG.
  - `_poll_session`: every call, `fg = gamedetect.foreground_exe()`, `self.recent.saw(fg, now)`, `self.method = games.resolve_method(fg, games.clean_rules(CFG.get("game_rules", {})), gamedetect.d3d_fullscreen(), CFG.get("pause_in_games", True), CFG.get("capture", "auto"), self._test_method())` where `_test_method()` returns None until Task 3. If `self.method == "off"` return `"test"` when the test supplied it, else `"game"`. Log on change of `(fg-has-rule, method)` per the Global Constraints wording.
  - `frame()`: `self.cap.set_backend(self.method if self.method != "off" else CFG.get("capture","auto"))` instead of the global.
  - GUI checkbox text/hint (`rgbsync_gui.py` L324-329): "Lights off for full-screen games with no rule" / hint "Exclusive-fullscreen games not in the Games list go dark and the capture is released. Games in the list follow their own rule."
- [ ] **Step 4:** Run `python -m pytest tests/test_games.py -q` — PASS; `python -m py_compile ambient.py rgbsync_gui.py` clean; `python -c "import ambient; ambient.load_config(); print(ambient.CFG['game_rules'], ambient.CFG['config_version'])"` against a copy of `config.json` (set `CONFIG_PATH` via a temp copy) prints `{'iw3mp.exe': 'wgc', 'iw3sp.exe': 'wgc'} 4`.
- [ ] **Step 5: Commit** `git add games.py ambient.py gamedetect.py rgbsync_gui.py tests/test_games.py` — "Per-game capture rules with live switching".

### Task 2: PresentMon finder, runner, parser, metrics

**Files:**
- Create: `presentmon.py`
- Test: `tests/test_presentmon.py`, `tests/fixtures/presentmon_sample.csv` (header from PresentMon 2.3.1 as seen on this PC + ~10 rows, two apps, mixed `Hardware: Independent Flip` / `Composed: Flip`)

**Interfaces:**
- Produces:
  - `KNOWN_DIRS` (the RTSS PresentMonDataProvider folder, `C:\Program Files\AMD\CNext\CNext`).
  - `find_presentmon(config_path: str = "", app_dir: str = ..., dirs=KNOWN_DIRS) -> tuple[str, str] | None` — (path, version text e.g. `"2.3.1"`); order: config path (if exists), app dir, dirs, PATH; prefer highest 2.x; skip names containing `DLSS4`.
  - `class CsvReader`: `feed(line: str) -> tuple[str, float, str] | None` -> `(app_lower, ms_between_presents, present_mode)`; header row sets column indices; rows with `NA`/bad numbers -> None.
  - `metrics(frames: list[tuple[float, str]]) -> dict` with keys `frames, seconds, avg, low1, low01, min, max, stutters_per_min, direct_pct, enough` (definitions below).
  - `class PresentMonRun(path: str, exe: str)`: `.start()`, `.stop()` (terminate + wait 2 s + kill), `.drain() -> list[tuple[str, float, str]]` (all rows since last drain, any app), `.alive -> bool`. Reader thread on stdout; `CREATE_NO_WINDOW`.
- Metric definitions (frame time `ft` in ms):
  - `avg = 1000 * n / sum(ft)`; `low1 = 1000 / pct(ft, 99)`; `low01 = 1000 / pct(ft, 99.9)`; `min = 1000 / max(ft)`; `max = 1000 / pct(ft, 0.1)`; `pct` = nearest-rank percentile.
  - stutter at index i ≥ 20: `m = median(ft[i-20:i])`, `ft[i] > 2*m and ft[i] - m >= 4`; `stutters_per_min = count / (sum(ft)/60000)`.
  - `direct_pct = 100 * count(mode.startswith("Hardware")) / n`; `enough = n >= 200`.

- [ ] **Step 1: Write failing tests:**
  - `test_metrics_flat`: 1000 frames of 5.0 ms all `Hardware: Independent Flip` -> `avg == 200`, `low1 == 200`, `stutters_per_min == 0`, `direct_pct == 100`, `enough`.
  - `test_metrics_stutter`: 1000×5.0 with frames 500 and 700 set to 30.0 -> stutter count 2 (`stutters_per_min ≈ 2 / (sum/60000)`), `min == 1000/30`.
  - `test_metrics_small_jitter_not_stutter`: alternating 5.0/9.5 -> 0 stutters (fails the 2× rule).
  - `test_enough`: 199 frames -> `enough is False`.
  - `test_csv_parse`: feed fixture lines -> header returns None, rows parse to expected `(app, ms, mode)`; a row with `NA` in `MsBetweenPresents` -> None.
  - `test_find_prefers_2x_skips_dlss`: temp dir with `PresentMon-1.10.0-x64.exe`, `PresentMon-2.3.1-x64.exe`, `PresentMon-2.3.1-x64-DLSS4.exe` (empty files) -> returns the 2.3.1 non-DLSS path, version `"2.3.1"`; config path that doesn't exist is skipped.
- [ ] **Step 2:** `python -m pytest tests/test_presentmon.py -q` — FAIL.
- [ ] **Step 3: Implement `presentmon.py`.**
- [ ] **Step 4:** Tests PASS. Live check: `python -c "import presentmon,time; p=presentmon.find_presentmon(); r=presentmon.PresentMonRun(p[0],'claude.exe'); r.start(); time.sleep(4); r.stop(); print(p, len(r.drain()), r.alive)"` prints the RTSS path, a row count (≥0; >0 if the Claude window animated), `False`.
- [ ] **Step 5: Commit** — "PresentMon runner and frame-time metrics".

### Task 3: Test run state machine and engine wiring

**Files:**
- Create: `gametest.py`
- Modify: `ambient.py` (Engine: `start_test`, `cancel_test`, `test_status`, `_test_method`, call `self.test.tick()` from `_poll_session`, cancel on pause reasons other than `game`/`test`, on `stop()` and `close()`)
- Test: `tests/test_gametest.py`

**Interfaces:**
- Consumes: `presentmon.metrics`, `PresentMonRun` (Task 2); `games.METHODS`; Engine `self.fg_exe` (Task 1).
- Produces:
  - `SCHEDULE = ("wgc","dxgi","gdi","off") * 2`, `SETTLE = 5.0`, `MEASURE = 30.0`, `NO_FRAMES = 15.0`.
  - `class TestRun(exe: str, runner, clock=time.monotonic)` where `runner` has `start/stop/drain/alive` (a fake in tests):
    - `.tick(fg_exe: str) -> None` (call ~1/s and also fine faster), `.method -> str | None` (method to apply now; None while waiting), `.state -> "waiting"|"running"|"done"|"cancelled"|"failed"`, `.status -> str` (Global Constraints wording; "Waiting for cs2.exe - start a match" while waiting), `.message -> str` (failure reason), `.cancel()`, `.results() -> dict[method, metrics]` (pooled over rounds).
    - Waiting until `fg_exe == exe`; runner started on entering waiting (so PresentMon sees the game launch).
    - Per step: settle then measure; time only advances while `fg_exe == exe`; leaving the foreground resets the current step's settle; drained rows are kept only if app matches `exe` and the step is measuring and the game is in front.
    - Game exit: the runner reports `not alive`, or the game has not been in front for 120 s after the run started -> state `done` with the finished steps (or `failed`, message "cs2.exe closed before any step finished", if none finished).
    - No frames for `exe` for `NO_FRAMES` s of foreground time -> `failed`, message `"PresentMon sees no frames from cs2.exe - most frames came from <top app>"` (or "...no frames at all - check Performance Log Users").
    - On `done`: runner stopped; on `cancel`/`failed`: runner stopped, nothing saved.
  - `save_result(path: str, exe: str, presentmon_version: str, results: dict, when: str) -> None` and `load_results(path) -> dict` (latest per exe; corrupt file -> `{}`).
  - `best_method(results: dict) -> str | None` — among wgc/dxgi/gdi with `enough`, highest `low1`, tie -> fewer `stutters_per_min`.
  - Engine: `start_test(exe) -> str` (error text or ""), `cancel_test()`, `self.test` (TestRun or None), `_test_method()` returns `self.test.method` while running. On `done`, engine saves to `logs/game_tests.json` and logs a one-line summary per method.

- [ ] **Step 1: Write failing tests** with a fake clock and fake runner:
  - `test_full_schedule`: game always in front, runner yields 144 rows/s of 6.9 ms for `cs2.exe` -> methods applied in order `wgc,dxgi,gdi,off,wgc,...`, total ≈ 8×35 s, `state == "done"`, `results()["wgc"]["frames"] ≈ 2×30×144`.
  - `test_settle_frames_ignored`: rows during the first 5 s of a step not counted.
  - `test_alt_tab_pauses_and_resettles`: fg switches to `explorer.exe` for 20 s mid-measure -> the step's measured seconds unchanged during it, rows dropped, a new 5 s settle on return.
  - `test_waiting_then_cancel`: fg never `cs2.exe` -> state `waiting`, `method is None`; `cancel()` -> `cancelled`, runner stopped, `save_result` not called.
  - `test_no_frames_fails`: rows only from `cs2_launcher.exe` -> after 15 s in front, `failed`, message names `cs2_launcher.exe`.
  - `test_runner_dies_keeps_finished_steps`: runner `alive` false after step 3 -> `done`, results has 3 methods.
  - `test_best_method`: wgc low1 140, dxgi 150, gdi 90 -> `"dxgi"`; tie low1 -> fewer stutters wins; `off` never chosen; none enough -> None.
  - `test_results_file_roundtrip`: save twice for the same exe -> only the latest kept; corrupt file -> `load_results == {}`.
  - `test_engine_cancels_on_lock` (Review Focus 3): unit-level — `Engine`'s cancel rule as a pure helper `gametest.should_cancel(pause_reason: str) -> bool`: True for `locked, idle, stopped, shutdown, display`, False for `""`, `game`, `test`.
- [ ] **Step 2:** `python -m pytest tests/test_gametest.py -q` — FAIL.
- [ ] **Step 3: Implement `gametest.py` and the Engine wiring.** `_poll_session` calls `self.test.tick(fg)` before resolving the method; `_check_session` calls `cancel_test()` when `should_cancel(reason)`; `stop()`/`close()` cancel too.
- [ ] **Step 4:** Tests PASS; `python -m pytest tests -q` all PASS.
- [ ] **Step 5: Commit** — "Test-methods run: cycle capture methods and measure frame times".

### Task 4: Games window

**Files:**
- Create: `games_window.py`
- Modify: `rgbsync_gui.py` (Screen capture card: `Games...` button after the checkbox; `self.games = None`; `open_games()` like `open_tuning()`; `quit()` cancels a running test)

**Interfaces:**
- Consumes: `CFG["game_rules"]`, `games.METHODS`, Engine `recent.items()`, `start_test`, `cancel_test`, `test.status/state/message`, `gametest.load_results`, `best_method`, `presentmon.find_presentmon`.
- Produces: `class GamesWindow(tk.Toplevel)(master, get_engine)`.

Layout per the spec sketch: rules list (exe label, method `Combobox` readonly, ✕ remove), editable `Combobox` of recent programs (`"cs2.exe (seen 2 min ago)"`, value stored as bare exe) + Add; Test section (game `Combobox` of rule exes + recent, Test methods / Cancel, PresentMon found/not-found line with link `https://github.com/GameTechDev/PresentMon/releases` opened via `webbrowser`), warning line "Lights change and go dark during the test.", results `Treeview` columns Method, Avg, 1% low, 0.1% low, Min, Max, Stutter/min, Direct, with best row tagged in `ACCENT`, Off labelled "Off (no capture)", "not enough data" rows greyed, and a Use button (sets `CFG["game_rules"][exe]`). Refresh status every 500 ms with `after`; reload results when the test reaches `done`. Engine not running -> Test methods disabled with "Start RGB Sync first".

- [ ] **Step 1:** Implement; `python -m py_compile games_window.py rgbsync_gui.py`.
- [ ] **Step 2: Manual check:** launch the GUI (`Start RGB Sync.bat`), open Games..., add `cs2.exe` from the dropdown after focusing another app, set DXGI, confirm the log line `game    : ... in front - capture dxgi` when that app is in front and the reverse on leaving; remove it; close and reopen the window (rules persist; `config.json` has `game_rules`).
- [ ] **Step 3: Commit** — "Games window: per-game rules, test runner and results".

### Task 5: Final verification

- [ ] `python -m pytest tests -q` — all PASS.
- [ ] `python -m py_compile *.py` — clean.
- [ ] Short live test of the full chain without a game: start a test for `claude.exe`, keep the Claude window in front for ~40 s, cancel; confirm the status line advanced from waiting to `wgc 1/8`, PresentMon is gone afterwards (`tasklist | findstr PresentMon` empty).
- [ ] Hand over to the user for the CS2 run.
