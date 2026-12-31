"""Each alert of custom sources fires and clears: the janitor task measures a bad store, then a repaired one, and the rule is
evaluated over what the process serves (no promtool on the build hosts; the evaluator is the one of the harness's alerts)."""

from __future__ import annotations

import ast
import asyncio
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.config.constants.arangodb import WAITING_RECORD_STATUSES
from app.connectors.sources.custom_source import watch, watch_task
from app.connectors.sources.custom_source.watch_task import CustomSourceWatchTask
from app.core import org_context
from app.services.graph_db.interface.graph_db_provider import WaitingRecordPage
from tests.cohesion.test_ob04_monitoring import _fires

RULES_FILE = Path(__file__).resolve().parents[7] / "deployment/monitoring/prometheus/custom-source.rules.yml"
RULES = {r["alert"]: r for g in yaml.safe_load(RULES_FILE.read_text())["groups"] for r in g["rules"]}
HOUR = 3_600_000
NOW = 1_000 * HOUR
END = 3_600.0


class _Store:
    """Two organisations; ``org-b`` has the source whose state the test sets."""

    def __init__(self) -> None:
        self.waiting: list[SimpleNamespace] = []
        self.expired: list[SimpleNamespace] = []
        self.unsent: list[object] = []
        self.head: int | None = None
        self.broken = False
        self.source: dict[str, object] = {}      # more of the source's own document

    async def get_all_orgs(self, **_: object) -> list[dict]:
        return [{"_key": "org-a"}, {"_key": "org-b"}]

    async def get_nodes_by_filters(self, collection: str, filters: dict, **options: object) -> list[dict]:
        assert org_context.peek().org_id == filters["orgId"] and options["raise_on_error"]
        if filters["orgId"] != "org-b":
            return []
        if collection == "apps":
            return [{"_key": "src", "orgId": "org-b", "type": "Custom Source", **self.source},
                    {"_key": "drv", "orgId": "org-b", "type": "DRIVE", "accessLimit": "NONE"}]
        raise AssertionError(f"the watch reads only the source list this way, not {collection}")

    async def get_waiting_record_page(
        self, org_id: str, connector_id: str, status: str, after_key: str | None, limit: int, **options: object,
    ) -> WaitingRecordPage:
        assert org_context.peek().org_id == org_id == "org-b" and connector_id == "src" and status in WAITING_RECORD_STATUSES
        assert options == {"count_foreign": False}
        if self.broken:
            raise RuntimeError("store down")
        rows = self.waiting if status == "QUEUED" else []
        start = 0 if after_key is None else int(after_key) + 1
        read = rows[start : start + limit]
        # A row of another organisation is read and left out, as one store does.
        return WaitingRecordPage([r for r in read if not r.get("foreign")], rows_read=len(read),
                                 last_key=f"{start + len(read) - 1:04d}" if read else None)

    async def page_expired(self, org_id: str, *_: object) -> SimpleNamespace:
        return SimpleNamespace(rows=self.expired if org_id == "org-b" else [])

    async def page_due(self, org_id: str, *_: object) -> SimpleNamespace:
        return SimpleNamespace(rows=self.unsent if org_id == "org-b" else [])

    async def change_log_head(self, org_id: str) -> int | None:
        assert org_context.peek().org_id == org_id
        return self.head if org_id == "org-b" else None


@pytest.fixture(autouse=True)
def _clean() -> None:
    watch.reset()


async def _run(task: CustomSourceWatchTask, store: _Store, now: int = NOW):  # noqa: ANN202
    ctx = SimpleNamespace(graph_provider=store, now_ms=now, logger=logging.getLogger("test"))
    return await task.run_batch(ctx)


def _alert(name: str) -> bool:
    """Whether the rule fires, had Prometheus scraped the current values for the last hour."""
    series = {}
    for metric, rows in watch.metrics_snapshot().items():
        for labels, value in rows:
            key = (("__name__", metric), *(("l", v) for v in labels))
            series[key] = [(i * 30.0, value) for i in range(121)]
    return _fires(RULES[name], series, END)


def _record(age_hours: float, **fields: object) -> dict:
    return {"createdAtTimestamp": NOW - int(age_hours * HOUR), **fields}


async def test_an_item_not_indexed_for_a_day_alerts_until_it_is() -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    # Queued again a minute ago by a sweep, and never indexed: it has waited since it was made.
    store.waiting = [_record(1), _record(25, queuedAtTimestamp=NOW - 60_000)]
    await _run(task, store)
    assert _alert("CustomSourceItemNotIndexed")
    store.broken = True
    assert (await _run(task, store)).failed == 1
    assert _alert("CustomSourceItemNotIndexed"), "a failed read clears nothing"
    store.broken = False
    store.waiting = [
        _record(23), _record(99, isDeleted=True),
        _record(99, lastIndexTimestamp=NOW - 50 * HOUR, queuedAtTimestamp=NOW - HOUR),     # changed an hour ago
    ]
    await _run(task, store)
    assert not _alert("CustomSourceItemNotIndexed")


async def test_a_source_closed_without_a_reason_alerts_until_the_reason_is_there() -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    for fields, alerts in (
        ({}, False), ({"accessLimit": "CREATOR"}, False), ({"accessLimit": "NONE"}, True),
        ({"accessLimit": "NONE", "accessCheckPending": True}, False),
        ({"accessLimit": "NONE", "accessCheckPending": True, "closedForResync": False, "resyncRequired": False}, False),
        ({"accessLimit": "NONE", "accessCheckPending": True, "closedForResync": True}, True),
        ({"accessLimit": "NONE", "accessCheckPending": True, "resyncRequired": True}, True),
        ({"accessLimit": "NONE", "closedForResync": False, "resyncRequired": False, "resyncReason": None}, True),
        ({"accessLimit": "NONE", "closedForResync": True, "resyncReason": "restore"}, False),
        ({"accessLimit": "NONE", "closedForResync": True}, True),
        ({"accessLimit": "NONE", "resyncRequired": True}, True),
        ({"accessLimit": "NONE", "status": "DELETING"}, False),
    ):
        store.source = fields
        await _run(task, store)
        assert _alert("CustomSourceClosedWithoutReason") is alerts, fields


def test_a_closing_that_failed_alerts_and_names_the_source(caplog: pytest.LogCaptureFixture) -> None:
    before = watch.metrics_snapshot()[watch.CLOSE_FAILED][0][1]
    with caplog.at_level("ERROR", logger=watch.logger.name):
        watch.close_failed("src-1")
    after = watch.metrics_snapshot()[watch.CLOSE_FAILED][0][1]
    assert (before, after) == (0, 1)
    assert "source=src-1" in caplog.text
    steady = {(("__name__", watch.CLOSE_FAILED),): [(i * 30.0, after) for i in range(121)]}
    risen = {(("__name__", watch.CLOSE_FAILED),): [(i * 30.0, before if i < 110 else after) for i in range(121)]}
    assert _fires(RULES["CustomSourceCloseFailed"], risen, END)
    assert not _fires(RULES["CustomSourceCloseFailed"], steady, END)


async def test_an_indexed_item_queued_again_has_waited_since_it_first_went_in_line() -> None:
    store = _Store()
    store.waiting = [_record(500, lastIndexTimestamp=NOW - 400 * HOUR, firstQueuedAt=NOW - 216 * HOUR,
                             queuedAtTimestamp=NOW - 1_000)]     # a sweep queued it again just now
    await _run(CustomSourceWatchTask(rows=store), store)
    assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], 216 * 3600.0]]


async def test_waiting_items_past_one_page_are_all_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch_task, "_PAGE", 2)
    store = _Store()
    # A whole page of another organisation's rows does not end the walk.
    store.waiting = [_record(1), _record(2), _record(900, foreign=True), _record(900, foreign=True), _record(30)]
    await _run(CustomSourceWatchTask(rows=store), store)
    assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], 30 * 3600.0]]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError], ids=["no organisation list", "run timed out"])
async def test_a_run_that_ends_early_serves_the_last_values_again(monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]) -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    store.waiting = [_record(72)]
    clock = [1_000.0]
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    await _run(task, store)

    async def fails(**_: object) -> list:
        raise failure

    store.get_all_orgs = fails
    for _ in range(4):                       # longer than a value lives without being set again
        clock[0] += task.interval_seconds
        with pytest.raises(failure):
            await _run(task, store)
    assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], 72 * 3600.0]]


@pytest.mark.parametrize("source", [{"isActive": False}, {"status": "DELETING"}], ids=["paused", "being deleted"])
async def test_a_paused_or_deleting_source_does_not_alert_for_its_waiting_items(source: dict) -> None:
    store = _Store()
    store.source, store.waiting = source, [_record(72)]
    await _run(CustomSourceWatchTask(rows=store), store)
    assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], 0.0]]


async def test_a_source_that_takes_its_share_is_cut_and_said_so_and_lowers_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    store.waiting = [_record(72)]
    await _run(task, store)
    monkeypatch.setattr(watch_task, "_PAGE", 1)
    monkeypatch.setattr(watch_task, "_SOURCE_SECONDS", -1.0)
    store.waiting = [_record(1), _record(99)]
    with caplog.at_level(logging.WARNING, logger="test"):
        assert (await _run(task, store)).failed == 1
    assert "source src was cut after 1 items" in caplog.text
    assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], 72 * 3600.0]]


async def test_a_run_that_is_cut_off_keeps_what_it_has_read() -> None:
    """A higher value counts at once; one the run did not get to is served as before."""
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    store.waiting = [_record(30)]
    await _run(task, store)

    async def fails(org: str) -> None:
        if org == "org-b":
            raise asyncio.CancelledError

    store.change_log_head = fails
    for hours, shown in ((99, 99), (1, 99)):
        store.waiting = [_record(hours)]
        with pytest.raises(asyncio.CancelledError):
            await _run(task, store)
        assert watch.metrics_snapshot()[watch.NOT_INDEXED_AGE] == [[[], shown * 3600.0]]


async def test_a_run_that_is_cut_off_says_it_did_not_finish(caplog: pytest.LogCaptureFixture) -> None:
    store = _Store()

    async def fails(**_: object) -> list:
        raise asyncio.CancelledError

    store.get_all_orgs = fails
    with caplog.at_level(logging.WARNING, logger="test"), pytest.raises(asyncio.CancelledError):
        await _run(CustomSourceWatchTask(rows=store), store)
    assert "did not finish" in caplog.text


async def test_an_expired_row_left_for_two_days_alerts_until_it_is_gone() -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    store.expired = [SimpleNamespace(expires_at=NOW - 49 * HOUR)]
    await _run(task, store)
    assert _alert("CustomSourceExpiredRowsNotRemoved")
    store.expired = [SimpleNamespace(expires_at=NOW - 47 * HOUR)]
    await _run(task, store)
    assert not _alert("CustomSourceExpiredRowsNotRemoved")


async def test_a_change_log_head_that_stays_for_half_an_hour_alerts_until_it_moves() -> None:
    store = _Store()
    task = CustomSourceWatchTask(rows=store)
    store.head = 5
    await _run(task, store)
    await _run(task, store, NOW + HOUR // 4)
    assert not _alert("ChangeLogHeadStuck")
    await _run(task, store, NOW + HOUR)
    assert _alert("ChangeLogHeadStuck")
    store.head = 9
    await _run(task, store, NOW + HOUR + 1)
    assert not _alert("ChangeLogHeadStuck")


async def test_the_unsent_events_of_every_organisation_are_counted() -> None:
    store = _Store()
    store.unsent = [1, 2, 3]
    await _run(CustomSourceWatchTask(rows=store), store)
    assert watch.metrics_snapshot()[watch.UNSENT] == [[[], 3.0]]


def test_a_refused_search_filter_alerts_and_clears() -> None:
    rule = RULES["SearchFilterRefused"]
    key = (("__name__", watch.FILTER_REFUSED),)
    watch.search_filter_refused()
    assert watch.metrics_snapshot()[watch.FILTER_REFUSED] == [[[], 1.0]]
    series = {key: [(i * 30.0, 0.0 if i < 20 else 1.0) for i in range(121)]}
    assert _fires(rule, series, 11 * 60.0)
    assert not _fires(rule, series, 9 * 60.0), "quiet before it"
    assert not _fires(rule, series, 60 * 60.0), "quiet once no new one was refused for the window"


APP = RULES_FILE.parents[3] / "backend/python/app"


def test_every_alerted_metric_is_raised_by_code_a_service_runs() -> None:
    """What a command counts is gone with its process before anything reads it, so an alert on it cannot fire."""
    constants = {value: name for name, value in vars(watch).items() if name.isupper() and isinstance(value, str)}
    modules = {path: path.read_text(encoding="utf-8-sig") for path in APP.rglob("*.py")}
    # Commands read their arguments; the two named here define and serve the series.
    services = [text for path, text in modules.items()
                if "argparse" not in text and path.name not in ("watch.py", "custom_source_series.py")]
    functions = [node for node in ast.parse((APP / "connectors/sources/custom_source/watch.py").read_text()).body
                 if isinstance(node, ast.FunctionDef)]

    for metric in {m for rule in RULES.values() for m in re.findall(r"pipeshub_\w+", rule["expr"])}:
        constant = constants[metric]
        counting = [f.name for f in functions if any(
            isinstance(node, ast.AugAssign) and constant in {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
            for node in ast.walk(f))]
        raised = re.compile("|".join([rf"watch\.{constant}\b", *(rf"\b{name}\(" for name in counting)]))
        assert any(raised.search(text) for text in services), f"nothing a service runs raises {metric}"


def test_every_alert_has_its_runbook_entry() -> None:
    text = (RULES_FILE.parents[3] / "docs/custom-source-operations.md").read_text()
    for rule in RULES.values():
        section = rule["annotations"]["description"].split('"')[-2]
        assert f"### {section}" in " ".join(text.split("\n")) or f"### {section}\n" in text, rule["alert"]


def test_every_compose_run_of_the_page_replaces_the_entrypoint() -> None:
    # The service's entrypoint ignores the command it is given and starts the whole application.
    text = (RULES_FILE.parents[3] / "docs/custom-source-operations.md").read_text()
    runs = [line for line in text.splitlines() if line.startswith("docker compose run ")]
    assert runs and all(" --entrypoint python pipeshub-ai -m " in line for line in runs), runs
