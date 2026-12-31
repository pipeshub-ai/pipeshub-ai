"""A Notion connector switched back to "Everyone in the workspace", on real graph stores: who can open which page.

postgres/test_authenticator_link_pg.py runs the case on PostgreSQL. This file runs on what ``NEO4J_IT_URI`` and ``ARANGO_IT_URL``
name, as test_authenticator_link_real_backends.py does; without them each case skips.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.sources.notion.connector import NotionConnector
from app.models.entities import AppUser, RecordType, WebpageRecord
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_authenticator_link_real_backends import (  # noqa: F401  (world is a fixture)
    logger,
    world,
)

if TYPE_CHECKING:
    from tests.integration.graph_db.authenticator_link_support import LinkWorld

pytestmark = pytest.mark.integration


async def a_page_only_one_person_could_open_never_reaches_the_workspace(w: LinkWorld) -> None:
    """Two pages came from the peer's own Notion account, and the connector's own sign-in can open one of them. Back in
    workspace mode everyone opens that one. The other is gone before the workspace opens, and while Notion gives no
    answer about it, the workspace stays closed."""
    assert await w.graph.update_node(
        w.connector_id, CollectionNames.APPS.value, {"name": "Notion", "type": Connectors.NOTION.value, "appGroup": "Notion"})
    processor = w.processor()
    await processor.on_new_app_users([
        AppUser(app_name=Connectors.NOTION, connector_id=w.connector_id, source_user_id=f"N-{name}-{w.run}", org_id=w.org_id,
                email=w.user(name)[2], full_name=name) for name in ("creator", "peer")])
    connector = NotionConnector(
        logger=logger, data_entities_processor=processor, data_store_provider=processor.data_store_provider,
        config_service=w.config, connector_id=w.connector_id, scope="team", created_by=w.creator[0],
    )
    connector.workspace_id = f"ws-{w.run}"
    await connector._prepare_per_user_workspace()

    def page(name: str) -> WebpageRecord:
        now = get_epoch_timestamp_in_ms()
        return WebpageRecord(
            id=f"{name}-{w.run}", org_id=w.org_id, record_name=name, record_type=RecordType.WEBPAGE,
            external_record_id=f"ext-{name}-{w.run}", version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.NOTION,
            connector_id=w.connector_id, external_record_group_id=connector.workspace_id, inherit_permissions=False,
            created_at=now, updated_at=now, source_created_at=now, source_updated_at=now,
        )

    private, shared = page("private"), page("shared")
    mine = Permission(email=w.peer[2], type=PermissionType.READ, entity_type=EntityType.USER)
    await processor.on_new_records([(private, [mine]), (shared, [mine])])

    async def opens(name: str) -> set[str]:
        found = await w.graph.check_access(w.user(name)[1], w.org_id, node_ids=[private.id, shared.id])
        return {node.removesuffix(f"-{w.run}") for node in found.node_ids}

    assert (await opens("creator"), await opens("peer")) == (set(), {"private", "shared"})

    def answer(status: int, body: dict[str, Any]) -> MagicMock:
        return MagicMock(success=status == 200, status_code=status, error=None if status == 200 else "object_not_found",
                         data=MagicMock(json=lambda: body, status=status))

    notion = MagicMock()
    notion.search = AsyncMock(side_effect=lambda request_body: answer(200, {"has_more": False, "results": (
        [{"object": "page", "id": shared.external_record_id}] if request_body["filter"]["value"] == "page" else [])}))
    connector._get_fresh_datasource = AsyncMock(return_value=notion)

    # A whole sync while Notion answers "too many requests" about the private page.
    connector._load_access_mode = AsyncMock(return_value=False)
    connector._assert_required_capabilities = AsyncMock()
    connector._ensure_workspace_from_bot = AsyncMock()
    notion.list_users = AsyncMock(return_value=answer(200, {"has_more": False, "results": [
        {"object": "user", "id": f"N-{name}-{w.run}", "type": "person", "name": name, "person": {"email": w.user(name)[2]}}
        for name in ("creator", "peer")]}))
    notion.retrieve_page = AsyncMock(return_value=answer(429, {}))
    await connector._run_sync_once()
    assert (await opens("creator"), await opens("peer")) == (set(), {"private", "shared"}), "Notion did not say: nothing changes"

    notion.retrieve_page = AsyncMock(return_value=answer(404, {"object": "error", "code": "object_not_found"}))
    await connector._create_workspace_record_group()
    assert (await opens("creator"), await opens("peer")) == ({"shared"}, {"shared"})


async def test_a_page_only_one_person_could_open_never_reaches_the_workspace(world: LinkWorld) -> None:  # noqa: F811
    await a_page_only_one_person_could_open_never_reaches_the_workspace(world)
