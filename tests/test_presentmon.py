import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
import presentmon  # noqa: E402
from presentmon import metrics, CsvReader, find_presentmon  # noqa: E402

HW, COMP = "Hardware: Independent Flip", "Composed: Flip"
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "presentmon_sample.csv")


def test_metrics_flat():
    m = metrics([(5.0, HW)] * 1000)
    assert m["avg"] == pytest.approx(200)
    assert m["low1"] == pytest.approx(200)
    assert m["stutters_per_min"] == 0
    assert m["direct_pct"] == 100
    assert m["enough"] is True
    assert m["frames"] == 1000 and m["seconds"] == pytest.approx(5.0)


def test_metrics_stutter():
    ft = [5.0] * 1000
    ft[500] = ft[700] = 30.0
    m = metrics([(f, COMP) for f in ft])
    total_min = sum(ft) / 60000
    assert m["stutters_per_min"] == pytest.approx(2 / total_min)
    assert m["min"] == pytest.approx(1000 / 30)
    assert m["direct_pct"] == 0


def test_metrics_small_jitter_not_stutter():
    ft = [5.0 if i % 2 else 9.5 for i in range(1000)]
    assert metrics([(f, HW) for f in ft])["stutters_per_min"] == 0


def test_metrics_percentiles():
    # 1000 frames: 990 at 5 ms, 10 at 20 ms -> 99th pct is still 5 ms, 99.9th is 20 ms
    ft = [5.0] * 990 + [20.0] * 10
    m = metrics([(f, HW) for f in ft])
    assert m["low1"] == pytest.approx(200)
    assert m["low01"] == pytest.approx(50)
    assert m["max"] == pytest.approx(200)


def test_enough():
    assert metrics([(5.0, HW)] * 199)["enough"] is False


def test_metrics_empty():
    m = metrics([])
    assert m["frames"] == 0 and m["enough"] is False


def test_csv_parse():
    r = CsvReader()
    with open(FIXTURE, encoding="utf-8") as f:
        rows = [r.feed(line) for line in f]
    assert rows[0] is None                                   # header
    assert rows[1] == ("cs2.exe", pytest.approx(6.94), HW)
    assert rows[3] == ("cs2.exe", pytest.approx(7.02), COMP)  # app lowercased
    assert rows[4][0] == "claude.exe"
    assert rows[5] is None                                   # NA frame time
    assert rows[6][0] == "<unknown>"


def test_csv_needs_header():
    assert CsvReader().feed("cs2.exe,1,0x1,DXGI,0,0,1,Composed: Flip,1.0,NA,6.9") is None


def _touch(d, name):
    p = os.path.join(d, name)
    open(p, "w").close()
    return p


def test_find_prefers_2x_skips_dlss(tmp_path):
    d = str(tmp_path)
    for n in ("PresentMon-1.10.0-x64.exe", "PresentMon-2.3.1-x64.exe",
              "PresentMon-2.3.1-x64-DLSS4.exe", "PresentMonDataProvider.exe"):
        _touch(d, n)
    path, ver = find_presentmon(config_path=os.path.join(d, "missing.exe"),
                                app_dir=str(tmp_path / "none"), dirs=(d,), use_path=False)
    assert os.path.basename(path) == "PresentMon-2.3.1-x64.exe" and ver == "2.3.1"


def test_find_config_path_wins(tmp_path):
    d = str(tmp_path)
    mine = _touch(d, "pm.exe")
    _touch(d, "PresentMon-2.3.1-x64.exe")
    assert find_presentmon(config_path=mine, app_dir=d, dirs=(d,), use_path=False)[0] == mine


def test_find_none(tmp_path):
    assert find_presentmon(app_dir=str(tmp_path), dirs=(), use_path=False) is None
