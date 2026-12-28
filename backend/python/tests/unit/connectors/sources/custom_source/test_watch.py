"""What custom sources say about themselves: the log lines and labels name no person, organisation or client id; the push
routes are counted; the operators' exporter serves the series; the ten busiest sources are read from the log."""

from __future__ import annotations

import json
import logging

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.utils.logger  # noqa: F401 - installs the record factory that stamps the organisation on every line
from app.connectors.sources.custom_source import busiest, watch
from app.core.org_context import for_org
from app.plugins.telemetry import custom_source_series, ops_exporter

ORG, SOURCE, CREDENTIAL = "64b7f0c2a1d3e4f5a6b7c8d9", "src-1", "cred-1"
PERSONAL = ("Dana Smith", "dana@acme.com", ORG, "CLIENT-TICKET 42/7")


@pytest.fixture(autouse=True)
def _clean() -> None:
    watch.reset()


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=watch.logger.name)
    return caplog


def _written(record: logging.LogRecord) -> str:
    """Everything a formatter could put on the line."""
    return json.dumps([record.getMessage(), record.__dict__.get("_log_ctx"), record.__dict__.get("organization_id_hash")])


def _emit_all(source: str, credential: str) -> None:
    with for_org(ORG, job="test"):
        watch.log_write(source, credential, "items", [
            {"externalId": PERSONAL[3], "name": PERSONAL[0]},
            {"externalId": PERSONAL[1], "error": {"code": PERSONAL[1], "details": {"email": PERSONAL[1]}}},
            {"error": {"code": "stale_version"}},
        ], "120", 0.5)
        watch.log_sweep(source, PERSONAL[0], 1, 0, 0.1)
        watch.log_backlog(source, 3, 90000.0)


@pytest.mark.parametrize("value", PERSONAL[:2] + PERSONAL[3:])
def test_no_line_holds_a_name_an_address_or_a_client_id(lines, value: str) -> None:
    _emit_all(value, value)
    assert len(lines.records) == 3
    for record in lines.records:
        written = _written(record)
        assert not [p for p in PERSONAL if p in written], written


def test_no_line_holds_the_organisation(lines) -> None:
    other = logging.getLogger("app.custom_source.control")
    with for_org(ORG, job="test"), lines.at_level(logging.INFO, logger=other.name):
        other.info("a line of anybody")
    assert ORG in _written(lines.records[-1]), "the control: the platform does stamp the organisation"
    lines.clear()
    _emit_all(SOURCE, CREDENTIAL)
    for record in lines.records:
        assert ORG not in _written(record) and "organization_id_hash" not in record.__dict__


def test_labels_are_closed_sets() -> None:
    for value in PERSONAL:
        watch.refused(value)
        watch.place_waited(value, 1.0)
        with watch.request(value):
            pass
    values = {v for rows in watch.metrics_snapshot().values() for labels, _ in rows for v in labels}
    assert values <= set(watch.ROUTES) | watch.CODES
    assert [[["other"], float(len(PERSONAL))]] == watch.metrics_snapshot()[watch.REFUSALS]


def test_a_watched_route_counts_requests_refusals_and_time() -> None:
    router = APIRouter(prefix="/api/v1/connectors/{connectorId}/ingest", route_class=watch.WatchedRoute)

    @router.post("/items/access")
    async def refuse(connectorId: str) -> None:  # the path's name
        assert watch.metrics_snapshot()[watch.IN_WORK] == [[["items_access"], 1.0]]
        raise HTTPException(409, detail={"reasonCode": "source_paused"})

    app_ = FastAPI()
    app_.include_router(router)
    assert TestClient(app_).post(f"/api/v1/connectors/{SOURCE}/ingest/items/access").status_code == 409
    snapshot = watch.metrics_snapshot()
    assert [["items_access"], 1.0] in snapshot[watch.REQUESTS]
    assert snapshot[watch.REFUSALS] == [[["source_paused"], 1.0]]
    assert snapshot[watch.IN_WORK] == [[["items_access"], 0.0]]
    assert watch.route_of("/api/v1/connectors/{connectorId}/ingest") == "source"


def test_the_exporter_serves_every_series_a_process_writes(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, spec in custom_source_series.series(ops_exporter._g, ops_exporter._c).items():
        monkeypatch.setitem(ops_exporter.SERIES, name, spec)
    for route in watch.ROUTES:
        with watch.request(route):
            watch.place_waited(route, 0.1)
    for code in watch.CODES:
        watch.refused(code)
    with watch.timed_commit():
        watch.retried()
    watch.search_filter_refused()
    for name in (watch.UNSENT, watch.NOT_INDEXED_AGE, watch.EXPIRED_AGE, watch.CLOSED_WITHOUT_REASON,
                 watch.CHANGE_HEAD_AGE):
        watch.set_gauge(name, 7, 60)
    writer = ops_exporter.SnapshotWriter(tmp_path, "connectors", lambda: ({}, watch.metrics_snapshot()))
    assert writer.write()
    served = ops_exporter.SignalCollector(tmp_path, max_series=10_000)._merged_cached()
    snapshot = watch.metrics_snapshot()
    assert set(snapshot) == set(custom_source_series.series(ops_exporter._g, ops_exporter._c))
    assert {name: len(rows) for name, rows in snapshot.items()} == {name: len(served[name]) for name in snapshot}
    # One row per route, per problem code, or one row: nothing else multiplies, so the budget is these sets.
    per_route = {watch.REQUESTS, watch.REQUEST_SECONDS, watch.IN_WORK, watch.PLACE_WAIT_SECONDS}
    assert {name: len(rows) for name, rows in snapshot.items()} == {
        name: len(watch.ROUTES) if name in per_route else len(watch.CODES) if name == watch.REFUSALS else 1
        for name in snapshot
    }


def test_a_gauge_stops_when_it_is_no_longer_measured() -> None:
    watch.set_gauge(watch.EXPIRED_AGE, 7, -1)
    assert watch.EXPIRED_AGE not in watch.metrics_snapshot()


def test_nothing_is_published_with_the_exporter_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_METRICS_ENABLED", raising=False)
    assert custom_source_series.publish("connectors") is None


def test_the_ten_busiest_sources_are_read_from_the_log(lines) -> None:
    for i in range(12):
        watch.log_write(f"s{i}", CREDENTIAL, "items", [{}] * (i + 1) + [{"error": {"code": "too_deep"}}] * (i % 3), 1, 0)
    watch.log_backlog("s0", 500, 10)
    watch.log_backlog("s0", 7, 10)
    out = busiest.busiest([f"2026 - x - INFO - {r.getMessage()}" for r in lines.records] + ["another line"])
    assert [s for s, _ in out["writes"]][:2] == ["s11", "s10"] and len(out["writes"]) == 10
    assert dict(out["refusals"])["s11"] == 2 and "s0" not in dict(out["refusals"])
    assert out["backlog"] == [("s0", 7)]


@pytest.mark.parametrize("length", ["\u00b2", "9" * 5_000, None, "12"], ids=["superscript", "5000 digits", "absent", "plain"])
def test_the_line_of_a_finished_push_never_raises(length: str | None) -> None:
    watch.log_write("src", "cred", "items", [{}], length, 0.1)


def test_a_log_that_cannot_be_written_does_not_reach_the_push(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(watch.logger, "info", full)
    watch.log_write("src", "cred", "items", [{}], "12", 0.1)
