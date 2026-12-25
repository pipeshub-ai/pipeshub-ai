"""The deletion-log trimmer: one leader, every org, rows past the retention only, bounded pages, one org's failure isolated."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.connectors.services import deletion_log_trim
from app.connectors.services.deletion_log_trim import (
    MAX_PAGES_PER_ORG,
    PAGE,
    DeletionLogTrimmer,
)
from app.core.org_context import current_org_id
from app.modules.record_index.projector_state import trim_horizon_key
from app.services.graph_db.deletion_log import RETENTION_S
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    import pytest

NOW = 10_000_000_000
# Raised by name, so the traceback's quoted source line does not hold the text the failure line must leave out.
STORE_DOWN = "trim-store-down-7f3a"


class Lock:
    def __init__(self, leader: bool = True) -> None:
        self.leader = leader
        self.released = 0

    async def try_acquire(self) -> bool:
        return self.leader

    async def release(self) -> None:
        self.released += 1


class Graph:
    def __init__(self, rows: dict[str, int], failing: set[str] = frozenset()) -> None:
        self.rows = dict(rows)
        self.failing = failing
        self.calls: list[tuple[str, int, int]] = []

    async def get_all_orgs(self, active: bool = False, raise_on_error: bool = True) -> list[dict]:
        return [{"_key": k} for k in self.rows]

    async def trim_deletion_log(self, org_id: str, *, before_ms: int, limit: int) -> int:
        assert current_org_id() == org_id
        self.calls.append((org_id, before_ms, limit))
        if org_id in self.failing:
            raise RuntimeError(STORE_DOWN)
        n = min(limit, self.rows[org_id])
        self.rows[org_id] -= n
        return n


def _trimmer(graph: Graph, lock: Lock, config: InMemoryConfigService | None = None) -> DeletionLogTrimmer:
    return DeletionLogTrimmer(logger=logging.getLogger("t"), graph_provider=graph, lock=lock,
                              config=config if config is not None else InMemoryConfigService(), now_ms=lambda: NOW)


async def test_each_org_is_trimmed_to_the_retention_page_by_page() -> None:
    graph, lock = Graph({"a": PAGE + 3, "b": 0}), Lock()
    out = await _trimmer(graph, lock).tick()
    assert out == {"orgs": 2, "removed": PAGE + 3, "failed": 0}
    assert {c[1] for c in graph.calls} == {NOW - RETENTION_S * 1000}
    assert [c[0] for c in graph.calls] == ["a", "a", "b"]
    assert lock.released == 1


async def test_a_tick_stops_an_org_after_its_page_budget() -> None:
    graph = Graph({"a": PAGE * (MAX_PAGES_PER_ORG + 5)})
    out = await _trimmer(graph, Lock()).tick()
    assert out["removed"] == PAGE * MAX_PAGES_PER_ORG
    assert graph.rows["a"] == PAGE * 5


async def test_one_org_failing_leaves_the_others_trimmed(caplog: pytest.LogCaptureFixture) -> None:
    graph = Graph({"a": 2, "b": 3}, failing={"a"})
    with caplog.at_level(logging.INFO):
        out = await _trimmer(graph, Lock()).tick()
    assert out == {"orgs": 2, "removed": 3, "failed": 1}
    failure_line(caplog.records, "deletion_log.trim.org_failed", "internal", logging.ERROR, STORE_DOWN, handler="tick")


async def test_a_replica_that_does_not_lead_trims_nothing() -> None:
    graph = Graph({"a": 5})
    assert await _trimmer(graph, Lock(leader=False)).tick() == {"not_leader": 1}
    assert graph.calls == []


def test_the_loop_ticks_hourly() -> None:
    assert deletion_log_trim.TICK_SECONDS == 3600


def test_rows_outlive_a_week_long_reader_outage() -> None:
    # the log's reader may be down over a weekend or a slow release; two days dropped rows it still needed
    assert RETENTION_S >= 7 * 86_400


class _FailsOnSecondPage(Graph):
    async def trim_deletion_log(self, org_id: str, *, before_ms: int, limit: int) -> int:
        if len(self.calls) == 1:
            self.calls.append((org_id, before_ms, limit))
            raise RuntimeError("store down")
        return await super().trim_deletion_log(org_id, before_ms=before_ms, limit=limit)


async def test_pages_removed_before_a_failing_page_are_counted() -> None:
    # each page is its own transaction, so the first page's rows are gone even though the second page failed
    graph = _FailsOnSecondPage({"a": PAGE * 3})
    out = await _trimmer(graph, Lock()).tick()
    assert out == {"orgs": 1, "removed": PAGE, "failed": 1}
    assert graph.rows["a"] == PAGE * 2


class _WatchedGraph(Graph):
    """Records the trim horizon stored when each delete runs."""

    def __init__(self, rows: dict[str, int], config: InMemoryConfigService) -> None:
        super().__init__(rows)
        self.config = config
        self.horizons: list[object] = []

    async def trim_deletion_log(self, org_id: str, *, before_ms: int, limit: int) -> int:
        self.horizons.append(self.config.values.get(trim_horizon_key(org_id)))
        return await super().trim_deletion_log(org_id, before_ms=before_ms, limit=limit)


async def test_the_trim_horizon_is_written_before_the_first_delete() -> None:
    config = InMemoryConfigService()
    graph = _WatchedGraph({"a": 3}, config)
    await _trimmer(graph, Lock(), config).tick()
    cutoff = NOW - RETENTION_S * 1000
    assert graph.horizons == [{"before_ms": cutoff}]


async def test_the_trim_horizon_never_goes_back() -> None:
    config = InMemoryConfigService()
    config.values[trim_horizon_key("a")] = {"before_ms": NOW}
    await _trimmer(Graph({"a": 3}), Lock(), config).tick()
    assert config.values[trim_horizon_key("a")] == {"before_ms": NOW}


async def test_a_failed_horizon_write_trims_nothing() -> None:
    class Refusing(InMemoryConfigService):
        async def compare_and_set_config(self, key: str, expected: object, new: object) -> bool:
            return False

    graph = Graph({"a": 3, "b": 2})
    out = await _trimmer(graph, Lock(), Refusing()).tick()
    assert out == {"orgs": 2, "removed": 0, "failed": 2} and graph.calls == []
