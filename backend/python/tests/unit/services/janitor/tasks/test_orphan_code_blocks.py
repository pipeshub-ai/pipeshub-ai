"""The orphan code block sweep: dry-run by default, how its cursor walks orgs and pages, what it asks the graph for, and the
code-graph switch. The rule itself (which blocks qualify) is tested on the real stores in
``tests/integration/graph_db/test_purge_blocks_real_backends.py``."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from app.core import org_context
from app.modules.code_graph import enabled as code_graph_switch
from app.services.janitor.settings import RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.tasks.orphan_code_blocks import OrphanCodeBlocksTask
from tests.support.log_capture import logged_line

NOW = 1_800_000_000_000
EMPTY = {"examined": 0, "deleted": 0, "records": [], "next": None}


class _Graph:
    def __init__(self, orgs: list[str], pages: dict[str, list[dict]] | None = None) -> None:
        self.orgs, self.pages, self.calls = orgs, pages or {}, []

    async def get_all_orgs(self, *, active: bool = True, is_external: bool = False, raise_on_error: bool = False) -> list[dict]:
        assert raise_on_error and not active
        return [{"_key": o} for o in self.orgs]

    async def delete_orphan_blocks(self, org_id: str, **kwargs: object) -> dict:
        bound = org_context.peek()
        self.calls.append({"org": org_id, "bound": bound.org_id if bound else None, **kwargs})
        queued = self.pages.get(org_id) or []
        return queued.pop(0) if queued else dict(EMPTY)


def _ctx(graph: _Graph, *, cursor: dict | None = None, dry_run: bool = True) -> JanitorContext:
    return JanitorContext(
        app_container=MagicMock(), graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor or {}), attempts=AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


async def _run_all(task: OrphanCodeBlocksTask, graph: _Graph, **ctx_kwargs: object) -> list:
    cursor: dict = {}
    results = []
    for _ in range(100):
        result = await task.run_batch(_ctx(graph, cursor=cursor, **ctx_kwargs))
        results.append(result)
        cursor = result.cursor if result.cursor is not None else cursor
        if not result.more:
            return results
    raise AssertionError("the sweep did not finish")


def test_it_is_a_daily_leased_dry_run_task() -> None:
    task = OrphanCodeBlocksTask()
    assert isinstance(task, JanitorTask)
    assert (task.name, task.default_dry_run, task.default_enabled, task.leased, task.interval_seconds) == (
        "orphanCodeBlocks", True, True, True, 24 * 3600.0,
    )
    # Deleting is turned on by the task's own setting, off by default.
    settings = RetentionSettings.from_config({}, env={}).task(task.name, default_enabled=True, default_dry_run=True)
    assert settings.dry_run is True
    stored = {"tasks": {"orphanCodeBlocks": {"dryRun": False}}}
    assert RetentionSettings.from_config(stored, env={}).task(task.name, default_enabled=True, default_dry_run=True).dry_run is False


async def test_the_cursor_walks_each_page_of_each_org_bound_to_it() -> None:
    page = {"examined": 2, "deleted": 1, "records": ["gone"], "next": ["r2", "f:b"]}
    graph = _Graph(["o1", "o2"], {"o1": [page]})
    results = await _run_all(OrphanCodeBlocksTask(page_size=2), graph, dry_run=False)
    assert [(c["org"], c["bound"], c["after"]) for c in graph.calls] == [
        ("o1", "o1", None), ("o1", "o1", ["r2", "f:b"]), ("o2", "o2", None),
    ]
    assert all(c["limit"] == 2 and c["older_than_ms"] == NOW - 3_600_000 and c["dry_run"] is False for c in graph.calls)
    assert [(r.processed, r.deleted) for r in results] == [(2, 1), (0, 0), (0, 0)]
    assert results[-1].cursor == {} and not results[-1].more


async def test_dry_run_is_passed_down_and_logged_as_would_delete(caplog) -> None:
    graph = _Graph(["o1"], {"o1": [{"examined": 5, "deleted": 4, "records": ["gone"], "next": None}]})
    ctx = _ctx(graph)
    ctx.logger = logging.getLogger("test.orphan_code_blocks")
    with caplog.at_level(logging.INFO, logger=ctx.logger.name):
        result = await OrphanCodeBlocksTask().run_batch(ctx)
    assert graph.calls[0]["dry_run"] is True and result.deleted == 4
    logged_line(caplog.records, logging.INFO, "Orphan code blocks (dry-run): would delete 4 block(s) of 1 record(s) in org o1")


async def test_a_cursor_for_an_org_that_is_gone_moves_to_the_next() -> None:
    graph = _Graph(["o1", "o3"])
    result = await OrphanCodeBlocksTask().run_batch(_ctx(graph, cursor={"org": "o2", "after": ["x", "y"]}))
    assert graph.calls[0]["org"] == "o3" and graph.calls[0]["after"] is None
    assert not result.more


async def test_a_failed_org_read_raises() -> None:
    graph = _Graph(["o1"])

    async def down(**_: object) -> list:
        raise ConnectionError("graph down")
    graph.get_all_orgs = down
    with pytest.raises(ConnectionError):
        await OrphanCodeBlocksTask().run_batch(_ctx(graph))
    assert graph.calls == []


async def test_with_the_code_graph_off_it_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_graph_switch, "CODE_GRAPH_ENABLED", False)
    graph = _Graph(["o1"])
    result = await OrphanCodeBlocksTask().run_batch(_ctx(graph, dry_run=False))
    assert graph.calls == [] and not result.more
