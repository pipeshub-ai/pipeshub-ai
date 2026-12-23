"""The membership token counters are served by the operators' exporter (the path the shipped Prometheus scrapes), so the alert on them has data."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from app import platform_events
from app.plugins.telemetry import ops_exporter as ox
from app.services.vector_db import membership_seq as seq
from tests.unit.telemetry.test_ops_exporter import _admission, _FakeGovernor, _text

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _scrape(tmp_path: Path) -> str:
    stats = {"worker_count": 1, "cpu_utilisation": 0.5, "mem_pressure_raw": 0.4, "admission": _admission("grow", 1, None, {})}
    ox.SnapshotWriter(tmp_path, "indexing", ox.GovernorSource(_FakeGovernor(stats), "indexing")).write()
    return _text(ox.SignalCollector(tmp_path, cache_ttl=0, is_alive=lambda *_: True))


def _line(text: str, prefix: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(prefix))


def test_the_membership_counters_are_in_the_scrape_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seq.membership_resync, "totals", {("skipped",): 7.0, ("store_unknown",): 1.0})
    monkeypatch.setattr(seq.bump_failed, "totals", {(): 3.0})
    monkeypatch.setattr(seq.refused_mark_writes, "totals", {("failed",): 2.0, ("written",): 5.0})
    text = _scrape(tmp_path)
    assert 'pipeshub_membership_resync_total' not in text, "the series budget has room for the two alert series only"
    assert _line(text, "pipeshub_membership_seq_bump_failed_total").endswith(" 3.0")
    assert _line(text, 'pipeshub_membership_refused_mark_total{result="failed"').endswith(" 2.0")


def test_a_real_refused_bump_reaches_the_scrape_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through the product's own counting: the counter the alert reads is the one the bump path increments."""
    import asyncio

    monkeypatch.setattr(seq.bump_failed, "totals", {})
    monkeypatch.setattr(seq.refused_mark_writes, "totals", {})
    store = seq.membership_seq()
    store.fail_bump = True  # type: ignore[attr-defined]
    asyncio.run(_bump_once())
    text = _scrape(tmp_path)
    assert _line(text, "pipeshub_membership_seq_bump_failed_total").endswith(" 1.0")
    assert _line(text, 'pipeshub_membership_refused_mark_total{result="failed"').endswith(" 1.0")  # no mark writer registered here


async def _bump_once() -> None:
    with contextlib.suppress(seq.MembershipFenceUnavailable):   # no mark writer is registered here, so the fence is unavailable
        async with seq.bump_before_write(["v1"]):
            pass


def test_every_outcome_the_code_counts_is_in_the_closed_label_set() -> None:
    import ast
    from pathlib import Path as P

    app = P(__file__).resolve().parents[3] / "app"
    counted: set[str] = set()
    for path in (app / "services/vector_db/membership.py", app / "services/vector_db/membership_seq.py", app / "events/events.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "inc" and "membership_resync" in ast.unparse(node.func):
                counted.update(a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str))
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "count" and node.args and isinstance(node.args[0], ast.Constant):
                counted.add(node.args[0].value)
    assert counted and counted <= seq.RESYNC_OUTCOMES, counted - seq.RESYNC_OUTCOMES


def test_every_pipeshub_series_the_indexing_alert_rules_read_is_served_by_the_exporter() -> None:
    import re
    from pathlib import Path as P

    rules = P(__file__).resolve().parents[5] / "deployment/monitoring/prometheus/indexing.rules.yml"
    named = set(re.findall(r"\b(pipeshub_[a-z_]+_total)\b", "\n".join(line for line in rules.read_text().splitlines() if not line.strip().startswith("#") and "expr:" in line)))
    assert named, "the rules name no series"
    assert named <= set(ox.SERIES), named - set(ox.SERIES)


def test_the_scrape_job_reads_the_port_the_exporter_defaults_to() -> None:
    from pathlib import Path as P

    scrape = (P(__file__).resolve().parents[5] / "deployment/monitoring/prometheus/indexing.scrape.yml").read_text()
    assert f"pipeshub-ai:{ox.DEFAULT_PORT}" in scrape


def _fresh_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counters as a process that has just started and counted nothing holds them."""
    for name, labels in (("membership_resync", sorted((o,) for o in seq.RESYNC_OUTCOMES)), ("bump_failed", [()]),
                         ("refused_mark_writes", sorted((r,) for r in seq.MARK_RESULTS))):
        monkeypatch.setattr(getattr(seq, name), "totals", dict.fromkeys(labels, 0.0))


def test_every_series_is_served_at_zero_before_its_first_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_counters(monkeypatch)
    text = _scrape(tmp_path)
    assert _line(text, "pipeshub_membership_seq_bump_failed_total").endswith(" 0.0")
    assert _line(text, 'pipeshub_membership_refused_mark_total{result="failed"').endswith(" 0.0")
    assert 'result="written"' not in text


def test_one_failure_after_healthy_scrapes_is_a_rise_the_alert_can_see(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fresh_counters(monkeypatch)
    seen = [_line(_scrape(tmp_path), 'pipeshub_membership_refused_mark_total{result="failed"').rsplit(" ", 1)[1]]
    seq.refused_mark_writes.inc("failed")
    seen.append(_line(_scrape(tmp_path), 'pipeshub_membership_refused_mark_total{result="failed"').rsplit(" ", 1)[1])
    assert seen == ["0.0", "1.0"], "the series must start at 0 so that increase() over the failure is 1, not 0"


def test_a_short_lived_job_hands_its_counters_to_the_services_exporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_METRICS_ENABLED", "true")
    monkeypatch.setenv("PIPESHUB_RUN_DIR", str(tmp_path))
    _fresh_counters(monkeypatch)
    seq.bump_failed.inc()
    seq.refused_mark_writes.inc("failed")
    assert ox.publish_counters_at_exit("scope_projection", seq.metrics_snapshot) is True
    # the job is gone (its snapshot was folded into the carry): a collector of the service still counts what it saw
    text = _text(ox.SignalCollector(tmp_path, cache_ttl=0, is_alive=lambda *_: False))
    assert _line(text, "pipeshub_membership_seq_bump_failed_total").endswith(" 1.0")
    assert _line(text, 'pipeshub_membership_refused_mark_total{result="failed"').endswith(" 1.0")


def test_a_short_lived_job_publishes_nothing_with_the_metrics_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_METRICS_ENABLED", raising=False)
    monkeypatch.setenv("PIPESHUB_RUN_DIR", str(tmp_path))
    assert ox.publish_counters_at_exit("scope_projection", seq.metrics_snapshot) is False
    assert not list(tmp_path.rglob("*.json"))


def test_scope_projection_publishes_its_counters_when_it_ends() -> None:
    from pathlib import Path as P

    text = (P(__file__).resolve().parents[3] / "app/scripts/scope_projection.py").read_text(encoding="utf-8-sig")
    assert 'platform_events.emit("job.exiting", service="scope_projection")' in text and "load_plugins(" in text


def test_a_job_exiting_hands_its_counters_to_the_services_exporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.plugins import load_plugins

    monkeypatch.setenv("PIPESHUB_METRICS_ENABLED", "true")
    monkeypatch.setenv("PIPESHUB_RUN_DIR", str(tmp_path))
    _fresh_counters(monkeypatch)
    seq.bump_failed.inc()
    host = load_plugins("scope_projection", ["app.plugins.telemetry"])
    try:
        platform_events.emit("job.exiting", service="scope_projection")
    finally:
        host.close()
    text = _text(ox.SignalCollector(tmp_path, cache_ttl=0, is_alive=lambda *_: False))
    assert _line(text, "pipeshub_membership_seq_bump_failed_total").endswith(" 1.0")


def test_the_counters_are_born_with_a_zero_for_every_series_they_can_have() -> None:
    fresh = seq._Counted(lambda *_a, **_k: None, [("a",), ("b",)])
    assert fresh.totals == {("a",): 0.0, ("b",): 0.0}
    assert set(seq.bump_failed.totals) >= {()}
    assert set(seq.refused_mark_writes.totals) >= {(r,) for r in seq.MARK_RESULTS}
    assert set(seq.membership_resync.totals) >= {(o,) for o in seq.RESYNC_OUTCOMES}
