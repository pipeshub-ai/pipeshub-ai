"""What a connector's delete needs of a graph store, on the real one: the real request, event handler, delete run and
storage-release loop, with the settings, the broker and the stored files in memory (``tests/support/connector_delete_world.py``).

A connector left DELETING without a record of its delete is found and deleted, in every org and in none but its own. A delete the
store refuses puts the connector back as it was, once, and a connector that is gone is never created again by that."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import CollectionNames
from app.connectors.services import event_service, storage_release
from app.connectors.services.connector_delete_request import request_connector_delete
from app.connectors.services.late_write_sweep import GRACE_MS, LateWriteSweeper
from app.core.org_context import for_org
from tests.support.connector_delete_world import (
    MINUTE_MS,
    World,
    install,
    logger,
    runs_end,
)

if TYPE_CHECKING:
    import pytest

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

APPS, RECORDS, ORGS = CollectionNames.APPS.value, CollectionNames.RECORDS.value, CollectionNames.ORGS.value


class DeletesOn:
    """Two fresh orgs on ``graph`` and the services that delete their connectors."""

    def __init__(self, graph: IGraphDBProvider, monkeypatch: pytest.MonkeyPatch) -> None:
        self.graph, self.monkeypatch = graph, monkeypatch
        self.world = install(World(), monkeypatch)
        self.world.graph = graph  # type: ignore[assignment]
        self.orgs = [uuid.uuid4().hex[:24] for _ in range(2)]

    async def start(self) -> DeletesOn:
        for org in self.orgs:
            with for_org(org, job="test"):
                await self.graph.batch_upsert_nodes([{"id": org, "name": "Org", "isActive": True, "accountType": "enterprise"}], ORGS)
        # The store may be shared with other tests: the search asks every org, as it does in service, and looks into these two.
        real = self.graph.get_all_orgs

        async def these_orgs(**kw: Any) -> list[dict]:  # noqa: ANN401
            return [o for o in await real(**kw) if (o.get("_key") or o.get("id")) in self.orgs]

        self.monkeypatch.setattr(self.graph, "get_all_orgs", these_orgs)
        return self

    async def connector(self, org: str, *, minutes_ago: int = 0, names_its_org: bool = True, **fields: Any) -> str:  # noqa: ANN401
        """A connector with one record, its fields last written ``minutes_ago``."""
        connector_id = str(uuid.uuid4())
        app = {
            "id": connector_id, "name": "Sales", "type": "Drive", "appGroup": "Google Workspace", "scope": "team", "isActive": False,
            "createdBy": "u-1", "createdAtTimestamp": self.world.now, "updatedAtTimestamp": self.world.now - minutes_ago * MINUTE_MS,
            "vectorMembershipBackfilled": True, **({"orgId": org} if names_its_org else {}), **fields,
        }
        with for_org(org, job="test"):
            await self.graph.batch_upsert_nodes([app], APPS)
            await self.graph.batch_create_edges([{
                "from_id": org, "from_collection": ORGS, "to_id": connector_id, "to_collection": APPS, "createdAtTimestamp": self.world.now,
            }], CollectionNames.ORG_APP_RELATION.value)
            await self.graph.batch_upsert_nodes([{
                "id": f"r-{connector_id}", "orgId": org, "connectorId": connector_id, "connectorName": "DRIVE", "recordName": "r", "externalRecordId": "x",
                "recordType": "FILE", "origin": "CONNECTOR", "version": 0, "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED",
                "createdAtTimestamp": self.world.now, "updatedAtTimestamp": self.world.now,
            }], RECORDS)
        return connector_id

    async def app(self, org: str, connector_id: str) -> dict | None:
        with for_org(org, job="test"):
            return await self.graph.get_document(connector_id, APPS, raise_on_error=True)

    async def is_there(self, org: str, connector_id: str) -> tuple[bool, bool]:
        """Whether the connector and its record are."""
        with for_org(org, job="test"):
            record = await self.graph.get_document(f"r-{connector_id}", RECORDS, raise_on_error=True)
        return await self.app(org, connector_id) is not None, record is not None

    async def ask(self, org: str, connector_id: str) -> None:
        with for_org(org, job="test"):
            assert await request_connector_delete(
                self.graph, self.world.broker, org, connector_id, await self.app(org, connector_id) or {},
                config_service=self.world.settings, actor="u-1", logger=logger,
            )
        await self.handle_the_events()

    async def handle_the_events(self) -> None:
        await self.world.consume()
        await runs_end()

    def refuse_the_delete(self) -> AsyncMock:
        refusing = AsyncMock(return_value={"success": False, "error": "refused before anything was deleted"})
        self.monkeypatch.setattr(self.graph, "delete_connector_instance", refusing)
        return refusing


GONE, THERE = (False, False), (True, True)


async def assert_marks_without_a_record_are_found(deletes: DeletesOn) -> None:
    ours, theirs = deletes.orgs
    stuck = await deletes.connector(ours, status="DELETING", minutes_ago=20)
    unnamed = await deletes.connector(ours, status="DELETING", minutes_ago=20, names_its_org=False)
    just_marked = await deletes.connector(ours, status="DELETING", minutes_ago=1)
    in_use = await deletes.connector(ours, status="IDLE", minutes_ago=20, isActive=True)
    knowledge_base = await deletes.connector(ours, status="DELETING", minutes_ago=20, type="KB")
    of_the_other_org = await deletes.connector(theirs, status="DELETING", minutes_ago=20)

    assert await deletes.world.tick() == "started"

    assert await deletes.is_there(ours, stuck) == GONE
    assert await deletes.is_there(ours, unnamed) == GONE
    assert await deletes.is_there(theirs, of_the_other_org) == GONE
    assert await deletes.is_there(ours, just_marked) == THERE
    assert await deletes.is_there(ours, in_use) == THERE
    # A knowledge base is finished by its own service; it is only recorded here.
    assert await deletes.is_there(ours, knowledge_base) == THERE
    assert "state" not in deletes.world.note()
    assert (deletes.world.note()["orgId"], deletes.world.note()["connectorId"]) == (ours, knowledge_base)
    assert sorted(e["payload"]["connectorId"] for e in deletes.world.cleanup_events if e["eventType"] == "deleteConnectorEntities") == sorted(
        [stuck, unnamed, of_the_other_org])


async def assert_a_refused_delete_puts_the_connector_back_once(deletes: DeletesOn) -> None:
    org = deletes.orgs[0]
    connector_id = await deletes.connector(org, status="IDLE", isActive=True)
    refusing = deletes.refuse_the_delete()

    await deletes.ask(org, connector_id)

    app = await deletes.app(org, connector_id)
    assert app is not None and app.get("status") is None and app["isActive"] is True, app
    assert refusing.await_count == 1 + len(event_service._DELETE_TRY_WAITS_S)
    assert len(deletes.world.told) == 1 and deletes.world.owed() == []

    # Turned off since, and the same event delivered once more: nothing is written over it, deleted or told.
    with for_org(org, job="test"):
        await deletes.graph.update_node(connector_id, APPS, {"isActive": False})
        await event_service.EventService(logger, deletes.world.container, deletes.graph).process_event(
            "drive.delete", {"orgId": org, "connectorId": connector_id, "previousIsActive": True})
    await runs_end()
    assert (await deletes.app(org, connector_id) or {})["isActive"] is False
    assert refusing.await_count == 1 + len(event_service._DELETE_TRY_WAITS_S) and len(deletes.world.told) == 1


async def assert_a_put_back_never_creates_a_connector_that_is_gone(deletes: DeletesOn) -> None:
    """The process stopped after it decided to put the connector back, and the connector goes before the next one writes it."""
    org = deletes.orgs[0]
    connector_id = await deletes.connector(org, status="IDLE", isActive=True)
    delete = deletes.graph.delete_connector_instance
    deletes.refuse_the_delete()
    restore = event_service.EventService._restore

    async def goes_first(service: event_service.EventService, run: Any) -> None:  # noqa: ANN401
        assert (await storage_release.read_pending_storage_release(deletes.world.settings, org, connector_id) or {})["state"] == storage_release.PUT_BACK
        with for_org(org, job="test"):
            assert (await delete(connector_id=connector_id, org_id=org))["success"] is True
        await restore(service, run)

    deletes.monkeypatch.setattr(event_service.EventService, "_restore", goes_first)

    await deletes.ask(org, connector_id)

    assert await deletes.is_there(org, connector_id) == GONE
    assert deletes.world.told == []


async def assert_the_link_reconcilers_row_goes_with_the_late_writes(deletes: DeletesOn) -> None:
    org, states = deletes.orgs[0], CollectionNames.LINK_STATES.value
    gone, other = await deletes.connector(org, status="IDLE"), await deletes.connector(org, status="IDLE")
    rows = [f"catchup:{gone}", f"catchup:{other}", f"reconcile:{org}"]
    with for_org(org, job="test"):
        await deletes.graph.batch_upsert_nodes([{"id": row, "orgId": org, "kind": row.partition(":")[0]} for row in rows], states)
    await deletes.ask(org, gone)

    sweeper = LateWriteSweeper(
        logger=logger, graph_provider=deletes.graph, config_service=deletes.world.settings,
        lock=AsyncMock(try_acquire=AsyncMock(return_value=True)), processor_for=AsyncMock(),
        now_ms=lambda: deletes.world.now + GRACE_MS + 1,
    )
    assert await sweeper.tick() == {"swept": 1}

    with for_org(org, job="test"):
        left = [row for row in rows if await deletes.graph.get_document(row, states, raise_on_error=True)]
    assert left == rows[1:]


CASES = {
    "found": assert_marks_without_a_record_are_found,
    "put_back": assert_a_refused_delete_puts_the_connector_back_once,
    "never_created": assert_a_put_back_never_creates_a_connector_that_is_gone,
    "link_state": assert_the_link_reconcilers_row_goes_with_the_late_writes,
}
