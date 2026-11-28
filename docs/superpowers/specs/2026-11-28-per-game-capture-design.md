# Per-game capture method, with a frame-time test

## Why

Capture costs different games different amounts. On the same PC, WGC capture
is smooth in COD4X but makes CS2 stutter. One global capture method can't
suit both. The user wants to set a method per game, and to measure each
method in the game they play, so the choice rests on numbers.

## Goals

- A rule per game exe: WGC, DXGI, GDI or Off. The rule applies while that
  game's window is in front; anything else uses the global method.
- A **Test methods** run for one game: the app cycles through the methods
  during a match, measures the game's real frame times, and shows the results
  side by side.
- Each game keeps its most recent test result, so the table survives a
  restart.

## Non-goals

- Recording passively all the time. Proposed earlier, then dropped: it needs
  PresentMon running whenever a game is open, which is an ETW session with
  its own small cost, and mixed-scene numbers compare badly anyway.
- Picking the method automatically from results. The user picks; the table
  only highlights the best one.
- Measuring anything for games with no rule or test running.

## Anti-goals

- The test itself must not hurt the game beyond the capture method under test
  (no hooks, no injection: the measurement must be anti-cheat safe).
- No new dependency to install when PresentMon is already on the PC.

## Approaches considered

- **A. Passive, always on.** Numbers pile up per method over many sessions.
  No effort, but menus and fights mix, and a fair comparison takes many
  sessions on each method.
- **B. Test button (chosen by the user).** One deliberate run that cycles the
  methods during one match, with Off as the no-capture baseline. A fair
  comparison in one sitting; costs a few minutes with the lights changing.

## Frame source: PresentMon

PresentMon reads Windows' own present events (ETW). It works for anti-cheat
games and needs no admin for processes of the same user, when the user is in
**Performance Log Users** (this user is).

- Found on this PC: `C:\Program Files (x86)\RivaTuner Statistics Server\Plugins\Client\PresentMonDataProvider\PresentMon-2.3.1-x64.exe`
  (also `PresentMon-1.10.0-x64.exe`, the DLSS4 build, and AMD's
  `C:\Program Files\AMD\CNext\CNext\PresentMon-x64.exe`).
- Lookup order: `presentmon_path` in config if set; then `PresentMon*.exe` next
  to the app; then those known folders; then PATH. Prefer the newest 2.x,
  skip the `-DLSS4` build. None found: the Games window says so and links to
  the PresentMon releases page. The app never downloads it.
- Command (2.x, verified here):
  `--process_name <exe> --output_stdout --no_console_stats
   --stop_existing_session --session_name RGBSyncTest`
  stdout is CSV with a header row. Columns used: `MsBetweenPresents`,
  `PresentMode`. Find columns by header name, not position (1.x and 2.x
  differ).
- Started at test start, killed at test end or cancel; also killed on app
  exit. Read on its own thread. Lines parsed as they arrive; nothing written
  to disk.

## Behaviour

### Rules

- Config: `"game_rules": {"cs2.exe": "dxgi", "iw3mp.exe": "wgc"}`. Exe names are lowercase.
  Values: `"wgc" | "dxgi" | "gdi" | "off"`.
- The engine checks the foreground exe once a second, in the existing
  `_poll_session` pass (`gamedetect.foreground_exe()`).
  - exe has rule `off`: pause with reason `game`, as today.
  - exe has another rule: the capture thread switches to it live through
    `CaptureThread.set_backend`.
  - otherwise: the global `capture` setting.
  - The frame loop currently calls `set_backend(CFG["capture"])` every
    frame; it must use the effective method instead.
  - Log on change: `game    : cs2.exe in front - capture dxgi`, and back.
- The "Release capture while a game is in front" checkbox stays, now
  meaning: **any exclusive-fullscreen game with no rule** is treated as Off
  (`d3d_fullscreen()`). A game with a rule follows its rule.
- `game_processes` goes away. Config migration v3 -> v4: each listed exe
  becomes a rule, `off` if `pause_in_games` was on, otherwise the global
  `capture` value. For this user: `iw3mp.exe`/`iw3sp.exe` -> `wgc`.

### Recently seen programs

The engine keeps the last 10 distinct foreground exes with the time each was
last seen, kept in memory only. Excluded: RGB Sync's own process
(`python.exe` / `pythonw.exe` running this app), `explorer.exe`, and the
Claude app (`claude.exe`). This feeds the add-game dropdown, since the app
can't be clicked while a game is fullscreen.

### Test run

1. In the Games window, the user picks a game and presses **Test methods**.
2. The test waits for that exe to be in front ("Waiting for cs2.exe - start a
   match"). PresentMon starts now.
3. Schedule: two rounds of `wgc, dxgi, gdi, off`, 30 s measured each, so
   every method gets 60 s total spread across the match. Interleaving
   reduces scene bias (a quiet buy phase vs a fight).
4. Each step: switch method, then 5 s settle (frames ignored; WGC/DXGI
   startup and the game's own reaction), then 30 s measured.
5. While the game isn't in front (alt-tab, scoreboard overlay of another
   app), the step's timer pauses and frames are dropped; it resumes when the
   game is back. If the game exits, the test stops and keeps the steps already
   finished.
6. The test overrides rules and the global method while it runs; when it
   ends, normal rules apply again.
7. Status line in the Games window and the main log: `test cs2.exe: dxgi
   2/8, 18 s left`. **Cancel** stops it, nothing saved.
8. Lights: Off steps go dark like an Off rule. Expected; the window says so
   before the start.

### Metrics, per method (both rounds pooled)

From `MsBetweenPresents` (frame time, ms):

| Metric | Definition |
|---|---|
| Avg fps | frames / total time |
| 1% low | 1000 / 99th-percentile frame time |
| 0.1% low | 1000 / 99.9th-percentile frame time |
| Min fps | 1000 / longest frame time |
| Max fps | 1000 / 0.1th-percentile frame time (the true shortest frame is noise) |
| Stutters / min | frames longer than 2x the median of the previous 20 frames **and** at least 4 ms longer than it |
| Direct path | % of frames whose `PresentMode` starts with `Hardware` (independent flip); the rest are composed by Windows, which is what screen capture usually forces |

A step with under 200 frames is marked "not enough data".

### Results

- Saved to `logs/game_tests.json`: per exe, the latest test only:
  `{"date", "presentmon", "methods": {"wgc": {...metrics, "frames", "seconds"}}}`.
- Games window table, one row per method for the selected game, Off labelled
  as the no-capture baseline. Highlight: among wgc/dxgi/gdi, highest 1% low;
  ties broken by fewer stutters. Each row has **Use** which sets that game's
  rule.

## UI: a separate Games window

The Behaviour tab was fitted to the screen in an earlier pass; a table does
not fit there. So a **Games...** button in the Screen capture card opens a
`Toplevel` built like `tuning_window.py` (same colours and styles):

```
Games                                                        
 Per-game capture          [cs2.exe (seen 2 min ago) v] [Add]
  cs2.exe     [DXGI v]   [x]                                  
  iw3mp.exe   [WGC  v]   [x]                                  
                                                               
 Test  cs2.exe   [Test methods]   PresentMon 2.3.1 found     
  Waiting for cs2.exe - start a match          [Cancel]       
                                                               
  Method   Avg  1% low 0.1% low  Min  Max  Stutter/min Direct   
  WGC      212   141     98      61   288     1.2       0%  [Use]
  DXGI ... *best*                                                
  Off      240   180    120      ...          0.3      100%     
  Last test: 2026-11-28 21:40                                  
```

The add dropdown is editable: typing an exe name works too.

## Decisions from the review (my calls, marked for checking)

- **One resolver.** A single engine function returns the effective method for
  this second: test step > game rule > fullscreen-without-rule (if the
  checkbox is on) > global. Both the pause decision and `set_backend` read it.
  An Off test step pauses with its own reason `test`, so logs tell it apart
  from an Off rule.
- **PresentMon sessions.** The session name `RGBSyncTest` is ours alone;
  `--stop_existing_session` only stops a leftover session with that name, so
  RTSS's or AMD's own PresentMon sessions are untouched.
- **No frames.** If the game is in front for 15 s and PresentMon reports no
  frames from it (launcher or helper exe, wrong name, missing permission),
  the test stops with that message and suggests the exe name PresentMon saw
  most often in that time.
- **Migration pins.** Migrated entries keep the method they ran with
  (`wgc` here) even if the global method changes later. That's intended: the
  list shows what each game uses. Removing a row returns the game to the
  global method.
- **PresentMon versions.** 1.x and 2.x both write `PresentMode` values like
  `Hardware: Independent Flip` / `Composed: Flip`, so Direct path works with
  either. 2.x is still preferred.
- **Bad config values.** An unknown rule value or a `presentmon_path` that
  doesn't exist is ignored with one log line; the config is left as it is.

## Left to the builder

- Module split: suggested `presentmon.py` (find exe, run, parse, metrics) and
  `games_window.py`; test state machine in the engine, driven from its loop.
- Exact widget layout and wording, within the sketch.
- How the GUI reads test progress (poll engine state from `_tick`, like the
  other status fields).
- Unit tests: metrics on synthetic frame lists; PresentMon CSV parsing from a
  captured sample; rule resolution and migration.
