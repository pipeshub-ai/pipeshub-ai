"""The orphan graph node sweep: how its cursor walks orgs and collections, and what it asks the graph for."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.core import org_context
from app.services.graph_db.common.orphan_nodes import ORPHAN_SWEEP_COLLECTIONS
from app.services.janitor.settings import DAY_MS, RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.tasks.orphan_graph_nodes import OrphanGraphNodesTask

NOW = 1_800_000_000_000


class _Graph:
    def __init__(self, orgs: list[str], pages: dict[tuple[str, str], list[dict]] | None = None) -> None:
        self.orgs, self.pages, self.calls = orgs, pages or {}, []

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        assert raise_on_error and not active and not is_external
        return [{"_key": o} for o in self.orgs]

    async def delete_orphan_nodes(self, org_id: str, collection: str, **kwargs: object) -> dict:
        bound = org_context.peek()
        self.calls.append({"org": org_id, "coll": collection, "bound": bound.org_id if bound else None, **kwargs})
        queued = self.pages.get((org_id, collection)) or []
        return queued.pop(0) if queued else {"examined": 0, "deleted": [], "legacy_candidates": 0, "next_key": None}


def _ctx(graph: _Graph, *, cursor: dict | None = None, dry_run: bool = True, stored: dict | None = None) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(), graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config(stored or {}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor or {}), attempts=AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


async def _run_all(task: OrphanGraphNodesTask, graph: _Graph, **ctx_kwargs: object) -> list[dict]:
    cursor: dict = {}
    for _ in range(100):
        result = await task.run_batch(_ctx(graph, cursor=cursor, **ctx_kwargs))
        cursor = result.cursor if result.cursor is not None else cursor
        if not result.more:
            return graph.calls
    raise AssertionError("the sweep did not finish")


def test_it_is_a_dry_run_janitor_task_reading_the_orphan_age(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS", raising=False)
    task = OrphanGraphNodesTask()
    assert isinstance(task, JanitorTask)
    assert (task.name, task.default_dry_run, task.leased, task.setting_keys) == (
        "orphanGraphNodes", True, True, ("orphanGraphNodeMinAgeDays",),
    )


@pytest.mark.asyncio
async def test_cursor_walks_every_collection_of_every_org_and_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS", raising=False)
    first = ORPHAN_SWEEP_COLLECTIONS[0]
    graph = _Graph(["o2", "o1"], pages={("o1", first): [
        {"examined": 2, "deleted": ["a"], "legacy_candidates": 0, "next_key": "b"},
    ]})
    calls = await _run_all(OrphanGraphNodesTask(), graph)
    walked = [(c["org"], c["coll"], c["after_key"]) for c in calls]
    expected = [("o1", first, None), ("o1", first, "b")]
    expected += [("o1", c, None) for c in ORPHAN_SWEEP_COLLECTIONS[1:]]
    expected += [("o2", c, None) for c in ORPHAN_SWEEP_COLLECTIONS]
    assert walked == expected
    assert all(c["bound"] == c["org"] for c in calls)
    assert all(c["dry_run"] is True for c in calls)
    assert calls[0]["older_than_ms"] == NOW - 7 * DAY_MS
    assert calls[0]["include_legacy_stub_users"] is False


@pytest.mark.asyncio
async def test_real_run_and_legacy_switch_reach_the_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS", raising=False)
    graph = _Graph(["o1"])
    task = OrphanGraphNodesTask()
    await task.run_batch(_ctx(graph, dry_run=False, stored={"tasks": {"orphanGraphNodes": {"legacyStubUsers": True}}}))
    assert graph.calls[0]["dry_run"] is False and graph.calls[0]["include_legacy_stub_users"] is True


@pytest.mark.asyncio
async def test_env_override_shortens_the_age(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS", "60")
    graph = _Graph(["o1"])
    await OrphanGraphNodesTask().run_batch(_ctx(graph))
    assert graph.calls[0]["older_than_ms"] == NOW - 60_000


@pytest.mark.asyncio
async def test_counts_go_to_the_batch_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS", raising=False)
    graph = _Graph(["o1"], pages={("o1", ORPHAN_SWEEP_COLLECTIONS[0]): [
        {"examined": 5, "deleted": ["x", "y"], "legacy_candidates": 1, "next_key": None},
    ]})
    result = await OrphanGraphNodesTask().run_batch(_ctx(graph))
    assert (result.processed, result.deleted, result.skipped, result.more) == (5, 2, 1, True)
    assert result.cursor == {"orgId": "o1", "coll": ORPHAN_SWEEP_COLLECTIONS[1]}


@pytest.mark.asyncio
async def test_no_orgs_finishes_at_once() -> None:
    result = await OrphanGraphNodesTask().run_batch(_ctx(_Graph([])))
    assert result.more is False and result.cursor == {}
