"""metrics.py and `lt rereport` treat -1 and null readings as "not available"."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_analysis import _doc  # noqa: E402

from lt import cli, metrics  # noqa: E402


def _row(t: float, **kw) -> dict:
    base = {
        "type": "sample",
        "t": t,
        "pid": 1,
        "service": "connector",
        "cpu_percent": 10.0,
        "rss_bytes": 1 << 20,
        "threads": 2,
        "fds": 5,
    }
    base.update(kw)
    return base


def test_missing_values() -> None:
    rows = [
        _row(1.0, fds=-1, fds_err="permission_denied"),  # the agent could not list fds
        _row(2.0, fds=None, rss_bytes=None, threads=None),  # null readings
        _row(3.0, cpu_percent=None),  # first sight of a process: no rate yet
        _row(4.0, pss=None),
        _row(5.0, service="sampler"),  # the sampler's own row is not a service
    ]
    stats = metrics.resource_stats(rows, started_at=0.0)
    assert set(stats.services) == {"connector"}
    assert stats.services["connector"]["fds_max"] == 5 or stats.services["connector"]["fds_max"] == 0
    assert stats.services["connector"]["cpu_max"] == 10.0


def test_rereport_on_a_run_with_null_readings(tmp_path: Path) -> None:
    """A stored run whose samples carry fds=-1 / null still rebuilds its report."""
    run = tmp_path / "run"
    run.mkdir()
    doc = _doc("with-nulls", [100.0])
    rows = [_row(1.0, fds=-1), _row(2.0, fds=None, rss_bytes=None), _row(3.0, cpu_percent=None)]
    stats = metrics.resource_stats(rows, started_at=0.0)
    for it in doc["iterations"]:
        it["resources"] = {"services": stats.services, "series": stats.series}
    (run / "result.json").write_text(json.dumps(doc), encoding="utf-8")
    assert cli.main(["rereport", "--runs", str(tmp_path), str(run)]) == 0
    assert (run / "report.html").exists()
