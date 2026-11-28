import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from games import resolve_method, clean_rules, RecentPrograms, migrate_v4  # noqa: E402


def test_precedence():
    rules = {"cs2.exe": "dxgi"}
    assert resolve_method("cs2.exe", rules, True, True, "wgc") == "dxgi"
    assert resolve_method("cs2.exe", rules, True, True, "wgc", test_method="gdi") == "gdi"
    assert resolve_method("x.exe", {}, True, True, "wgc") == "off"
    assert resolve_method("x.exe", {}, True, False, "wgc") == "wgc"
    assert resolve_method("x.exe", {}, False, True, "wgc") == "wgc"


def test_non_game_rule():
    assert resolve_method("chrome.exe", {"chrome.exe": "off"}, False, False, "wgc") == "off"


def test_invalid_rule_ignored():
    assert clean_rules({"CS2.EXE": "dxgi", "a.exe": "bogus"}) == {"cs2.exe": "dxgi"}


def test_rule_change_applies_next_poll():
    rules = {}
    assert resolve_method("cs2.exe", rules, False, False, "wgc") == "wgc"
    rules["cs2.exe"] = "dxgi"
    assert resolve_method("cs2.exe", rules, False, False, "wgc") == "dxgi"


def test_recent():
    r = RecentPrograms()
    for i, exe in enumerate(["a.exe", "b.exe", "a.exe", "pythonw.exe", ""]):
        r.saw(exe, float(i))
    assert [e for e, _ in r.items()] == ["a.exe", "b.exe"]
    r = RecentPrograms()
    for i in range(12):
        r.saw(f"g{i}.exe", float(i))
    items = r.items()
    assert len(items) == 10 and items[0][0] == "g11.exe"


def test_migrate_v4_keeps_method():
    cfg = {"pause_in_games": False, "capture": "wgc",
           "game_processes": ["iw3mp.exe", "IW3SP.exe"]}
    migrate_v4(cfg)
    assert cfg["game_rules"] == {"iw3mp.exe": "wgc", "iw3sp.exe": "wgc"}
    assert "game_processes" not in cfg


def test_migrate_v4_pause_means_off():
    cfg = {"pause_in_games": True, "capture": "wgc", "game_processes": ["iw3mp.exe"]}
    migrate_v4(cfg)
    assert cfg["game_rules"] == {"iw3mp.exe": "off"}


def test_migrate_v4_existing_rule_survives():
    cfg = {"pause_in_games": False, "capture": "auto",
           "game_processes": ["iw3mp.exe"], "game_rules": {"iw3mp.exe": "gdi"}}
    migrate_v4(cfg)
    assert cfg["game_rules"] == {"iw3mp.exe": "gdi"}
