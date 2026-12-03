"""The backstop for per-user disconnects: records of per-user connectors that nobody can read are deleted."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import org_context
from app.services.janitor.settings import RetentionSettings, TaskSettings
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import JanitorContext, JanitorTask
from app.services.janitor.tasks.ungranted_per_user_records import (
    UngrantedPerUserRecords,
)

NOW = 1_800_000_000_000
OLD = NOW - 2 * 24 * 3600 * 1000


class _Graph:
    def __init__(self, records: dict[str, list[SimpleNamespace]], ungranted: set[str]) -> None:
        self.records, self.ungranted, self.bound = records, ungranted, []

    async def get_all_orgs(self, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": "o1"}, {"_key": "o2"}]

    async def get_org_apps(self, org_id: str, **_: object) -> list[dict]:
        return [{"_key": f"{org_id}-n"}, {"_key": f"{org_id}-team"}]

    async def get_records_by_status(self, org_id: str, connector_id: str, status: object, *, limit: int, after_key: str | None = None) -> list:
        self.bound.append(org_context.peek().org_id)
        rows = sorted(self.records.get(connector_id, []), key=lambda r: r.id)
        rows = [r for r in rows if after_key is None or r.id > after_key]
        return rows[:limit]

    async def get_records_without_grants(self, connector_id: str, ids: list[str]) -> list[str]:
        return [i for i in ids if i in self.ungranted]


def _container() -> MagicMock:
    container = MagicMock()

    async def config(path: str, **_: object) -> dict:
        per_user = path.split("/")[3].endswith("-n")
        return {"auth": {"perUser": True}} if per_user else {}

    container.config_service.return_value.get_config = config
    container.data_store = AsyncMock(return_value=MagicMock())
    return container


def _ctx(graph: _Graph, cursor: dict, dry_run: bool) -> JanitorContext:
    return JanitorContext(
        app_container=_container(), graph_provider=graph, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=RetentionSettings.from_config({}, env={}), task=TaskSettings(enabled=True, dry_run=dry_run),
        cursor=dict(cursor), attempts=AttemptLedger(TaskState(), now_ms=NOW), now_ms=NOW, logger=MagicMock(),
    )


async def _run_all(task: UngrantedPerUserRecords, graph: _Graph, dry_run: bool) -> int:
    cursor: dict = {}
    deleted = 0
    for _ in range(50):
        result = await task.run_batch(_ctx(graph, cursor, dry_run))
        deleted += result.deleted
        cursor = result.cursor if result.cursor is not None else cursor
        if not result.more:
            return deleted
    raise AssertionError("did not finish")


def _rec(i: str, updated: int = OLD, *, placeholder: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=i, updated_at=updated, is_placeholder=placeholder)


@pytest.fixture(autouse=True)
def _per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.janitor.tasks import ungranted_per_user_records as mod

    monkeypatch.setattr(mod, "is_per_user", lambda config: bool((config or {}).get("auth", {}).get("perUser")))
    monkeypatch.delenv("UNGRANTED_RECORD_MIN_AGE_SECONDS", raising=False)


def test_it_is_a_dry_run_janitor_task() -> None:
    task = UngrantedPerUserRecords()
    assert isinstance(task, JanitorTask) and task.default_dry_run and task.name == "ungrantedPerUserRecords"


@pytest.mark.asyncio
async def test_dry_run_counts_and_deletes_nothing() -> None:
    processor = MagicMock(on_records_deleted_cascade=AsyncMock(return_value={"success": True}))
    graph = _Graph({"o1-n": [_rec("a"), _rec("b")], "o1-team": [_rec("t")]}, {"a", "t"})
    assert await _run_all(UngrantedPerUserRecords(processor=processor), graph, dry_run=True) == 1
    processor.on_records_deleted_cascade.assert_not_awaited()


@pytest.mark.asyncio
async def test_deletes_only_old_ungranted_records_of_per_user_connectors_with_cursor_pages() -> None:
    processor = MagicMock(on_records_deleted_cascade=AsyncMock(return_value={"success": True}))
    graph = _Graph(
        {"o1-n": [_rec("a"), _rec("b"), _rec("c", updated=NOW), _rec("d")], "o2-n": [_rec("e")], "o1-team": [_rec("t")]},
        {"a", "c", "d", "e", "t"},
    )
    assert await _run_all(UngrantedPerUserRecords(processor=processor, page_size=2), graph, dry_run=False) == 3
    deleted = [c.args[0] for c in processor.on_records_deleted_cascade.await_args_list]
    assert deleted == [["a"], ["d"], ["e"]]
    assert set(graph.bound) == {"o1", "o2"}, "each org's work runs inside for_org"


@pytest.mark.asyncio
async def test_placeholder_parents_are_never_deleted() -> None:
    graph = _Graph({"o1-n": [_rec("p", placeholder=True), _rec("a")]}, {"p", "a"})
    assert await _run_all(UngrantedPerUserRecords(), graph, dry_run=True) == 1


@pytest.mark.asyncio
async def test_age_override_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNGRANTED_RECORD_MIN_AGE_SECONDS", "0")
    graph = _Graph({"o1-n": [_rec("c", updated=NOW - 1)]}, {"c"})
    assert await _run_all(UngrantedPerUserRecords(), graph, dry_run=True) == 1
