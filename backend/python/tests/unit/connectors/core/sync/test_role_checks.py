"""The check which person roles a connector's records carry starts by itself (``role_checks.py``): when a sync ends, and
by a pass that finds the connectors no sync end reaches. It leaves the store alone once every connector is checked, keeps
few connectors under way, waits longer after each failure in a row, and ends with the service.
Pure Python: the store is a stub that keeps each connector's pages and counts what it is asked."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.connector.connector_service import (
    ConnectorSyncSkippedError,
)
from app.connectors.core.sync import role_checks
from app.connectors.core.sync.role_checks import (
    check_roles_after_sync,
    check_unchecked_connectors,
    check_unchecked_connectors_forever,
    stop_role_checks,
)
from app.connectors.core.sync.sync_runner import run_sync_task
from app.core.org_context import current_org_id
from app.modules.retrieval.record_query import role_carriers
from app.services.graph_db.common.utils import role_carriers_version
from tests.support.log_capture import assert_text_free, failure_line, logged_line

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_LOG = logging.getLogger("test.role_checks")
_Work = role_carriers._Backfills  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
async def work(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Work]:
    monkeypatch.setattr(role_carriers, "_backfills", role_carriers._Backfills())  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(role_carriers, "PAGE_PAUSE_SECONDS", 0.0)
    current = role_carriers._backfills  # pyright: ignore[reportPrivateUsage]
    yield current
    if current.worker is not None and not current.worker.done():
        current.worker.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await current.worker


class _Store:
    """``apps`` by organization, each with the pages its check still needs; 0 is checked."""

    def __init__(self, apps: dict[str, dict[str, int]], *, paused: frozenset[str] = frozenset()) -> None:
        self.apps = apps
        self.paused = paused
        self.asked: list[tuple[str, ...]] = []
        self.failing: set[str] = set()
        self.orgs_bound: set[tuple[str, str | None]] = set()

    def serves(self, method: str) -> bool:
        return hasattr(self, method)

    async def get_all_orgs(self, **_: object) -> list[dict[str, str]]:
        self.asked.append(("get_all_orgs",))
        return [{"_key": org} for org in self.apps]

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, raise_on_error: bool = False) -> list[dict[str, Any]]:
        self.asked.append(("get_org_apps", org_id))
        if org_id in self.failing:
            raise ConnectionError("store down")
        return [{"_key": app, "isActive": app not in self.paused,
                 "roleCarriersVersion": None if pages else role_carriers_version()}
                for app, pages in self.apps[org_id].items() if not active_only or app not in self.paused]

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        self.asked.append(("get_role_carriers", org_id, *app_ids))
        return {a: None if self.apps[org_id][a] else frozenset() for a in app_ids if a in self.apps[org_id]}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        self.asked.append(("page", org_id, app_id))
        self.orgs_bound.add((org_id, current_org_id()))
        if app_id in self.failing:
            raise ConnectionError("bolt closed by 10.0.0.7")
        if app_id not in self.apps[org_id]:
            return True  # no such connector any more
        self.apps[org_id][app_id] = max(0, self.apps[org_id][app_id] - 1)
        return self.apps[org_id][app_id] == 0

    def pages(self) -> list[str]:
        return [a[2] for a in self.asked if a[0] == "page"]


async def _until(holds: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not holds():  # noqa: ASYNC110 - the work under test has no event to wait for
            await asyncio.sleep(0)


async def _settled(work: _Work) -> None:
    await _until(lambda: not role_checks._started and (work.worker is None or work.worker.done()))  # pyright: ignore[reportPrivateUsage]


def _connector(run_sync: Any, org_id: str = "org") -> MagicMock:  # noqa: ANN401
    connector = MagicMock()
    connector.run_sync = run_sync
    connector.data_entities_processor.org_id = org_id
    return connector


def _run_store(pages: int) -> AsyncMock:
    store = _Store({"org": {"jira": pages}})
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": "jira", "status": "SYNCING"})
    graph.get_role_carriers = store.get_role_carriers
    graph.backfill_role_carriers = store.backfill_role_carriers
    graph.store = store
    return graph


async def _ok() -> None:
    return None


async def _boom() -> None:
    raise RuntimeError("site down")


async def _skip() -> None:
    raise ConnectorSyncSkippedError("DESKTOP_OFFLINE")


@pytest.mark.parametrize("run_sync", [_ok, _boom, _skip])
async def test_a_sync_that_ended_starts_the_check_of_its_connector(run_sync: Any, work: _Work) -> None:  # noqa: ANN401
    graph = _run_store(pages=2)
    with contextlib.suppress(RuntimeError):
        await run_sync_task(_connector(run_sync), "jira", graph, _LOG)
    await _settled(work)
    # A run that failed or was skipped leaves the connector to the pass.
    assert graph.store.pages() == (["jira", "jira"] if run_sync is _ok else [])


async def test_a_sync_of_a_checked_connector_reads_once_and_starts_nothing(work: _Work) -> None:
    graph = _run_store(pages=0)
    for _ in range(3):
        await run_sync_task(_connector(_ok), "jira", graph, _LOG)
        await _settled(work)
    assert graph.store.asked == [("get_role_carriers", "org", "jira")] * 3 and work.worker is None


async def test_the_run_does_not_wait_for_the_check(work: _Work) -> None:
    graph, release = _run_store(pages=1), asyncio.Event()

    async def page(org_id: str, app_id: str, *, limit: int = 500) -> bool:
        await release.wait()
        return True

    graph.backfill_role_carriers = page
    await asyncio.wait_for(run_sync_task(_connector(_ok), "jira", graph, _LOG), 5)
    release.set()
    await _settled(work)


async def test_without_an_organization_nothing_starts(work: _Work) -> None:
    check_roles_after_sync(AsyncMock(), None, "jira")
    assert not role_checks._started and work.worker is None  # pyright: ignore[reportPrivateUsage]


async def test_the_pass_checks_what_no_sync_end_reaches_each_in_its_own_organization(work: _Work) -> None:
    store = _Store({"a": {"collection": 1, "paused": 2, "done": 0}, "b": {"old": 1}}, paused=frozenset({"paused"}))
    assert await check_unchecked_connectors(store, _LOG) == {}  # type: ignore[arg-type]
    await _settled(work)
    assert sorted(store.pages()) == ["collection", "old", "paused", "paused"]
    assert store.orgs_bound == {("a", "a"), ("b", "b")}


async def test_once_all_are_checked_a_pass_is_one_read_per_organization(work: _Work) -> None:
    store = _Store({org: {f"{org}-{n}": 0 for n in range(50)} for org in ("a", "b", "c")})
    await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    assert store.asked == [("get_all_orgs",), ("get_org_apps", "a"), ("get_org_apps", "b"), ("get_org_apps", "c")]
    assert work.worker is None


async def test_a_store_that_keeps_no_roles_is_not_asked(work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store({"org": {"jira": 1}})
    monkeypatch.setattr(store, "serves", lambda method: method != "backfill_role_carriers")
    assert await check_unchecked_connectors(store, _LOG) == {}  # type: ignore[arg-type]
    assert not store.asked and work.worker is None


async def test_the_pass_keeps_few_under_way_and_goes_on_until_all_are_checked(work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store({org: {f"{org}-{n}": 3 for n in range(40)} for org in ("a", "b")})
    begun: set[str] = set()
    most = 0
    page = store.backfill_role_carriers

    async def counted(org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        nonlocal most
        begun.add(app_id)
        done = await page(org_id, app_id, limit=limit)
        most = max(most, len(begun))
        if done:
            begun.discard(app_id)
        return done

    monkeypatch.setattr(store, "backfill_role_carriers", counted)
    async with asyncio.timeout(10):
        await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    await _settled(work)
    assert not any(pages for apps in store.apps.values() for pages in apps.values()) and len(store.pages()) == 240
    # The queued ones and the one being paged.
    assert most <= role_checks.MAX_UNDER_WAY + 1


async def test_a_check_that_keeps_failing_waits_longer_each_time_and_logs_one_line(
    work: _Work, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    now = 1_000_000.0
    clock = MagicMock()
    clock.monotonic = lambda: now
    monkeypatch.setattr(role_carriers, "time", clock)
    store = _Store({"org": {"jira": 1}})
    store.failing.add("jira")
    tries: list[float] = []
    with caplog.at_level(logging.WARNING):
        for _ in range(12 * 12):  # twelve hours of passes
            before = len(store.pages())
            await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
            await _settled(work)
            if len(store.pages()) > before:
                tries.append(now)
            now += role_checks.CHECK_INTERVAL_S
    waits = [round((b - a) / 60) for a, b in zip(tries, tries[1:], strict=False)]
    assert waits[:5] == [5, 10, 20, 40, 60] and set(waits[5:]) == {60}
    logged_line(caplog.records, logging.WARNING, "backfill page failed app=jira", "ConnectionError")
    assert_text_free(caplog.records, "10.0.0.7")
    # It works again: checked at the next try, and a later failure is told anew.
    store.failing.clear()
    now += role_carriers.MAX_RETRY_AFTER_SECONDS
    await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    await _settled(work)
    assert store.apps == {"org": {"jira": 0}} and not work.failures


async def test_a_failing_connector_that_is_deleted_is_forgotten(work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_000_000.0
    clock = MagicMock()
    clock.monotonic = lambda: now
    monkeypatch.setattr(role_carriers, "time", clock)
    store = _Store({"org": {"jira": 1, "linear": 1}})
    store.failing.add("jira")
    await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    await _settled(work)
    assert set(work.failures) == {("org", "jira")}
    del store.apps["org"]["jira"]
    store.apps["org"]["linear"] = 1
    now += 2 * role_carriers.MAX_RETRY_AFTER_SECONDS
    await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    await _settled(work)
    assert not work.failures and not work.retry_at


async def test_a_connector_deleted_while_it_is_checked_ends_its_check(work: _Work) -> None:
    store = _Store({"org": {"jira": 1000, "linear": 3}})
    await check_unchecked_connectors(store, _LOG)  # type: ignore[arg-type]
    await _until(lambda: len(store.pages()) >= 4)
    del store.apps["org"]["jira"]
    await _settled(work)
    assert store.apps == {"org": {"linear": 0}} and not work.queue and not work.failures
    assert store.pages().count("jira") <= 4


async def test_an_organization_that_cannot_be_read_does_not_hold_the_others_up_and_is_told_once(
    work: _Work, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    store = _Store({"a": {"jira": 1}, "b": {"linear": 1}})
    store.failing.add("a")
    passes = 0

    async def sleep(seconds: float) -> None:
        nonlocal passes
        await asyncio.wait_for(asyncio.shield(_settled(work)), 5)
        passes += 1
        if passes == 5:
            store.failing.clear()
        if passes == 7:
            raise asyncio.CancelledError

    monkeypatch.setattr(role_checks, "asyncio", MagicMock(sleep=sleep))
    with caplog.at_level(logging.WARNING), pytest.raises(asyncio.CancelledError):
        await check_unchecked_connectors_forever(store, _LOG)  # type: ignore[arg-type]
    assert store.apps == {"a": {"jira": 0}, "b": {"linear": 0}}
    failure_line(caplog.records, "role_checks.failed", "unavailable", logging.WARNING, "store down")
    assert len(caplog.records) == 1


async def test_the_pass_ends_when_it_is_cancelled_while_it_waits_for_room(work: _Work, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(role_checks, "CHECK_INTERVAL_S", 0.0)
    store = _Store({"org": {f"c{n}": 1_000_000 for n in range(40)}})
    task = asyncio.get_running_loop().create_task(check_unchecked_connectors_forever(store, _LOG))  # type: ignore[arg-type]
    await _until(lambda: len(work.queue) >= role_checks.MAX_UNDER_WAY)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    await role_carriers.stop_role_carrier_backfills()
    assert work.worker is not None and work.worker.done()


async def test_nothing_runs_on_after_the_checks_are_stopped(work: _Work) -> None:
    """One check still reads whether its connector is checked, another one's pages are read: both end before the stop returns."""
    store = _Store({"org": {"jira": 1_000_000, "slow": 1}})
    reading, read = asyncio.Event(), store.get_role_carriers

    async def get_role_carriers(org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        if app_ids == ["slow"]:
            reading.set()
            await asyncio.Event().wait()
        return await read(org_id, app_ids)

    store.get_role_carriers = get_role_carriers  # type: ignore[method-assign]
    for app in ("jira", "slow"):
        check_roles_after_sync(store, "org", app)  # type: ignore[arg-type]
    await asyncio.wait_for(reading.wait(), 5)
    await _until(lambda: len(store.pages()) > 2)
    await asyncio.wait_for(stop_role_checks(), 5)
    assert not role_checks._started  # pyright: ignore[reportPrivateUsage]
    assert work.worker is not None and work.worker.done()
