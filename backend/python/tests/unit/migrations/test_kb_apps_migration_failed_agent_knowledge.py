"""The agent hub-knowledge step is not marked done when the provider reports a failed write.

The provider answers {"error": ...} instead of raising, and the step used to ignore it.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations.kb_apps_migration import KBAppsMigrationService


def _service(results: dict[str, dict]) -> KBAppsMigrationService:
    graph = MagicMock()
    graph.migrate_agent_hub_knowledge = AsyncMock(side_effect=lambda org_id: results[org_id])
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    config.set_config = AsyncMock()
    config.update_config = AsyncMock()
    return KBAppsMigrationService(graph, config, logging.getLogger("test.kb_apps"))


async def test_a_failed_write_leaves_the_step_unmarked() -> None:
    svc = _service({
        "org-1": {"agents_migrated": 0, "knowledge_nodes_created": 0, "error": "Schema validation failed"},
        "org-2": {"agents_migrated": 2, "knowledge_nodes_created": 3},
    })

    assert await svc._migrate_agent_hub_knowledge_all_orgs([{"_key": "org-1"}, {"_key": "org-2"}]) == 2

    svc.config_service.update_config.assert_not_awaited()


async def test_a_clean_run_still_marks_the_step_done() -> None:
    svc = _service({"org-1": {"agents_migrated": 1, "knowledge_nodes_created": 1}})

    await svc._migrate_agent_hub_knowledge_all_orgs([{"_key": "org-1"}])

    svc.config_service.update_config.assert_awaited_once()


def _org_service(*, remaining: int, deleted: bool) -> KBAppsMigrationService:
    svc = _service({"org-1": {"agents_migrated": 0}})
    graph = svc.graph_provider
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    graph.get_legacy_kb_record_groups = AsyncMock(return_value=[])
    graph.count_legacy_kb_record_groups = AsyncMock(return_value=remaining)
    graph.delete_kb_hub_app = AsyncMock(return_value=deleted)
    return svc


@pytest.mark.parametrize(("remaining", "deleted"), [(0, False), (-1, True)], ids=["hub-not-deleted", "count-failed"])
async def test_a_hub_app_that_is_still_there_leaves_the_migration_unmarked(remaining: int, deleted: bool) -> None:
    svc = _org_service(remaining=remaining, deleted=deleted)

    result = await svc.migrate_all_orgs()

    assert (result["success"], result["failed_orgs"]) == (False, 1)
    svc.config_service.update_config.assert_not_awaited()
    svc.config_service.set_config.assert_not_awaited()


async def test_a_deleted_hub_app_marks_the_migration_done() -> None:
    svc = _org_service(remaining=0, deleted=True)

    result = await svc.migrate_all_orgs()

    assert (result["success"], result["hub_apps_deleted"]) == (True, 1)
    assert svc.config_service.update_config.await_count + svc.config_service.set_config.await_count == 2
