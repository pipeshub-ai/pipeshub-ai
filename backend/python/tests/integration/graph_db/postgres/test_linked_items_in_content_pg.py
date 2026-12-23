"""A record's content names the linked records its reader can open, on PostgreSQL: the records and the readers of
``tests/integration/graph_permissions/test_linked_items_in_content.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_permissions.test_linked_items_in_content import (
    GROUPS,
    LINKED,
    PLACE,
    READERS,
    content,
    named,
)

from .test_access import APP, World, rec
from .test_access import w as w  # the fixture

pytestmark = pytest.mark.integration


@pytest.fixture
async def ticket(w: World) -> World:
    await w.nodes("users", *({"_key": u, "userId": f"{u}-ext", "email": f"{u}@example.com"} for u in READERS))
    await w.nodes("recordGroups", *({"_key": g, "groupName": g, "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"} for g in GROUPS))
    await w.nodes("records", *(rec(r, recordName=LINKED.get(r, r)) for r in PLACE))
    for group, users in GROUPS.items():
        await w.child(("apps", APP), ("recordGroups", group), inherits=False)
        for user in users:
            await w.edge("permission", ("users", user), ("recordGroups", group), type="USER", role="READER")
    for user in READERS:
        await w.edge("userAppRelation", ("users", user), ("apps", APP))
    for record, group in PLACE.items():
        await w.child(("recordGroups", group), ("records", record), inherits=False)
        await w.edge("belongsTo", ("records", record), ("recordGroups", group))
    return w


@pytest.mark.parametrize("user", READERS)
async def test_the_content_names_the_linked_records_this_reader_can_open(ticket: World, user: str) -> None:
    assert named(await content(ticket.p, f"{user}-ext", ticket.org)) == READERS[user]


async def test_a_reader_of_another_organization_is_named_nothing(ticket: World) -> None:
    assert named(await content(ticket.p, "li-all-ext", "another-org")) == set()
