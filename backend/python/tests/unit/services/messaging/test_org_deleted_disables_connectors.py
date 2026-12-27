"""A deleted org's connectors stop at once, the schedule listing skips it, and Node's request to erase it is
answered in the key-value store."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.api.router import _active_connectors_of_every_org
from app.services.messaging.kafka.handlers import entity as entity_module
from app.services.messaging.kafka.handlers.entity import EntityEventService


def _service(apps: list[dict]) -> tuple[EntityEventService, AsyncMock]:
    graph = AsyncMock()
    graph.get_org_apps = AsyncMock(return_value=apps)
    graph.get_edges_to_node = AsyncMock(return_value=[{"from_id": "o1"}])
    container = MagicMock()
    container.messaging_producer = AsyncMock()
    return EntityEventService(logger=MagicMock(), graph_provider=graph, app_container=container), container.messaging_producer


@pytest.mark.asyncio
async def test_publishes_app_disabled_per_active_non_kb_app() -> None:
    apps = [
        {"_key": "c1", "type": "Google Drive", "scope": "team"},
        {"_key": "kb1", "type": Connectors.KNOWLEDGE_BASE.value},
        {"id": "c2", "type": "Jira"},
    ]
    svc, producer = _service(apps)
    with patch.object(entity_module.paid_cache_access, "paid_cache_for") as paid, \
            patch.object(entity_module, "schedule_org_repurge", AsyncMock()):
        paid.return_value.purge_org = AsyncMock()
        assert await svc.process_event("orgDeleted", {"orgId": "o1"}) is True
    svc.graph_provider.get_org_apps.assert_awaited_once_with("o1", active_only=True, raise_on_error=True)
    sent = [c.kwargs for c in producer.send_message.await_args_list if c.kwargs["topic"] == "entity-events"]
    assert [(s["key"], s["message"]["eventType"], s["message"]["payload"]["apps"]) for s in sent] == [
        ("c1", "appDisabled", ["googledrive"]),
        ("c2", "appDisabled", ["jira"]),
    ]
    assert all(s["message"]["payload"]["orgId"] == "o1" for s in sent)


@pytest.mark.asyncio
async def test_a_connector_that_names_no_org_stays_on_while_another_org_links_it() -> None:
    svc, producer = _service([{"_key": "own", "type": "Jira"}, {"_key": "shared", "type": "Jira"}])
    links = {"apps/own": ["o1"], "apps/shared": ["o2", "o1"]}
    svc.graph_provider.get_edges_to_node = AsyncMock(side_effect=lambda node, *_a, **_kw: [{"from_id": org} for org in links[node]])

    assert await svc._disable_org_connectors("o1") == 1
    assert [c.kwargs["key"] for c in producer.send_message.await_args_list] == ["own"]


@pytest.mark.asyncio
async def test_links_that_cannot_be_read_switch_nothing_off_and_the_event_is_tried_again() -> None:
    svc, producer = _service([{"_key": "c1", "type": "Jira"}])
    svc.graph_provider.get_edges_to_node = AsyncMock(side_effect=RuntimeError("down"))

    with pytest.raises(RuntimeError):
        await svc._disable_org_connectors("o1")
    producer.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_org_purged_writes_the_result_and_defaults_to_a_dry_run() -> None:
    svc, _ = _service([])
    deps = MagicMock()
    helper = MagicMock(close=AsyncMock())
    with patch.object(svc, "_org_purge_deps", AsyncMock(return_value=(deps, helper))), \
            patch.object(entity_module, "purge_org", AsyncMock(return_value={"state": "dryRun"})) as purge, \
            patch.object(entity_module, "write_org_result", AsyncMock()) as write:
        assert await svc.process_event("orgPurged", {"orgId": "o1"}) is True
        assert purge.await_args.kwargs == {"dry_run": True}
        write.assert_awaited_once_with(deps.config_service, "o1", {"state": "dryRun"})
        await svc.process_event("orgPurged", {"orgId": "o1", "dryRun": False})
        assert purge.await_args.kwargs == {"dry_run": False}
    helper.close.assert_awaited()


@pytest.mark.asyncio
async def test_org_purged_raises_when_the_result_cannot_be_stored() -> None:
    svc, _ = _service([])
    with patch.object(svc, "_org_purge_deps", AsyncMock(return_value=(MagicMock(), MagicMock(close=AsyncMock())))), \
            patch.object(entity_module, "purge_org", AsyncMock(return_value={"state": "done"})), \
            patch.object(entity_module, "write_org_result", AsyncMock(side_effect=RuntimeError("kv down"))), \
            pytest.raises(RuntimeError):
        await svc.process_event("orgPurged", {"orgId": "o1"})


@pytest.mark.parametrize("with_producer", [True, False])
@pytest.mark.asyncio
async def test_the_purge_erases_stored_outputs_and_schedules_the_repurge(with_producer: bool) -> None:
    svc, producer = _service([])
    if not with_producer:
        svc.app_container.messaging_producer = None
    cache = MagicMock(purge_org=AsyncMock())
    with patch.object(entity_module.paid_cache_access, "paid_cache_for", return_value=cache), \
            patch.object(entity_module, "schedule_org_repurge", AsyncMock()) as schedule, \
            patch.object(entity_module, "StorageCleanupHelper", MagicMock()), \
            patch.object(entity_module, "KnowledgeBaseService", MagicMock()):
        deps, _ = await svc._org_purge_deps("o1")
        await deps.purge_paid_results("o1")
    cache.purge_org.assert_awaited_once_with("o1")
    assert schedule.await_count == (1 if with_producer else 0)


@pytest.mark.asyncio
async def test_all_scheduled_skips_deleted_orgs() -> None:
    graph = AsyncMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "live"}])
    graph.get_documents_paginated = AsyncMock(return_value=[
        {"_key": "c1", "type": "Jira", "orgId": "live"},
        {"_key": "c2", "type": "Jira", "orgId": "deleted"},
    ])
    found, failed = await _active_connectors_of_every_org(graph, MagicMock())
    assert graph.get_all_orgs.await_args.kwargs["active"] is True
    assert [f["connectorId"] for f in found] == ["c1"] and failed == []
