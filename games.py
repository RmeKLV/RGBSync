"""Per-game capture rules: which capture method applies right now.

A rule maps a game's exe name to a method. It applies while that program's
window is in front; everything else uses the global "capture" setting.
Capture costs games very differently - WGC is smooth in COD4X but makes CS2
stutter - so one global method can't suit every game.

Pure logic, no Windows calls: the engine feeds in the foreground exe and the
fullscreen state once a second.
"""

METHODS = ("wgc", "dxgi", "gdi", "off")

# Never offered as games: this app itself, the desktop, the Claude app.
DEFAULT_EXCLUDE = frozenset({"", "python.exe", "pythonw.exe", "explorer.exe", "claude.exe"})


def clean_rules(rules):
    """Lowercase exe names; drop entries whose method isn't one of METHODS."""
    out = {}
    for exe, method in (rules or {}).items():
        if isinstance(exe, str) and method in METHODS:
            out[exe.lower()] = method
    return out


def resolve_method(fg_exe, rules, d3d_full, off_unlisted, global_method, test_method=None):
    """The capture method for this moment.

    A running test wins, then the rule for the program in front, then Off
    for an exclusive-fullscreen game with no rule (if that option is on),
    then the global method. `rules` is read fresh on every call, so a rule
    edited while its game is in front applies on the next poll.
    """
    if test_method:
        return test_method
    method = (rules or {}).get((fg_exe or "").lower())
    if method in METHODS:
        return method
    if off_unlisted and d3d_full:
        return "off"
    return global_method


class RecentPrograms:
    """The last few distinct programs that were in front, newest first.

    Feeds the Games window's add-game list: the app can't be clicked while a
    game is fullscreen, so the user picks the game from here afterwards.
    """

    def __init__(self, limit=10, exclude=DEFAULT_EXCLUDE):
        self.limit = limit
        self.exclude = exclude
        self._seen = {}

    def saw(self, exe, now):
        exe = (exe or "").lower()
        if exe in self.exclude:
            return
        self._seen[exe] = now
        if len(self._seen) > self.limit:
            oldest = min(self._seen, key=self._seen.get)
            del self._seen[oldest]

    def items(self):
        return sorted(self._seen.items(), key=lambda kv: kv[1], reverse=True)


def migrate_v4(cfg):
    """config v3 -> v4: `game_processes` becomes `game_rules`.

    Each listed exe keeps what it did: Off if "pause in games" was on,
    otherwise the global method it was running with. Existing rules win.
    """
    rules = clean_rules(cfg.get("game_rules"))
    if cfg.get("pause_in_games"):
        method = "off"
    else:
        # "auto" is Desktop Duplication first, so that is what it ran with
        method = cfg.get("capture", "auto")
        method = method if method in METHODS else "dxgi"
    for exe in cfg.pop("game_processes", None) or ():
        if isinstance(exe, str):
            rules.setdefault(exe.lower(), method)
    cfg["game_rules"] = rules
