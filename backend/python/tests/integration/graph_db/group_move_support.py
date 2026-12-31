"""A stand-in group's grants move to the person it stood for (``migrate_group_to_user_by_external_id``) while a record it was granted is
gone, in the trash, or gone and made again under its key: one scenario for every graph store.

A grant is written only after its node, so a grant whose node is missing is one whose node was deleted: it opens nothing and goes with the
group. The person loses nothing by it: a record in the trash still has its node, and one that comes back is written with the grants its source
lists then, theirs among them or not.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.models.entities import AppUserGroup, FileRecord, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from tests.integration.graph_db import grant_writers_support as gw
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

R, U, P, G = gw.R, gw.U, gw.P, "groups"
JOB = "grant-writers"
CASES = ["one_gone", "all_gone", "in_the_trash", "back_and_still_listed", "back_and_listed_for_another"]
logger = logging.getLogger("group-move-it")


async def held_by(graph: Any, user: str, w: gw.World) -> dict[str, str]:  # noqa: ANN401
    """The user's role on each of the two shared records it holds a grant on."""
    return {r: e["role"] for r in (w.shared, w.replaced) if (e := await graph.get_edge(user, U, r, R, P))}


async def the_group_goes_and_its_person_keeps_what_is_there(graph: Any, drop: Callable[[list[str]], Awaitable[object]], case: str) -> None:  # noqa: ANN401
    """``drop`` deletes records and leaves their grants where the store can keep a grant without its node."""
    w = await gw.seed(graph, 1, 1)
    user, other, group = w.users[0], w.users[1], f"gw-group-{w.conn}"
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), InMemoryConfigService())
    processor.org_id = w.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    try:
        with for_org(w.org, job=JOB):
            await graph.batch_upsert_user_groups([AppUserGroup(id=group, org_id=w.org, app_name=Connectors.CONFLUENCE, connector_id=w.conn,
                                                               source_user_group_id="account-1", name="account-1")])
            await graph.batch_create_edges([{"from_id": group, "from_collection": G, "to_id": r, "to_collection": R, "type": "GROUP", "role": "WRITER",
                                             "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for r in (w.shared, w.replaced)], P)
            if case == "in_the_trash":
                await graph.update_node(w.replaced, R, {"isDeleted": True})
            else:
                await drop([w.shared, w.replaced] if case == "all_gone" else [w.replaced])

            await processor.migrate_group_to_user_by_external_id("account-1", f"{user}@example.com", w.conn)

            there = {"all_gone": [], "in_the_trash": [w.shared, w.replaced]}.get(case, [w.shared])
            assert await held_by(graph, user, w) == dict.fromkeys(there, "WRITER")
            assert await graph.get_document(group, G) is None
            assert await graph.get_edges_from_node(f"{G}/{group}", P, raise_on_error=True) == []
            if case.startswith("back"):
                listed = user if case == "back_and_still_listed" else other
                await processor.on_new_records([(FileRecord(
                    id=w.replaced, org_id=w.org, record_name="back", record_type=RecordType.FILE, external_record_id=f"e-{w.replaced}", version=0,
                    origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=w.conn, is_file=True, extension="txt",
                    mime_type="text/plain", inherit_permissions=False,
                ), [Permission(email=f"{listed}@example.com", type=PermissionType.WRITE, entity_type=EntityType.USER)])])
                assert await graph.get_document(w.replaced, R) is not None
                holds = {u: w.replaced in await held_by(graph, u, w) for u in (user, other)}
                assert holds == {user: listed == user, other: listed == other}
    finally:
        try:
            with for_org(w.org, job=JOB):
                await graph.delete_edges_from(group, G, P)
                await graph.delete_nodes([group], G)
                await graph.delete_nodes([w.shared, w.replaced], "files")
        finally:
            await gw.remove(graph, w)
