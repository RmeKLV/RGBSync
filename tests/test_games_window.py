import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk  # noqa: E402
from types import SimpleNamespace as N  # noqa: E402

import pytest  # noqa: E402
import games  # noqa: E402


@pytest.fixture
def window():
    root = tk.Tk()
    root.withdraw()
    import games_window
    eng = N(running=True, recent=games.RecentPrograms(), test=None, call=None)
    w = games_window.GamesWindow(root, lambda: eng)
    yield w
    root.destroy()


def test_tick_survives_open_dropdown(window, monkeypatch):
    # an open ttk Combobox list makes focus_get() raise KeyError('popdown')
    def boom():
        raise KeyError("popdown")
    monkeypatch.setattr(window, "focus_get", boom)
    window._last_recent = 0.0
    scheduled = []
    monkeypatch.setattr(window, "after", lambda ms, fn, *a: scheduled.append(fn))
    window._tick()
    assert window._tick in scheduled
