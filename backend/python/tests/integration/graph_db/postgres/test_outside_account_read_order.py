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
from app.connectors.core.constants import ConnectorStateKeys
from app.models.entities import AppUser, FileRecord, RecordGroupType, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.time_conversion import get_epoch_timestamp_in_ms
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

    async def full_sync_owed(self) -> bool:
        app = await self.processor.data_store_provider.graph_provider.get_document(APP, "apps", raise_on_error=True)
        return app.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True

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
        # The holder's own grants went after its item was read, or the earlier account's went and it may have another address.
        assert await setup.full_sync_owed()
        await setup.item("present", *items["present"])      # read again: back after the one fail-closed removal
        await setup.item("guessed", "acct-guessed", None)
        assert await setup.reads(setup.w, "u-guest") == {"present"}
        assert await setup.reads(setup.w, "u-owner") == {"present", "past", "guessed"}
        await setup.item("past", *items["past"])            # a later run reads the past item again
        assert await setup.reads(setup.w, "u-guest") == {"present"}
    with org_ctx(setup.other.org):
        assert await setup.reads(setup.other, "u-elsewhere") == set()


@pytest.mark.parametrize("order", ["own_first", "other_first"])
async def test_a_holder_without_a_time_is_judged_alike_in_either_order(setup: Setup, org_ctx, order: str) -> None:
    """An account noted without a time held the address until now: another one shown before now leaves it to nobody,
    whichever of the two dated items is read first."""
    items = {"own": ("acct-own", PRESENT), "other": ("acct-other", PAST)}
    with org_ctx(setup.w.org):
        assert await setup.processor.source_accounts(APP).before_grants([(GUEST, "acct-own")])
        await setup.item("own", "acct-own", None)
        assert await setup.reads(setup.w, "u-guest") == {"own"}
        for which in (("own", "other") if order == "own_first" else ("other", "own")) * 2:      # and once more
            await setup.item(which, *items[which])
        assert await setup.reads(setup.w, "u-guest") == set()
        assert await setup.reads(setup.w, "u-owner") == {"own", "other"}
    with org_ctx(setup.other.org):
        assert await setup.reads(setup.other, "u-elsewhere") == set()


async def test_someone_whose_account_left_reads_what_they_join_under_their_own(setup: Setup, org_ctx) -> None:
    """A listed account leaves the source: its address reads its items until another account is shown with it. One shown
    before it left opens nothing; shown after, it holds the address, and what was refused is owed a full sync."""
    now = get_epoch_timestamp_in_ms()
    with org_ctx(setup.w.org):
        await setup.processor.on_new_app_users([AppUser(
            app_name=Connectors.ONEDRIVE, connector_id=APP, source_user_id="acct-left", email=GUEST, full_name="guest", is_active=True)])
        await setup.item("work", "acct-left", None)
        await setup.processor.source_accounts(APP).note_unlisted([("u-src-owner", OWNER)])
        assert await setup.reads(setup.w, "u-guest") == {"work"}

        await setup.item("before", "acct-own", now - 86_400_000)
        assert await setup.reads(setup.w, "u-guest") == set()
        assert not await setup.full_sync_owed()
        await setup.item("after", "acct-own", now + 86_400_000)
        assert await setup.full_sync_owed()
        await setup.item("work", "acct-left", None)
        await setup.item("before", "acct-own", now - 86_400_000)
        assert await setup.reads(setup.w, "u-guest") == {"before", "after"}
        assert await setup.reads(setup.w, "u-owner") == {"work", "before", "after"}
    with org_ctx(setup.other.org):
        assert await setup.reads(setup.other, "u-elsewhere") == set()
