"""``remove_principal_grant`` on PostgreSQL: the one grant a user, a group or a person holds on a record itself goes
when the source announces its removal, before the record's new state is read; nobody else's does. The
Neo4j and ArangoDB cases are in ``graph_permissions/connectors/test_box_events_write_path.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore

from .test_access import APP, World, rec
from .test_identity import member, w  # noqa: F401  (the fixture)

pytestmark = pytest.mark.integration


def _processor(world: World) -> DataSourceEntitiesProcessor:
    log = logging.getLogger("t")
    processor = DataSourceEntitiesProcessor(log, GraphDataStore(log, world.p), MagicMock())
    processor.org_id = world.org
    processor.messaging_producer = MagicMock(send_message=AsyncMock(return_value=True), send_messages=AsyncMock(return_value=[]))
    return processor


async def _holders(world: World, key: str) -> set[tuple[str, str]]:
    return {(e["from_collection"], e["from_id"]) for e in await world.p.get_edges_to_node(f"records/{key}", "permission")}


async def _seed(world: World) -> None:
    await member(world, "ua", userId="ua", email="ann@x.com")
    await member(world, "ub", userId="ub", email="bo@x.com")
    await world.nodes("groups", {"_key": "g"})
    await world.nodes("person", {"_key": "p1", "email": "out@y.com", "orgId": world.org})
    await world.nodes("organizations", {"_key": "o1"})
    for key in ("r1", "r2"):
        await world.nodes("records", rec(key, externalRecordId=f"ext-{key}", recordType="FILE", origin="CONNECTOR",
                                            connectorName="BOX", version=0, createdAtTimestamp=1, updatedAtTimestamp=1))
        for who, kind in ((("users", "ua"), "USER"), (("users", "ub"), "USER"), (("groups", "g"), "GROUP"),
                          (("person", "p1"), "USER"), (("organizations", "o1"), "ORG")):
            await world.edge("permission", who, ("records", key), type=kind, role="READER")


@pytest.mark.parametrize("principal_type, principal_id, gone", [
    ("USER", "ub", ("users", "ub")),
    ("GROUP", "g", ("groups", "g")),
    ("PERSON", "p1", ("person", "p1")),
])
async def test_only_the_named_principals_own_grant_on_the_named_record_goes(
    w: World, principal_type: str, principal_id: str, gone: tuple[str, str],  # noqa: F811
) -> None:
    await _seed(w)
    everyone = {("users", "ua"), ("users", "ub"), ("groups", "g"), ("person", "p1"), ("organizations", "o1")}

    removed = await _processor(w).remove_principal_grant(APP, "ext-r1", principal_type, principal_id)

    assert removed == 1
    assert await _holders(w, "r1") == everyone - {gone}
    assert await _holders(w, "r2") == everyone


async def test_nothing_goes_for_a_record_or_a_grant_that_is_not_there(w: World) -> None:  # noqa: F811
    await _seed(w)
    processor = _processor(w)

    assert await processor.remove_principal_grant(APP, "ext-missing", "USER", "ub") == 0
    assert await processor.remove_principal_grant("other-app", "ext-r1", "USER", "ub") == 0
    assert await processor.remove_principal_grant(APP, "ext-r1", "USER", "nobody") == 0
    assert await processor.remove_principal_grant(APP, "ext-r1", "USER", "ub") == 1
    assert await processor.remove_principal_grant(APP, "ext-r1", "USER", "ub") == 0


async def test_an_unknown_principal_type_is_refused(w: World) -> None:  # noqa: F811
    with pytest.raises(ValueError):
        await _processor(w).remove_principal_grant(APP, "ext-r1", "ORG", "o1")
