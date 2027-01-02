"""What a sync before titles were kept out left in a real graph store is put right by the next per-person sync."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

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
SECRET = "Secret-Plan"


async def a_stub_named_after_a_private_page_is_hidden(w: LinkWorld) -> None:
    for connector_id, kind in ((w.connector_id, "Notion"), (w.other_connector_id, "Slack")):
        assert await w.graph.update_node(connector_id, CollectionNames.APPS.value, {"name": kind})
    assert await w.graph.batch_create_edges([
        {"from_id": w.user("creator")[1], "from_collection": CollectionNames.USERS.value, "to_id": w.org_id,
         "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION"}], CollectionNames.BELONGS_TO.value)
    assert await w.graph.batch_create_edges([
        {"from_id": w.org_id, "from_collection": CollectionNames.ORGS.value, "to_id": c,
         "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": get_epoch_timestamp_in_ms()} for c in (w.connector_id, w.other_connector_id)],
        CollectionNames.ORG_APP_RELATION.value)
    processor, now = w.processor(), get_epoch_timestamp_in_ms()

    def record(name: str, title: str, connector_id: str, *, stub: bool) -> WebpageRecord:
        return WebpageRecord(
            id=f"{name}-{w.run}", org_id=w.org_id, record_name=title, record_type=RecordType.WEBPAGE,
            external_record_id=f"{name}0123456-{w.run}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.NOTION if connector_id == w.connector_id else Connectors.SLACK_WORKSPACE,
            connector_id=connector_id, inherit_permissions=stub, is_placeholder=stub,
            parent_external_record_id=f"page{'' if connector_id == w.connector_id else 'x'}0123456-{w.run}" if stub else None,
            parent_record_type=RecordType.WEBPAGE if stub else None,
            created_at=now, updated_at=now, source_created_at=now, source_updated_at=now)

    grant = [Permission(email=w.user("creator")[2], type=PermissionType.READ, entity_type=EntityType.USER)]
    connector = NotionConnector(
        logger=logger, data_entities_processor=processor, data_store_provider=processor.data_store_provider,
        config_service=w.config, connector_id=w.connector_id, scope="team", created_by=w.creator[0])
    connector.workspace_id = f"ws-{w.run}"
    connector._load_access_mode = AsyncMock(return_value=True)
    for connector_id, name in ((w.connector_id, Connectors.NOTION), (w.other_connector_id, Connectors.SLACK_WORKSPACE)):
        await processor.on_new_app_users([AppUser(
            app_name=name, connector_id=connector_id, source_user_id="n-1", org_id=w.org_id, email=w.user("creator")[2],
            full_name="Creator", is_active=True)])
    await processor.on_new_records([(record("page", "Page", w.connector_id, stub=False), grant)])
    await processor.on_new_records([(record("stub", SECRET, w.connector_id, stub=True), [])])
    await processor.on_new_records([(record("pagex", "Other", w.other_connector_id, stub=False), grant)])
    await processor.on_new_records([(record("stubx", "Theirs", w.other_connector_id, stub=True), [])])

    async def opens() -> set[str]:
        ids = [f"{n}-{w.run}" for n in ("page", "stub", "pagex", "stubx")]
        found = await w.graph.check_access(w.user("creator")[1], w.org_id, node_ids=ids)
        return {i.rsplit(f"-{w.run}", 1)[0] for i in found.node_ids}

    assert "stub" in await opens(), "the stored state this test starts from"
    before = await opens()
    for _ in range(2):  # the second run finds nothing left to do
        await connector._prepare_per_user_workspace()
        assert await opens() == before - {"stub"}
        stub = await w.graph.get_document(f"stub-{w.run}", CollectionNames.RECORDS.value)
        assert SECRET not in repr(stub)
        assert stub["recordName"] == "Page stub0123"
        theirs = await w.graph.get_document(f"stubx-{w.run}", CollectionNames.RECORDS.value)
        assert theirs["recordName"] == "Theirs"


async def test_a_stub_named_after_a_private_page_is_hidden(world: LinkWorld) -> None:  # noqa: F811
    await a_stub_named_after_a_private_page_is_hidden(world)
