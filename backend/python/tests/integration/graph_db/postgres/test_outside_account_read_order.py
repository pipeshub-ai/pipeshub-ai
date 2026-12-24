"""An outside address seen with two accounts, read in either order, through the real processor and access check, on PostgreSQL.

The same scenario as ``tests/integration/graph_permissions/connectors/test_outside_account_read_order_write_path.py``
(Neo4j and ArangoDB): the account a source showed with the address later keeps it whichever item is read first, the
earlier account's item and a guessed id reach nobody, and a user of another organization with the address gets nothing.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.models.entities import AppUser, FileRecord, RecordGroupType, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.in_memory_config import InMemoryConfigService

from .test_access import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

APP = "conn-read-order"
PAST, PRESENT = 1_700_000_000_000, 1_750_000_000_000
OWNER, GUEST = "owner@acme.example", "guest@else.example"


class Setup:
    def __init__(self, w: World, processor: DataSourceEntitiesProcessor, other: World) -> None:
        self.w, self.processor, self.other = w, processor, other
        self.records: dict[str, FileRecord] = {}

    async def item(self, name: str, account: str, at: int | None) -> None:
        if at is not None:
            assert await self.processor.source_accounts(APP).before_grants([(GUEST, account, at)])
        record = self.records.setdefault(name, FileRecord(
            id=str(uuid.uuid4()), org_id=self.w.org, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id="drive-1",
            external_record_id=f"{name}-{uuid.uuid4().hex[:8]}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=Connectors.ONEDRIVE, connector_id=APP, is_file=True, extension="pdf",
            mime_type="application/pdf", inherit_permissions=False, rewrite_permissions=True,
        ))
        await self.processor.on_new_records([(record, [
            Permission(email=OWNER, type=PermissionType.OWNER, entity_type=EntityType.USER),
            Permission(email=GUEST, external_id=account, type=PermissionType.READ, entity_type=EntityType.USER),
        ])])

    async def reads(self, w: World, user: str) -> set[str]:
        return {name for name, r in self.records.items() if await w.allowed(user, r.id)}


@pytest.fixture
async def setup(pg_provider, pg_db, org_ctx) -> AsyncIterator[Setup]:
    org, other_org = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    with org_ctx(other_org):
        other = World(pg_provider, other_org)
        await other.nodes("organizations", {"_key": other_org, "isActive": True, "accountType": "enterprise"})
        await other.nodes("users", {"_key": "u-elsewhere", "userId": "uid-elsewhere", "email": GUEST, "isActive": True})
        await other.edge("belongsTo", ("users", "u-elsewhere"), ("organizations", other_org), entityType="ORGANIZATION")
    with org_ctx(org):
        w = World(pg_provider, org)
        await w.nodes("organizations", {"_key": org, "isActive": True, "accountType": "enterprise"})
        await w.nodes("apps", {"_key": APP, "type": Connectors.ONEDRIVE.value, "isActive": True, "createdBy": "uid-owner"})
        for key, email in (("u-owner", OWNER), ("u-guest", GUEST)):
            await w.nodes("users", {"_key": key, "userId": f"uid-{key}", "email": email, "isActive": True})
            await w.edge("belongsTo", ("users", key), ("organizations", org), entityType="ORGANIZATION")
        processor = DataSourceEntitiesProcessor(logging.getLogger("t"), GraphDataStore(logging.getLogger("t"), pg_provider), InMemoryConfigService())
        processor.org_id = org
        processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
        await processor.on_new_app_users([
            AppUser(app_name=Connectors.ONEDRIVE, connector_id=APP, source_user_id="u-src-owner", email=OWNER,
                    full_name="owner", is_active=True),
            # In no listing of the connector: linked with no account of its own.
            AppUser(app_name=Connectors.ONEDRIVE, connector_id=APP, source_user_id="", email=GUEST, full_name="guest",
                    is_active=True),
        ])
    yield Setup(w, processor, other)    # outside both orgs: the test binds each in turn
    for o in (org, other_org):
        with org_ctx(o):
            await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
            await pg_db.run(lambda tx, o=o: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


@pytest.mark.parametrize("order", ["present_first", "past_first"])
async def test_the_account_seen_later_keeps_the_address_in_either_order(setup: Setup, org_ctx, order: str) -> None:
    items = {"present": ("acct-new", PRESENT), "past": ("acct-old", PAST)}
    with org_ctx(setup.w.org):
        for which in (("present", "past") if order == "present_first" else ("past", "present")):
            await setup.item(which, *items[which])
        await setup.item("present", *items["present"])      # read again: back after the one fail-closed removal
        await setup.item("guessed", "acct-guessed", None)
        assert await setup.reads(setup.w, "u-guest") == {"present"}
        assert await setup.reads(setup.w, "u-owner") == {"present", "past", "guessed"}
        await setup.item("past", *items["past"])            # a later run reads the past item again
        assert await setup.reads(setup.w, "u-guest") == {"present"}
    with org_ctx(setup.other.org):
        assert await setup.reads(setup.other, "u-elsewhere") == set()
