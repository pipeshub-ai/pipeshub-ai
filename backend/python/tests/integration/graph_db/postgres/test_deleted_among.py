"""``deleted_among`` (the ``deleted`` list of ``/chat/records/access``) on PostgreSQL, against a real database: only the
bound organization's records, record groups and apps are considered, so a node of another organization, even one under
the same id, is answered as no node at all. Neo4j and ArangoDB run it in ``../test_deleted_among_real_backends.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.api.routes.chatbot import deleted_among

from .test_legacy_migrations import orgs as orgs

if TYPE_CHECKING:
    from collections.abc import Callable

    from .test_access import World

pytestmark = pytest.mark.integration


async def _seed(w: World, *, deleted: set[str], live: set[str], groups: set[str], apps: set[str],
                orgless: set[str] = frozenset(), orgless_groups: set[str] = frozenset()) -> None:
    await w.nodes("organizations", {"_key": w.org, "accountType": "enterprise", "name": "o", "isActive": True,
                                    "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    for app in apps:
        await w.nodes("apps", {"_key": app, "name": app, "type": "DRIVE", "appGroup": "Google Workspace", "scope": "team",
                               "isActive": False, "createdAtTimestamp": 1})
        await w.edge("orgAppRelation", ("organizations", w.org), ("apps", app), createdAtTimestamp=1)
    for key in deleted | live:
        await w.nodes("records", {"_key": key, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
                                  "origin": "CONNECTOR", "connectorId": "c", "createdAtTimestamp": 1, "isDeleted": key in deleted})
    for key in groups:
        await w.nodes("recordGroups", {"_key": key, "groupName": key, "groupType": "DRIVE", "connectorName": "DRIVE",
                                       "createdAtTimestamp": 1})
    connector = sorted(apps)[0]
    # Stored without an orgId (World.nodes would stamp one): absent on the record, "" on the group.
    for key in orgless:
        await w.p.batch_upsert_nodes([{"_key": key, "recordName": key, "externalRecordId": f"ext-{key}", "recordType": "FILE",
                                       "origin": "CONNECTOR", "connectorId": connector, "createdAtTimestamp": 1, "isDeleted": False}],
                                     "records")
    for key in orgless_groups:
        await w.p.batch_upsert_nodes([{"_key": key, "orgId": "", "groupName": key, "groupType": "DRIVE", "connectorName": "DRIVE",
                                       "connectorId": connector, "createdAtTimestamp": 1}], "recordGroups")


async def test_only_the_bound_organizations_nodes_are_said_apart(orgs: Callable[[], World], org_ctx) -> None:
    mine, theirs = orgs(), orgs()
    with org_ctx(theirs.org):
        # The other organization holds a live node under every id the caller asks, and some of its own.
        await _seed(theirs, deleted={"t-deleted"}, live={"live", "deleted", "folder", "kb", "gone", "t-live"},
                    groups={"live", "folder", "t-folder"}, apps={"kb", "t-app"}, orgless={"t-orgless"}, orgless_groups={"t-orgless-group"})
    asked = ["live", "deleted", "folder", "kb", "gone", "t-live", "t-deleted", "t-folder", "t-app", "orgless", "orgless-group",
             "t-orgless", "t-orgless-group"]
    with org_ctx(mine.org):
        before = await deleted_among(mine.p, asked, mine.org)
        await _seed(mine, deleted={"deleted"}, live={"live"}, groups={"folder"}, apps={"kb"},
                    orgless={"orgless"}, orgless_groups={"orgless-group"})
        after = await deleted_among(mine.p, asked, mine.org)
    # Before the caller has any node, every id reads as gone; after, only its deleted record and the ids it lacks. Its
    # record and group stored without an orgId are its own (the partition and their connector say so).
    assert before == set(asked)
    assert after == {"deleted", "gone", "t-live", "t-deleted", "t-folder", "t-app", "t-orgless", "t-orgless-group"}
