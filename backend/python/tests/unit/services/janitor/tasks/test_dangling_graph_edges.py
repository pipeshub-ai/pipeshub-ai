"""The dangling graph edge sweep: how its cursor walks orgs and pages, and what it asks the graph for."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.core import org_context
from app.services.janitor.settings import RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.tasks.dangling_graph_edges import (
    MIN_AGE_MS,
    DanglingGraphEdgesTask,
)

NOW = 1_800_000_000_000


class _Graph:
    def __init__(self, orgs: list[str], pages: list[dict], *, store_wide: bool) -> None:
        self.orgs, self.pages, self.store_wide, self.calls = orgs, pages, store_wide, []

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": o} for o in self.orgs]

    async def delete_dangling_edges(self, **kwargs: object) -> dict:
        bound = org_context.peek()
        self.calls.append({"bound": bound.org_id if bound else None, **kwargs})
        page = self.pages.pop(0) if self.pages else {"examined": 0, "deleted": [], "next": None}
        return {**page, "store_wide": self.store_wide}


def _ctx(graph: _Graph, *, cursor: dict | None = None, dry_run: bool = True) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(), graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor or {}), attempts=AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


async def _run_all(graph: _Graph, **kwargs: object) -> list[dict]:
    task, cursor = DanglingGraphEdgesTask(), {}
    for _ in range(100):
        result = await task.run_batch(_ctx(graph, cursor=cursor, **kwargs))
        cursor = result.cursor if result.cursor is not None else cursor
        if not result.more:
            return graph.calls
    raise AssertionError("the sweep did not finish")


def test_it_is_a_dry_run_janitor_task() -> None:
    task = DanglingGraphEdgesTask()
    assert isinstance(task, JanitorTask)
    assert (task.name, task.default_dry_run, task.leased) == ("danglingGraphEdges", True, True)


@pytest.mark.asyncio
async def test_each_org_apart_is_paged_org_by_org() -> None:
    graph = _Graph(["o2", "o1"], [{"examined": 3, "deleted": ["e:a->b"], "next": ["c", "k"]}], store_wide=False)
    calls = await _run_all(graph)
    assert [(c["bound"], c["after"]) for c in calls] == [("o1", None), ("o1", ["c", "k"]), ("o2", None)]
    assert all(c["dry_run"] is True and c["older_than_ms"] == NOW - MIN_AGE_MS for c in calls)


@pytest.mark.asyncio
async def test_one_store_for_every_org_is_read_once() -> None:
    graph = _Graph(["o1", "o2"], [{"examined": 3, "deleted": [], "next": ["c", "k"]}], store_wide=True)
    calls = await _run_all(graph, dry_run=False)
    assert [(c["bound"], c["after"]) for c in calls] == [("o1", None), ("o1", ["c", "k"])]
    assert calls[0]["dry_run"] is False


@pytest.mark.asyncio
async def test_counts_go_to_the_batch_result() -> None:
    graph = _Graph(["o1"], [{"examined": 5, "deleted": ["x", "y"], "next": None}], store_wide=False)
    result = await DanglingGraphEdgesTask().run_batch(_ctx(graph))
    assert (result.processed, result.deleted, result.more, result.cursor) == (5, 2, False, {})
