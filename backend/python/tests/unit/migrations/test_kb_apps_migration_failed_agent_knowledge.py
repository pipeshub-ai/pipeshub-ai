"""The agent hub-knowledge step is not marked done when the provider reports a failed write.

The provider answers {"error": ...} instead of raising, and the step used to ignore it.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.migrations.kb_apps_migration import KBAppsMigrationService
from tests.support.log_capture import assert_text_free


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


@pytest.mark.parametrize(("remaining", "deleted"), [(0, False), (-1, True), (2, True)], ids=["hub-not-deleted", "count-failed", "some-left"])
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


@pytest.mark.parametrize(("remaining", "deleted", "moved"), [(0, False, True), (-1, True, False), (2, True, False), (0, True, True)],
                         ids=["hub-not-deleted", "count-failed", "some-left", "done"])
async def test_only_a_hub_app_left_behind_still_says_the_knowledge_bases_moved(remaining: int, deleted: bool, moved: bool) -> None:
    """The start-up steps that need the moved knowledge bases run on this answer."""
    assert (await _org_service(remaining=remaining, deleted=deleted).migrate_all_orgs())["kbs_moved"] is moved


@pytest.mark.parametrize("already_done", [False, True])
async def test_an_unreadable_org_list_marks_nothing_done(already_done: bool, caplog: pytest.LogCaptureFixture) -> None:
    svc = _org_service(remaining=0, deleted=True)

    async def get_all_orgs(*, active: bool, raise_on_error: bool = False) -> list[dict]:
        assert active
        if raise_on_error:
            raise ConnectionError("secret-host refused")
        return []

    svc.graph_provider.get_all_orgs = get_all_orgs
    svc.config_service.get_config = AsyncMock(side_effect=lambda key, **_: {"done": True} if already_done and key == svc.MIGRATION_FLAG_KEY else None)

    result = await svc.migrate_all_orgs()

    assert result["success"] is already_done
    svc.config_service.update_config.assert_not_awaited()
    svc.config_service.set_config.assert_not_awaited()
    assert "secret-host" not in str(result)
    assert_text_free(caplog.records, "secret-host")


@pytest.mark.parametrize(("remaining", "deleted", "expanded"), [(2, True, False), (-1, True, False), (0, False, True), (0, True, True)],
                         ids=["some-left", "count-failed", "hub-not-deleted", "done"])
async def test_an_agents_source_is_replaced_only_when_every_knowledge_base_has_moved(remaining: int, deleted: bool, expanded: bool) -> None:
    """The step drops the old source with its selection, so a selected knowledge base that moves later would be lost."""
    svc = _org_service(remaining=remaining, deleted=deleted)

    await svc.migrate_all_orgs()

    assert bool(svc.graph_provider.migrate_agent_hub_knowledge.await_count) is expanded
