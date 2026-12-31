"""A restart inside the lease TTL: the start-up sweep skips a run whose lease still looks live, and that lease can be the dead
process's own. On one process nothing else frees the run (the boot resume skips it for the same lease, and the periodic stale
repair runs only with several processes), so the connector would stay "syncing", refuse every sync and lose the full sync it
owed. ``recheck_skipped_sync_state`` looks again once the lease could have expired.

The leases are a fake whose expiry follows a clock that the recheck's own sleep moves, so a TTL passes in no real time.
"""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.core.org_context import current_org_id
from tests.support.org_partitioned_graph import ArangoLikeGraph, PgLikeGraph

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_LOG = logging.getLogger("test.recheck")
TTL = 45
PAUSE = TTL + 2
ORGS = [{"_key": "a", "isActive": True}, {"_key": "b", "isActive": True}]


def _cas(graph, partition: str | None, key: str, updates: dict, expected: dict) -> bool:
    """``update_node_fields_if_match`` as the stores run it: a None expected means absent, a None update removes the field."""
    doc = next((d for o, d in graph.apps if (partition is None or o == partition) and d["_key"] == key), None)
    if doc is None or any(doc.get(f) != v for f, v in expected.items()):
        return False
    doc.update(updates)
    for k in [k for k, v in doc.items() if v is None]:
        del doc[k]
    graph.cas_writes.append(key)
    return True


class CasPgLikeGraph(PgLikeGraph):
    cas_writes: list[str]

    async def update_node_fields_if_match(self, key, collection, updates, expected, transaction=None, **_) -> bool:
        return _cas(self, current_org_id(), key, updates, expected)


class CasArangoLikeGraph(ArangoLikeGraph):
    cas_writes: list[str]

    async def update_node_fields_if_match(self, key, collection, updates, expected, transaction=None, **_) -> bool:
        return _cas(self, None, key, updates, expected)


BOTH = pytest.mark.parametrize("graph_cls", [CasPgLikeGraph, CasArangoLikeGraph])


def _graph(graph_cls, apps: dict[str, list[dict]]):
    graph = graph_cls(ORGS, apps)
    graph.cas_writes = []
    return graph


def _doc(graph, key: str) -> dict:
    return next(d for _, d in graph.apps if d["_key"] == key)


def _running(key: str, org: str = "a", status: str = "FULL_SYNCING", **extra: object) -> dict:
    return {"_key": key, "status": status, "isLocked": status == "FULL_SYNCING", "orgId": org,
            "updatedAtTimestamp": 1_000, ConnectorStateKeys.LAST_SYNC_STARTED_AT: 900, **extra}


class FailsLikeTheStore:
    """A read that fails as Neo4j and Arango fail it: logged and answered [] unless ``raise_on_error`` (``org_jobs.for_each_org``,
    ``neo4j_provider.get_nodes_by_field_in``). ``field`` limits it to one field's reads; ``times`` to the next n of them."""

    def __init__(self, real: Callable[..., Awaitable[list[dict]]], *, times: int = 1, field: str | None = None) -> None:
        self.real, self.left, self.field = real, times, field

    async def __call__(self, collection: str, field_name: str, *args: object, raise_on_error: bool = False, **kwargs: object) -> list[dict]:
        if self.left and (self.field is None or field_name == self.field):
            self.left -= 1
            if raise_on_error:
                raise RuntimeError("graph read failed")
            return []
        return await self.real(collection, field_name, *args, raise_on_error=raise_on_error, **kwargs)


def _org_list_fails_like_the_store(graph, times: int = 1) -> None:
    real, left = graph.get_all_orgs, [times]

    async def orgs(*args: object, raise_on_error: bool = False, **kwargs: object) -> list[dict]:
        if left[0]:
            left[0] -= 1
            if raise_on_error:
                raise RuntimeError("org list failed")
            return []
        return await real(*args, raise_on_error=raise_on_error, **kwargs)

    graph.get_all_orgs = orgs


def _read_fails_on_pass_two(graph, field: str) -> list[str]:
    """``field``'s read fails as the store fails it, in org a on its second call only (the second pass), so the failure cannot
    land on org b and hide the case. Returns org a's calls of that read."""
    real, calls = graph.get_nodes_by_field_in, []

    async def read(collection: str, field_name: str, *args: object, raise_on_error: bool = False, **kwargs: object) -> list[dict]:
        if field_name == field and current_org_id() == "a":
            calls.append(field_name)
            if len(calls) == 2:
                if raise_on_error:
                    raise RuntimeError("graph read failed")
                return []
        return await real(collection, field_name, *args, raise_on_error=raise_on_error, **kwargs)

    graph.get_nodes_by_field_in = read
    return calls


def _locked_only(key: str, status: str = "IDLE") -> dict:
    return {"_key": key, "status": status, "isLocked": True, "orgId": "a", "updatedAtTimestamp": 1_000}


class Leases:
    """Lease keys with an expiry on a clock that only ``sleep`` moves, as Redis expires them on its own clock."""

    reports_liveness = True

    def __init__(self, ttl_sec: int = TTL) -> None:
        self.ttl_sec = ttl_sec
        self.now = 0.0
        self.expires: dict[str, float] = {}
        self.renewing: set[str] = set()
        self.peek_error: Exception | None = None
        self.on_peek: Callable[[], None] | None = None
        self.here: set[str] = set()
        self.here_errors = 0
        self.sleeps: list[float] = []
        self.stops: dict[str, int] = {}
        self.stops_error: Exception | None = None

    def hold(self, cid: str, ttl: float | None = None) -> None:
        self.expires[cid] = self.now + (self.ttl_sec if ttl is None else ttl)

    def is_running_here(self, cid: str) -> bool:
        if self.here_errors:
            self.here_errors -= 1
            raise RuntimeError("cannot say")
        return cid in self.here

    async def peek_many(self, ids) -> set[str]:
        if self.peek_error is not None:
            error, self.peek_error = self.peek_error, None
            raise error
        if self.on_peek is not None:
            self.on_peek()
        return {cid for cid in ids if self.expires.get(cid, -1) > self.now}

    async def recorded_stops(self, ids) -> dict[str, int]:
        if self.stops_error is not None:
            error, self.stops_error = self.stops_error, None
            raise error
        return {cid: self.stops[cid] for cid in ids if cid in self.stops}

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        for cid in self.renewing:
            self.hold(cid)


async def _detached(work: Callable[[], Awaitable[object]], leases: Leases) -> object:
    """Run as ``_post_startup`` runs it (spawn_detached: nothing bound), with the coordinator installed and the drain wake stubbed."""
    with patch("app.connectors_main.get_coordinator", return_value=leases), \
            patch("app.connectors_main._wake_queued_start", AsyncMock()) as wake:
        result = await asyncio.get_running_loop().create_task(work(), context=contextvars.Context())
        await asyncio.sleep(0)
    _detached.wake = wake  # type: ignore[attr-defined]
    return result


async def _boot_and_recheck(graph, leases: Leases) -> set[str]:
    from app.connectors_main import recheck_skipped_sync_state, reset_stale_sync_state

    async def run() -> set[str]:
        skipped = await reset_stale_sync_state(graph, _LOG)
        _boot_and_recheck.after_boot = {d["_key"]: d["status"] for _, d in graph.apps}  # type: ignore[attr-defined]
        if skipped:
            await recheck_skipped_sync_state(graph, _LOG, skipped, leases.ttl_sec, sleep=leases.sleep)
        return skipped

    return await _detached(run, leases)  # type: ignore[return-value]


async def _recheck(graph, leases: Leases, ids: set[str]) -> None:
    from app.connectors_main import recheck_skipped_sync_state

    await _detached(lambda: recheck_skipped_sync_state(graph, _LOG, ids, leases.ttl_sec, sleep=leases.sleep), leases)


class TestARestartInsideTheLeaseTtl:
    @BOTH
    async def test_a_dead_holders_run_is_reset_once_its_lease_has_expired(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.hold("c1")              # the process that died left it; nobody renews it

        assert await _boot_and_recheck(graph, leases) == {"c1"}

        assert _boot_and_recheck.after_boot["c1"] == "FULL_SYNCING", "the boot pass reset it: the case is not tested"
        d = _doc(graph, "c1")
        # Queued for the drain with the full sync it owed: no boot follows this pass, and the drain re-issues only a QUEUED row.
        assert (d["status"], d["isLocked"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.PENDING_RESYNC],
                d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (AppStatus.QUEUED.value, False, True, True, SyncRunOutcome.FAILED.value)
        assert leases.sleeps == [PAUSE]
        assert [c.args[2:] for c in _detached.wake.await_args_list] == [(["c1"], "a")]

    @BOTH
    async def test_a_dead_incremental_run_is_reset_without_owing_a_full_sync(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1", status="SYNCING")]})
        leases = Leases()
        leases.hold("c1")

        await _boot_and_recheck(graph, leases)

        d = _doc(graph, "c1")
        assert d["status"] == AppStatus.QUEUED.value and d[ConnectorStateKeys.PENDING_RESYNC] is True
        assert ConnectorStateKeys.PENDING_FULL_SYNC not in d

    @BOTH
    async def test_a_holder_that_is_still_renewing_keeps_its_run(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.hold("c1")
        leases.renewing.add("c1")

        await _boot_and_recheck(graph, leases)

        assert _doc(graph, "c1")["status"] == "FULL_SYNCING"
        assert graph.cas_writes == []
        assert len(leases.sleeps) == 600 // PAUSE, "it stopped looking before the window ended"

    @BOTH
    async def test_the_recheck_touches_only_what_the_boot_pass_skipped(self, graph_cls) -> None:
        """c2 was reset by the boot pass and is running again by the time the recheck looks (a new run, with no lease in this
        fake): the recheck must not take it for the dead run."""
        graph = _graph(graph_cls, {"a": [_running("c1"), _running("c2")]})
        leases = Leases()
        leases.hold("c1")

        async def c2_starts_again() -> None:
            _doc(graph, "c2").update(status="SYNCING", updatedAtTimestamp=5_000)

        sleep = leases.sleep

        async def sleep_then_start(seconds: float) -> None:
            await c2_starts_again()
            await sleep(seconds)

        leases.sleep = sleep_then_start  # type: ignore[method-assign]
        await _boot_and_recheck(graph, leases)

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert _doc(graph, "c2")["status"] == "SYNCING"
        assert graph.cas_writes == ["c1"]

    @BOTH
    async def test_a_lease_written_with_a_longer_ttl_is_looked_at_again(self, graph_cls) -> None:
        """The process that died may have run with a longer TTL than this one: one look at TTL + 2 s would find it still live."""
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.hold("c1", ttl=3 * PAUSE - 1)

        await _boot_and_recheck(graph, leases)

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert leases.sleeps == [PAUSE, PAUSE, PAUSE]

    @BOTH
    async def test_a_run_that_started_since_the_read_is_not_overwritten(self, graph_cls) -> None:
        """The old lease expires, a new run takes the connector between the recheck's read and its write."""
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.on_peek = lambda: _doc(graph, "c1").update(
            status="SYNCING", updatedAtTimestamp=9_000, **{ConnectorStateKeys.LAST_SYNC_STARTED_AT: 9_000})

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.LAST_SYNC_STARTED_AT]) == ("SYNCING", 9_000)
        assert ConnectorStateKeys.LAST_SYNC_OUTCOME not in d
        assert len(leases.sleeps) == 1, "the run that took the connector is not the dead one: nothing is left to look at"

    @BOTH
    async def test_skipped_runs_in_two_orgs_are_each_reset_under_their_own_org(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("ca", "a")], "b": [_running("cb", "b"), {"_key": "idle-b", "status": "IDLE", "orgId": "b"}]})
        leases = Leases()
        leases.hold("ca")
        leases.hold("cb")

        assert await _boot_and_recheck(graph, leases) == {"ca", "cb"}

        assert _doc(graph, "ca")["status"] == _doc(graph, "cb")["status"] == AppStatus.QUEUED.value
        assert _doc(graph, "idle-b") == {"_key": "idle-b", "status": "IDLE", "orgId": "b"}
        assert sorted(c.args[2:] for c in _detached.wake.await_args_list) == [(["ca"], "a"), (["cb"], "b")]

    @BOTH
    async def test_two_services_and_the_periodic_repair_write_once_and_wake_once(self, graph_cls, monkeypatch) -> None:
        """Two processes rechecking the same dead run while the periodic repair (its heartbeat is ancient) also wants it."""
        from app.connectors_main import _recheck_org_skipped, _repair_org_stale_syncs
        from app.core.org_context import for_org

        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")
        graph = _graph(graph_cls, {"a": [_running("c1", updatedAtTimestamp=1)]})
        leases = Leases()

        async def recheck_pass() -> None:
            with for_org("a", job="test"):
                await _recheck_org_skipped(graph, _LOG, {"c1"}, set(), set(), "a")

        async def periodic_pass() -> None:
            with for_org("a", job="test"):
                await _repair_org_stale_syncs(graph, _LOG, "a")

        with patch("app.connectors_main.get_coordinator", return_value=leases), \
                patch("app.connectors_main._wake_queued_start", AsyncMock()) as wake:
            loop = asyncio.get_running_loop()
            await asyncio.gather(*(loop.create_task(c(), context=contextvars.Context()) for c in (recheck_pass, recheck_pass, periodic_pass)))
            await asyncio.sleep(0)

        assert graph.cas_writes == ["c1"]
        assert wake.await_count == 1
        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.PENDING_RESYNC]) == ("QUEUED", True, True)

    async def test_the_reset_row_is_owed_to_the_drain_with_its_full_sync(self) -> None:
        from app.connectors.core.sync.sync_runner import _is_inactive, _is_owed

        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        leases.hold("c1")

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert d["status"] == AppStatus.QUEUED.value and d[ConnectorStateKeys.PENDING_FULL_SYNC] is True
        assert d[ConnectorStateKeys.LAST_SYNC_OUTCOME] == SyncRunOutcome.FAILED.value and d["isLocked"] is False
        assert _is_owed(d, stale_before=0) and not _is_inactive(d)
        assert [c.args[2:] for c in _detached.wake.await_args_list] == [(["c1"], "a")]

    @BOTH
    async def test_a_failed_write_after_a_repair_still_wakes_the_drain(self, graph_cls) -> None:
        """c1 is queued, then c2's unlock fails in the same org pass. c1 is settled, so no later pass looks at it: its wake must
        not be lost with the pass."""
        graph = _graph(graph_cls, {"a": [_running("c1"), _locked_only("c2")]})
        leases = Leases()
        real, failed = graph.update_node_fields_if_match, []

        async def write(key: str, *args: object, **kwargs: object) -> bool:
            if key == "c2" and not failed:
                failed.append(key)
                raise RuntimeError("graph write failed")
            return await real(key, *args, **kwargs)

        graph.update_node_fields_if_match = write
        await _recheck(graph, leases, {"c1", "c2"})

        assert failed == ["c2"]
        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert _doc(graph, "c2")["isLocked"] is False
        assert [c.args[2:] for c in _detached.wake.await_args_list] == [(["c1"], "a")]


class TestAStopClickedBeforeTheLeaseExpired:
    """The stop route only records a stop for a run held elsewhere, and the dead run's lease still looks held: the recheck is
    what writes it, and it must not start the run the person stopped."""

    @BOTH
    async def test_the_stopped_full_sync_is_failed_and_kept_owed_but_not_started(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.stops["c1"] = 5_000  # after the run's start (900)

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (
            AppStatus.IDLE.value, False, True, SyncRunOutcome.FAILED.value)
        assert ConnectorStateKeys.PENDING_RESYNC not in d and "queuedAtTimestamp" not in d
        _detached.wake.assert_not_awaited()

    @BOTH
    async def test_a_stop_from_before_the_run_started_does_not_hold_it(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.stops["c1"] = 500

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_RESYNC]) == (AppStatus.QUEUED.value, True)
        assert [c.args[2:] for c in _detached.wake.await_args_list] == [(["c1"], "a")]

    async def test_a_pass_that_cannot_read_the_stops_decides_nothing(self) -> None:
        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        leases.stops["c1"] = 5_000
        leases.stops_error = RuntimeError("redis down")

        await _recheck(graph, leases, {"c1"})

        assert leases.sleeps == [PAUSE, PAUSE]
        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_FULL_SYNC]) == (AppStatus.IDLE.value, True)
        assert ConnectorStateKeys.PENDING_RESYNC not in d


class TestTheRecheckKeepsLookingUntilItCanTell:
    @BOTH
    async def test_a_pass_that_cannot_read_the_leases_does_not_end_the_looking(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.peek_error = RuntimeError("redis down")

        await _recheck(graph, leases, {"c1"})

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert leases.sleeps == [PAUSE, PAUSE]

    async def test_the_default_store_answers_a_failed_read_empty(self) -> None:
        """Why the failures below are modelled as [] and not as a raise: Neo4j (the default store, and Arango alike) logs a failed
        read and answers [], and raises only when asked to."""
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        stub = MagicMock()
        stub.client.execute_query = AsyncMock(side_effect=RuntimeError("Neo4j unavailable"))
        stub.logger = _LOG
        assert await Neo4jProvider.get_nodes_by_field_in(stub, "apps", "status", ["FULL_SYNCING"], ["id"]) == []
        assert await Neo4jProvider.get_all_orgs(stub) == []
        with pytest.raises(RuntimeError):
            await Neo4jProvider.get_nodes_by_field_in(stub, "apps", "status", ["FULL_SYNCING"], ["id"], raise_on_error=True)

    @BOTH
    async def test_a_pass_whose_graph_reads_fail_as_the_store_fails_does_not_end_the_looking(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        graph.get_nodes_by_field_in = FailsLikeTheStore(graph.get_nodes_by_field_in, times=2)  # both reads of the first pass

        await _recheck(graph, leases, {"c1"})

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert leases.sleeps == [PAUSE, PAUSE]

    @BOTH
    async def test_a_failed_org_list_answered_empty_does_not_end_the_looking(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        _org_list_fails_like_the_store(graph)

        await _recheck(graph, leases, {"c1"})

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert leases.sleeps == [PAUSE, PAUSE]

    @BOTH
    async def test_a_failed_lock_read_alone_keeps_a_locked_only_row_pending(self, graph_cls) -> None:
        """Live at the first pass, expired at the second, whose lock read fails: only the lock read sees a locked-only row."""
        graph = _graph(graph_cls, {"a": [_locked_only("c1")]})
        leases = Leases()
        leases.hold("c1", ttl=PAUSE + 1)
        calls = _read_fails_on_pass_two(graph, "isLocked")

        await _recheck(graph, leases, {"c1"})

        assert len(calls) == 3
        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"]) == (AppStatus.IDLE.value, False)

    @BOTH
    async def test_a_failed_status_read_alone_keeps_an_incremental_run_pending(self, graph_cls) -> None:
        """An incremental run is not locked, so only the status read sees it."""
        graph = _graph(graph_cls, {"a": [_running("c1", status="SYNCING")]})
        leases = Leases()
        leases.hold("c1", ttl=PAUSE + 1)
        calls = _read_fails_on_pass_two(graph, "status")

        await _recheck(graph, leases, {"c1"})

        assert len(calls) == 3
        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_RESYNC], d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (
            AppStatus.QUEUED.value, True, SyncRunOutcome.FAILED.value)
        assert ConnectorStateKeys.PENDING_FULL_SYNC not in d

    async def test_a_liveness_check_that_cannot_answer_does_not_end_the_looking(self) -> None:
        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        leases.here_errors = 1

        await _recheck(graph, leases, {"c1"})

        assert _doc(graph, "c1")["status"] == AppStatus.QUEUED.value
        assert leases.sleeps == [PAUSE, PAUSE]

    @BOTH
    async def test_a_connector_settled_by_something_else_ends_the_looking(self, graph_cls) -> None:
        """A person stopped it, or it was deleted: nothing of the dead run is left, so there is nothing to wait for."""
        graph = _graph(graph_cls, {"a": [{"_key": "c1", "status": "IDLE", "isLocked": False, "orgId": "a"}]})
        leases = Leases()
        leases.renewing.add("c1")

        await _recheck(graph, leases, {"c1", "gone"})

        assert leases.sleeps == [PAUSE]
        assert graph.cas_writes == []

    @pytest.mark.parametrize("ttl", [0, 1, 45, 120, 900])
    async def test_the_looking_is_bounded_for_any_ttl(self, ttl: int) -> None:
        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases(ttl_sec=ttl)
        leases.expires["c1"] = float("inf")  # a holder that never lets go

        await _recheck(graph, leases, {"c1"})

        assert len(leases.sleeps) == max(1, 600 // (ttl + 2))
        assert _doc(graph, "c1")["status"] == "FULL_SYNCING"

    async def test_a_run_of_this_process_is_left_alone(self) -> None:
        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        leases.here.add("c1")

        await _recheck(graph, leases, {"c1"})

        assert _doc(graph, "c1")["status"] == "FULL_SYNCING"
        assert leases.sleeps == [PAUSE]

    async def test_a_coordinator_that_cannot_report_liveness_writes_nothing(self) -> None:
        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        leases.reports_liveness = False  # type: ignore[misc]

        await _recheck(graph, leases, {"c1"})

        assert graph.cas_writes == []


class TestALockedOnlyConnector:
    """Locked with no running status: a crash inside a full sync's prep, or mid-deletion."""

    @BOTH
    async def test_its_lock_is_released_once_the_lease_has_expired(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_locked_only("c1")]})
        leases = Leases()
        leases.hold("c1")

        assert await _boot_and_recheck(graph, leases) == {"c1"}

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"]) == (AppStatus.IDLE.value, False)

    @BOTH
    async def test_a_deleting_connector_keeps_deleting(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_locked_only("c1", "DELETING")]})
        leases = Leases()

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"]) == ("DELETING", False)

    @BOTH
    async def test_a_dead_full_sync_is_never_unlocked_to_idle_by_a_failed_status_read(self, graph_cls) -> None:
        """Killed in its prep (FULL_SYNCING and locked); the status read fails as the store fails it, the lock read works."""
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        graph.get_nodes_by_field_in = FailsLikeTheStore(graph.get_nodes_by_field_in, field="status")

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.PENDING_RESYNC],
                d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (AppStatus.QUEUED.value, True, True, SyncRunOutcome.FAILED.value)

    @BOTH
    async def test_a_running_row_seen_only_by_the_lock_read_is_repaired_as_a_run_on_the_next_pass(self, graph_cls) -> None:
        """Locked-only when the status read ran, FULL_SYNCING by the lock read (its run died at once): never unlocked to IDLE
        without its flags, and not forgotten either."""
        graph = _graph(graph_cls, {"a": [_locked_only("c1")]})
        leases = Leases()
        real, flipped = graph.get_nodes_by_field_in, []

        async def read(collection: str, field_name: str, *args: object, **kwargs: object) -> list[dict]:
            docs = await real(collection, field_name, *args, **kwargs)
            if field_name == "status" and not flipped:
                flipped.append(1)
                _doc(graph, "c1").update(status="FULL_SYNCING", updatedAtTimestamp=2_000,
                                         **{ConnectorStateKeys.LAST_SYNC_STARTED_AT: 2_000})
            return docs

        graph.get_nodes_by_field_in = read
        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (
            AppStatus.QUEUED.value, True, SyncRunOutcome.FAILED.value)
        assert leases.sleeps == [PAUSE, PAUSE]

    @BOTH
    async def test_a_full_sync_that_starts_between_the_read_and_the_write_is_not_unlocked(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_locked_only("c1")]})
        leases = Leases()
        leases.on_peek = lambda: _doc(graph, "c1").update(status="FULL_SYNCING", isLocked=True, updatedAtTimestamp=9_000)

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"]) == ("FULL_SYNCING", True)


class TestTheBootPassCannotReadTheStatus:
    """The boot pass's own reads: the status read fails as Neo4j and Arango fail it ([]), the lock read works. A dead full
    sync caught in its prep (FULL_SYNCING and locked) must be reset as a run, with the full sync it owes, never unlocked to a
    bare IDLE."""

    @staticmethod
    async def _boot(graph, leases: Leases, workers: int = 1) -> set[str]:
        from app.connectors_main import reset_stale_sync_state

        graph.get_nodes_by_field_in = FailsLikeTheStore(graph.get_nodes_by_field_in, field="status")
        with patch("app.connectors_main.max_connector_workers", return_value=workers), \
                patch("app.connectors_main.sync_executor_enabled", return_value=False):
            return await _detached(lambda: reset_stale_sync_state(graph, _LOG), leases)  # type: ignore[return-value]

    @BOTH
    @pytest.mark.parametrize("reports_liveness", [False, True], ids=["one_process_no_leases", "lease_expired"])
    async def test_a_dead_full_sync_in_its_prep_is_reset_with_its_owed_full_sync(self, graph_cls, reports_liveness: bool) -> None:
        """And with its entry in the run history: the lock read must bring the live snapshot and the history."""
        graph = _graph(graph_cls, {"a": [_running("c1", **{
            ConnectorStateKeys.SYNC_PROGRESS: json.dumps({"runId": "r2", "full": True, "startedAt": 900}),
            ConnectorStateKeys.SYNC_RUNS: json.dumps([{"runId": "r1", "outcome": "succeeded"}]),
        })]})
        leases = Leases()
        leases.reports_liveness = reports_liveness  # type: ignore[misc]

        assert await self._boot(graph, leases) == set()

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.PENDING_RESYNC],
                d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (AppStatus.IDLE.value, False, True, True, SyncRunOutcome.FAILED.value)
        runs = json.loads(d[ConnectorStateKeys.SYNC_RUNS])
        assert [(r["runId"], r["outcome"]) for r in runs] == [("r2", "failed"), ("r1", "succeeded")]
        assert d.get(ConnectorStateKeys.SYNC_PROGRESS) is None

    @BOTH
    async def test_one_whose_lease_still_looks_live_is_left_for_the_recheck(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_running("c1")]})
        leases = Leases()
        leases.hold("c1")

        assert await self._boot(graph, leases) == {"c1"}
        assert _doc(graph, "c1")["status"] == "FULL_SYNCING"

        await _recheck(graph, leases, {"c1"})

        d = _doc(graph, "c1")
        assert (d["status"], d[ConnectorStateKeys.PENDING_FULL_SYNC]) == (AppStatus.QUEUED.value, True)

    @BOTH
    async def test_a_locked_only_row_is_still_just_unlocked(self, graph_cls) -> None:
        graph = _graph(graph_cls, {"a": [_locked_only("c1")]})
        leases = Leases()

        await self._boot(graph, leases)

        d = _doc(graph, "c1")
        assert (d["status"], d["isLocked"]) == (AppStatus.IDLE.value, False)
        assert ConnectorStateKeys.LAST_SYNC_OUTCOME not in d and ConnectorStateKeys.PENDING_FULL_SYNC not in d

    @BOTH
    @pytest.mark.parametrize("stale", [True, False], ids=["heartbeat_stale", "heartbeat_fresh"])
    async def test_with_several_processes_and_no_leases_only_a_stale_heartbeat_is_reset(self, graph_cls, stale: bool, monkeypatch) -> None:
        """Several processes and no liveness: the heartbeat decides, so the lock read must bring the row's heartbeat and run
        start, or the row is judged stale and its conditional write never matches."""
        from app.connectors.core.sync.resume_claim import coordination_now_ms

        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")
        graph = _graph(graph_cls, {"a": [_running("c1", updatedAtTimestamp=1 if stale else coordination_now_ms())]})
        leases = Leases()
        leases.reports_liveness = False  # type: ignore[misc]

        await self._boot(graph, leases, workers=2)

        d = _doc(graph, "c1")
        if stale:
            assert (d["status"], d["isLocked"], d[ConnectorStateKeys.PENDING_FULL_SYNC], d[ConnectorStateKeys.LAST_SYNC_OUTCOME]) == (
                AppStatus.IDLE.value, False, True, SyncRunOutcome.FAILED.value)
        else:
            assert (d["status"], d["isLocked"]) == ("FULL_SYNCING", True)
            assert graph.cas_writes == []


class TestTheWiring:
    async def test_the_start_up_sweep_starts_the_recheck_with_the_lease_ttl_and_shutdown_cancels_it(self) -> None:
        from app.connectors_main import _sweep_stale_state, shutdown_container_resources
        from tests.unit.test_connectors_main import _make_container

        started: list[tuple[set[str], float]] = []
        cancelled = asyncio.Event()

        async def recheck(graph_provider, logger, ids, ttl, **_):
            started.append((ids, ttl))
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        container = _make_container()
        container.resume_store_task = None
        container.kafka_consumers = []
        container.messaging_producer = None
        coordinator = MagicMock(ttl_sec=TTL, cancel_all=AsyncMock(), stop=AsyncMock())
        with (
            patch("app.connectors_main.reset_stale_sync_state", AsyncMock(return_value={"c1"})),
            patch("app.connectors_main.resume_without_claim", lambda: True),
            patch("app.connectors_main.recheck_skipped_sync_state", recheck),
            patch("app.connectors_main.get_coordinator", return_value=coordinator),
            patch("app.connectors_main.stop_kafka_consumers", new_callable=AsyncMock),
            patch("app.connectors_main.stop_messaging_producer", new_callable=AsyncMock),
            patch("app.connectors_main.startup_service.shutdown", new_callable=AsyncMock),
        ):
            await _sweep_stale_state(container, MagicMock(), _LOG)
            await asyncio.sleep(0)
            assert started == [({"c1"}, TTL)]
            await shutdown_container_resources(container)

        assert cancelled.is_set()

    async def test_the_sweep_deferred_behind_the_claim_store_starts_the_recheck_and_shutdown_cancels_it(self) -> None:
        from app.connectors_main import _sweep_stale_state, shutdown_container_resources
        from tests.unit.test_connectors_main import _make_container

        started: list[tuple[set[str], float]] = []
        running, cancelled, opened = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def recheck(graph_provider, logger, ids, ttl, **_):
            started.append((ids, ttl))
            running.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        container = _make_container()
        container.kafka_consumers = []
        container.messaging_producer = None
        coordinator = MagicMock(ttl_sec=TTL, cancel_all=AsyncMock(), stop=AsyncMock())
        with (
            patch("app.connectors_main.SWEEP_STORE_WAIT_SECONDS", 0.01),
            patch("app.connectors_main.reset_stale_sync_state", AsyncMock(return_value={"c1"})),
            patch("app.connectors_main.recheck_skipped_sync_state", recheck),
            patch("app.connectors_main.get_coordinator", return_value=coordinator),
            patch("app.connectors_main.stop_kafka_consumers", new_callable=AsyncMock),
            patch("app.connectors_main.stop_messaging_producer", new_callable=AsyncMock),
            patch("app.connectors_main.startup_service.shutdown", new_callable=AsyncMock),
        ):
            container.resume_store_task = asyncio.get_running_loop().create_task(opened.wait())
            await _sweep_stale_state(container, MagicMock(), _LOG)
            assert started == [], "the sweep was not deferred"
            opened.set()
            await asyncio.wait_for(running.wait(), 5)
            assert started == [({"c1"}, TTL)]
            await shutdown_container_resources(container)

        assert cancelled.is_set()

    async def test_shutdown_cancels_the_recheck_and_its_drain_wake(self) -> None:
        import app.connectors_main as cm
        from tests.unit.test_connectors_main import _make_container

        graph = _graph(CasPgLikeGraph, {"a": [_running("c1")]})
        leases = Leases()
        woke = asyncio.Event()

        async def slow_wake(*_: object, **__: object) -> None:
            woke.set()
            await asyncio.Event().wait()

        async def sleep(seconds: float) -> None:
            leases.now += seconds
            await asyncio.sleep(0)

        container = _make_container()
        container.kafka_consumers = []
        container.messaging_producer = None
        with patch("app.connectors_main.get_coordinator", return_value=leases), \
                patch("app.connectors_main._wake_queued_start", slow_wake), \
                patch("app.connectors_main.stop_kafka_consumers", new_callable=AsyncMock), \
                patch("app.connectors_main.stop_messaging_producer", new_callable=AsyncMock), \
                patch("app.connectors_main.startup_service.shutdown", new_callable=AsyncMock):
            task = asyncio.get_running_loop().create_task(
                cm.recheck_skipped_sync_state(graph, _LOG, {"c1"}, TTL, sleep=sleep), context=contextvars.Context())
            cm._hold_takeover_task(container, task)
            await asyncio.wait_for(woke.wait(), 5)
            wakes = [t for t in cm._REPAIR_WAKES if t.get_name() == "stale_sync_recheck_wake"]
            assert wakes, "the wake is not held where shutdown looks"
            await cm.shutdown_container_resources(container)

        assert task.done() and all(t.done() for t in wakes)

    async def test_nothing_skipped_starts_no_recheck(self) -> None:
        from app.connectors_main import _sweep_stale_state
        from tests.unit.test_connectors_main import _make_container

        container = _make_container()
        container.resume_store_task = None
        recheck = AsyncMock()
        with (
            patch("app.connectors_main.reset_stale_sync_state", AsyncMock(return_value=set())),
            patch("app.connectors_main.resume_without_claim", lambda: True),
            patch("app.connectors_main.recheck_skipped_sync_state", recheck),
        ):
            await _sweep_stale_state(container, MagicMock(), _LOG)
            await asyncio.sleep(0)
        recheck.assert_not_called()
