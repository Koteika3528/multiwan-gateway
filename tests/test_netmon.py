"""netmon without a network: measurements are fed in by hand, second by second."""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import netmon  # noqa: E402

NORMAL = {"hop": 2, "router": 1, "near1": 10, "cf": 30, "google": 40}


@pytest.fixture
def mon(tmp_path):
    c = {"db": str(tmp_path / "n.db"), "wan_state": str(tmp_path / "line"),
         "targets": {"router": {"title": "router", "address": "192.168.0.1", "group": "lan"},
                     "near1": {"title": "near", "address": "192.0.2.1", "group": "near"},
                     "cf": {"title": "cf", "address": "1.1.1.1", "group": "far"},
                     "google": {"title": "google", "address": "8.8.8.8", "group": "far"}},
         "lines": {"a": {"title": "Fiber", "dev": "none0", "gateway": "198.51.100.1",
                         "targets": ["router", "near1", "cf", "google"]}}}
    (tmp_path / "c.json").write_text(json.dumps(c))
    netmon.load(tmp_path / "c.json")
    m = netmon.Mon()
    m.mtr = lambda *a: None
    m.now = int(time.time()) - 600
    return m


def feed(m, seconds, **changes):
    """changes: a new latency for a target, None means a lost ping."""
    for _ in range(seconds):
        values = {("a", t): changes.get(t, v) for t, v in NORMAL.items()}
        m.roll(m.now)
        m.process(m.now, values)
        m.base_t = 0
        m.update_base(m.now + 100)
        m.now += 1


def events(m):
    return m.db.execute("select kind, secs, scope from events where kind not in ('link', 'failover')").fetchall()


def test_quiet_line_has_no_events(mon):
    feed(mon, 120)
    assert events(mon) == []


@pytest.mark.parametrize("bad, kind, scope", [
    ({"cf": 300, "google": 320}, "spike", "far targets only"),
    ({"hop": 200, "near1": 250, "cf": 300, "google": 320}, "spike", "last mile: up to the provider gateway"),
    ({"near1": 250, "cf": 300, "google": 320}, "spike", "provider or backbone"),
    ({"near1": None, "cf": None, "google": None}, "loss", "provider or backbone"),
    (dict.fromkeys(NORMAL), "down", "home: router or local network"),
])
def test_scope(mon, bad, kind, scope):
    feed(mon, 60)
    feed(mon, 10, **bad)
    feed(mon, 10)
    assert events(mon) == [(kind, 10, scope)]


def test_one_problem_with_gaps_is_one_event(mon):
    feed(mon, 60)
    for _ in range(3):
        feed(mon, 2, near1=None, cf=None, google=None)
        feed(mon, 3)
    feed(mon, 10)
    assert [(k, s) for k, s, _ in events(mon)] == [("loss", 6)]


def test_minute_summary_and_report(mon):
    feed(mon, 60)
    feed(mon, 130, cf=None)
    lines = []
    netmon.report(24, lines.append)
    row = next(x for x in lines if " cf " in x)
    assert "30.0" in row and row.endswith("%") and not row.endswith(" 0.00%")
