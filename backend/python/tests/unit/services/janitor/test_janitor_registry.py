"""The janitor's task list: shared tasks, the edition's extra ones, unique names, and the kill switch."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app import edition_services
from app.services.janitor import registry
from app.services.janitor.heartbeat import HeartbeatTask
from app.services.janitor.state import AttemptLedger, TaskState
from app.services.janitor.task import BatchResult, JanitorContext, JanitorTask


def _base_installed() -> bool:
    from app.connectors.core.registry.connector_registry import ConnectorRegistry

    return edition_services.get_connector_registry_cls() is ConnectorRegistry


base_only = pytest.mark.skipif(not _base_installed(), reason="this build replaces the base implementation")


class _Extra:
    name = "extraTask"
    interval_seconds = 60.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ()

    async def run_batch(self, ctx) -> BatchResult:
        raise NotImplementedError


def test_default_tasks_start_with_the_heartbeat() -> None:
    tasks = registry.default_tasks(MagicMock(), None)
    names = [t.name for t in tasks]
    assert names[0] == "heartbeat"
    assert "kbAbandonedUploads" in names
    assert {"streamGroups", "orgRedisKeys"} <= set(names)
    assert names[-5:] == [
        "orphanGraphNodes", "ungrantedPerUserRecords", "orphanVectorPoints", "danglingGraphEdges", "orphanCodeBlocks",
    ]
    assert all(isinstance(t, JanitorTask) for t in tasks)


def test_the_shared_tasks_are_the_ones_listed_for_node() -> None:
    import re
    from pathlib import Path

    ts = Path(__file__).parents[5] / "nodejs/apps/src/libs/janitor/data-retention.ts"
    listed = re.search(r"PYTHON_JANITOR_TASKS[^=]*=\s*\[(.*?)\]", ts.read_text(), re.S)
    assert listed is not None
    # Both ways: a task that is dropped from the list here runs nowhere, and nothing else says so.
    assert {t.name for t in registry.default_tasks(MagicMock(), None)} == set(re.findall(r"'(\w+)'", listed.group(1)))


async def test_seam_tasks_are_appended(monkeypatch) -> None:
    async def _extra(app_container, graph_provider) -> list:
        return [_Extra()]

    monkeypatch.setattr(edition_services, "janitor_extra_tasks", _extra)
    names = [t.name for t in await registry.build_tasks(MagicMock(), None)]
    assert names == [t.name for t in registry.default_tasks(MagicMock(), None)] + ["extraTask"]


async def test_duplicate_names_raise(monkeypatch) -> None:
    async def _dup(app_container, graph_provider) -> list:
        return [HeartbeatTask()]

    monkeypatch.setattr(edition_services, "janitor_extra_tasks", _dup)
    with pytest.raises(ValueError, match="two janitor tasks"):
        await registry.build_tasks(MagicMock(), None)


async def test_a_name_that_is_not_camel_case_raises(monkeypatch) -> None:
    bad = _Extra()
    bad.name = "Bad-name"

    async def _bad(app_container, graph_provider) -> list:
        return [bad]

    monkeypatch.setattr(edition_services, "janitor_extra_tasks", _bad)
    with pytest.raises(ValueError, match="camelCase"):
        await registry.build_tasks(MagicMock(), None)


@base_only
async def test_base_seams() -> None:
    container = MagicMock()
    assert await edition_services.janitor_settings_config(container) is container.config_service.return_value
    assert await edition_services.janitor_extra_tasks(container, None) == []
    assert edition_services.org_redis_key_purgers() == []
    assert edition_services.external_stream_max_age_ms() == {}


async def test_heartbeat_deletes_nothing_and_counts_beats() -> None:
    state = TaskState()
    ctx = JanitorContext(
        app_container=None, graph_provider=None, config_service=MagicMock(), raw_config_service=MagicMock(),
        settings=MagicMock(), task=MagicMock(dry_run=False), cursor={"beats": 2}, attempts=AttemptLedger(state, now_ms=5),
        now_ms=5, logger=MagicMock(),
    )
    result = await HeartbeatTask().run_batch(ctx)
    assert result.processed == 1 and result.deleted == 0 and not result.more
    assert result.cursor == {"beats": 3, "lastBeatAt": 5}


def test_janitor_disabled_does_not_spawn(monkeypatch) -> None:
    monkeypatch.setenv("JANITOR_DISABLED", "true")
    spawned = MagicMock()
    monkeypatch.setattr(registry, "spawn_detached", spawned)
    assert registry.start_janitor(MagicMock(), None) is None
    spawned.assert_not_called()


def test_janitor_spawns_by_default(monkeypatch) -> None:
    monkeypatch.delenv("JANITOR_DISABLED", raising=False)
    spawned = MagicMock()
    monkeypatch.setattr(registry, "spawn_detached", spawned)
    monkeypatch.setattr(registry, "run_janitor_loop", MagicMock(return_value="loop"))
    assert registry.start_janitor(MagicMock(), None) is spawned.return_value
    spawned.assert_called_once_with("loop", name="janitor")
