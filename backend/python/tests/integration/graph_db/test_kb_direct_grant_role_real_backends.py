"""A user's direct grant on a knowledge base counts only with a knowledge-base role, on every store.

OWNER, WRITER and READER count, and a retired role reads as READER. A direct grant with no role gives no access:
the knowledge base stays out of the connector gate and of every read that opens its records (the batch check,
search, the entity context, the record detail, the hub's access). The controls keep their access: a READER grant,
a retired role, and a team's role-less grant read through the member's team role. A second knowledge base the
organization holds a READER grant on stays open to every member, the one with a role-less grant included.

A role-less direct grant next to a group's READER grant opens the record through the group, and its details show READER:
the role-less grant is no path of its own (shown as no role, which reads as owner). A direct READER grant next to a team's
shows the direct path, whatever order the store lists the paths in.

Neo4j and ArangoDB run here (backend-matrix); PostgreSQL runs ``build`` and ``check`` from
``postgres/test_kb_direct_grant_role_pg.py`` (pg-runtime).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

C = CollectionNames
# grantee name -> how the user reaches the knowledge base
GRANTS = {
    "norole": "a direct USER grant without a role",
    "reader": "a direct READER grant",
    "retired": "a direct COMMENTER grant (retired, reads as READER)",
    "member": "a team's role-less grant, the member holding READER in the team",
    "both": "a direct READER grant and the team's grant, holding READER in the team",
    "norole_group": "a direct USER grant without a role and a group's READER grant",
    "outsider": "nothing",
}
OPEN = {"reader", "retired", "member", "both"}
KB_ROLE = {name: "READER" if name in OPEN else None for name in GRANTS}
# The path a record's details show (accessType).
VIA = {"reader": "KNOWLEDGE_BASE", "retired": "KNOWLEDGE_BASE", "both": "KNOWLEDGE_BASE", "member": "KNOWLEDGE_BASE_TEAM"}
# Through a group's grant the batch check, the gate and the details open the record on every store. Not compared, as the stores
# differ there already (pre-existing): search, the entity context and the user's app list leave a group's knowledge base out on
# Neo4j and ArangoDB but not on PostgreSQL, and the details label the group's path differently (``check`` only asserts that the
# label is not the direct grant's).
NOT_COMPARED = {"norole_group": {"search", "entity", "user_apps", "detail_via"}}


def _edge(src: str, src_coll: str, dst: str, dst_coll: str, now: int, **extra: object) -> dict:
    return {"from_id": src, "from_collection": src_coll, "to_id": dst, "to_collection": dst_coll,
            "createdAtTimestamp": now, "updatedAtTimestamp": now, **extra}


async def build(graph: object, org_id: str, cleanup: contextlib.AsyncExitStack) -> tuple:
    """A knowledge base holding one indexed upload, a user for each entry of ``GRANTS``, and a second knowledge base with an
    upload that the organization holds a READER grant on. Returns what ``check`` reads."""
    run, now = uuid.uuid4().hex[:8], get_epoch_timestamp_in_ms()
    kb, doc, vrid, team, group = f"kb-{run}", f"doc-{run}", f"vr-{run}", f"team-{run}", f"grp-{run}"
    org_kb, org_doc = f"kborg-{run}", f"docorg-{run}"
    users = {name: (f"u-{name}-{run}", f"{name}-{run}") for name in GRANTS}   # name -> (graph key, userId)

    async def remove() -> None:
        for keys, collection in (([kb, org_kb], C.APPS.value), ([doc, org_doc], C.RECORDS.value), ([team], C.TEAMS.value), ([group], C.GROUPS.value),
                                 ([k for k, _ in users.values()], C.USERS.value), ([org_id], C.ORGS.value)):
            with contextlib.suppress(Exception):
                await graph.delete_nodes_and_edges(keys, collection)
    cleanup.push_async_callback(remove)

    assert await graph.batch_upsert_nodes(
        [{"id": org_id, "accountType": "individual", "isActive": True, "name": "kb role"}], collection=C.ORGS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": key, "userId": uid, "orgId": org_id, "email": f"{uid}@example.com", "fullName": name, "isActive": True,
          "createdAtTimestamp": now, "updatedAtTimestamp": now} for name, (key, uid) in users.items()],
        collection=C.USERS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": app, "orgId": org_id, "name": f"{app}", "type": Connectors.KNOWLEDGE_BASE.value, "appGroup": "Local Storage",
          "scope": "team", "isActive": True, "createdAtTimestamp": now, "updatedAtTimestamp": now} for app in (kb, org_kb)],
        collection=C.APPS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": team, "name": f"team {run}", "orgId": org_id, "createdBy": users["member"][0],
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=C.TEAMS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": group, "name": f"group {run}", "orgId": org_id, "groupType": "USER_GROUP", "connectorName": "KB",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=C.GROUPS.value)
    assert await graph.batch_upsert_nodes(
        [{"id": rid, "orgId": org_id, "recordName": "doc.txt", "externalRecordId": f"ext-{rid}", "recordType": "FILE",
          "origin": "UPLOAD", "connectorId": app, "connectorName": Connectors.KNOWLEDGE_BASE.value, "mimeType": "text/plain",
          "virtualRecordId": v, "indexingStatus": "COMPLETED", "isDeleted": False, "createdAtTimestamp": now,
          "updatedAtTimestamp": now} for rid, app, v in ((doc, kb, vrid), (org_doc, org_kb, f"vrorg-{run}"))],
        collection=C.RECORDS.value)

    key = {name: k for name, (k, _) in users.items()}
    assert await graph.batch_create_edges(
        [_edge(k, C.USERS.value, org_id, C.ORGS.value, now, entityType="ORGANIZATION") for k in key.values()],
        collection=C.BELONGS_TO.value)
    assert await graph.batch_create_edges(
        [_edge(doc, C.RECORDS.value, kb, C.APPS.value, now, entityType="KB"),
         _edge(org_doc, C.RECORDS.value, org_kb, C.APPS.value, now, entityType="KB")], collection=C.BELONGS_TO.value)
    assert await graph.batch_create_edges([
        _edge(key["norole"], C.USERS.value, kb, C.APPS.value, now, type="USER"),
        _edge(key["reader"], C.USERS.value, kb, C.APPS.value, now, type="USER", role="READER"),
        _edge(key["retired"], C.USERS.value, kb, C.APPS.value, now, type="USER", role="COMMENTER"),
        _edge(key["member"], C.USERS.value, team, C.TEAMS.value, now, type="USER", role="READER"),
        _edge(key["both"], C.USERS.value, kb, C.APPS.value, now, type="USER", role="READER"),
        _edge(key["both"], C.USERS.value, team, C.TEAMS.value, now, type="USER", role="READER"),
        _edge(team, C.TEAMS.value, kb, C.APPS.value, now, type="TEAM"),
        _edge(key["norole_group"], C.USERS.value, kb, C.APPS.value, now, type="USER"),
        _edge(key["norole_group"], C.USERS.value, group, C.GROUPS.value, now, type="USER", role="READER"),
        _edge(group, C.GROUPS.value, kb, C.APPS.value, now, type="GROUP", role="READER"),
        _edge(org_id, C.ORGS.value, org_kb, C.APPS.value, now, type="ORG", role="READER"),
    ], collection=C.PERMISSION.value)
    return graph, org_id, users, kb, doc, vrid, org_doc


async def seen(world: tuple) -> dict[str, dict[str, object]]:
    """What each read answers for each user."""
    graph, org_id, users, kb, doc, vrid, org_doc = world
    out: dict[str, dict[str, object]] = {}
    for name, (key, uid) in users.items():
        check = await graph.check_access(key, org_id, node_ids=[doc, org_doc], virtual_record_ids=[vrid])
        gated = await graph.get_gated_apps(key, org_id)
        v3 = await graph.get_knowledge_hub_access_v3(key, org_id)
        v2 = await graph.get_knowledge_hub_access_context_v2(key, org_id)
        own = await graph.get_user_apps(key)
        search = await graph.get_accessible_virtual_record_ids(uid, org_id, raise_on_error=True)
        entity = await graph.get_entity_access_context(uid, org_id) or {}
        detail = await graph.check_record_access_with_details(uid, org_id, doc)
        # The hub's root asked for the knowledge base by id: the row carries the role the app role path reads.
        root = await graph.get_knowledge_hub_root_nodes_v2(key, org_id, [kb], 10)
        shown = ((detail or {}).get("permissions") or [{}])[0]
        rows = [r for part in (root or {}).get("partitions") or [] for r in part.get("rows") or [] if r.get("id") == kb]
        out[name] = {
            "check": sorted(check.node_ids - {org_doc}), "org_wide": org_doc in check.node_ids, "check_vrid": sorted(check.records_by_vrid),
            "gated": kb in {(a or {}).get("_key") or (a or {}).get("id") for a in gated},
            "v3": kb in v3["gated_app_ids"], "v2": kb in v2["gated_app_ids"],
            "user_apps": kb in {(a or {}).get("_key") or (a or {}).get("id") for a in own},
            "search": search.get(vrid),
            "entity": kb in {(a or {}).get("_key") or (a or {}).get("id") for a in entity.get("apps") or []},
            "detail": detail is not None,
            "detail_role": shown.get("relationship"), "detail_via": shown.get("accessType"),
            "kb_role": await graph.get_user_kb_permission(kb, key, org_id=org_id),
            "app_role": rows[0].get("userRole") if rows else None,
        }
    return out


def expected(world: tuple) -> dict[str, dict[str, object]]:
    _, _, users, _, doc, vrid, _ = world
    want = {}
    for name in users:
        opens = name in OPEN or name == "norole_group"
        want[name] = {
            "check": [doc] if opens else [], "org_wide": True, "check_vrid": [vrid] if opens else [],
            "gated": opens, "v3": opens, "v2": opens, "user_apps": opens,
            "search": doc if opens else None, "entity": opens, "detail": opens, "kb_role": KB_ROLE[name], "app_role": KB_ROLE[name],
            "detail_role": "READER" if opens else None, "detail_via": VIA.get(name),
        }
        for k in NOT_COMPARED.get(name, ()):
            del want[name][k]
    return want


async def check(world: tuple) -> None:
    """The same answers on every store (PostgreSQL runs this from postgres/test_kb_direct_grant_role_pg.py)."""
    got, want = await seen(world), expected(world)
    wrong = {name: {k: (got[name][k], v) for k, v in want[name].items() if got[name][k] != v} for name in want}
    # The group's path is labelled per store, but it is never the role-less direct grant's.
    if got["norole_group"]["detail_via"] == "KNOWLEDGE_BASE":
        wrong["norole_group"]["detail_via"] = ("KNOWLEDGE_BASE", "not KNOWLEDGE_BASE")
    assert not any(wrong.values()), repr({name: diff for name, diff in wrong.items() if diff})


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple]:
    from tests.integration.graph_db.postgres.pg_support import OrgBound
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    log = logging.getLogger("kb-direct-grant-role-it")
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j" else connect_arango(log, "kb_direct_grant_role_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        org = f"org-kbrole-{uuid.uuid4().hex[:10]}"
        # Every call runs in the org, as a request would.
        yield await build(OrgBound(graph, org), org, cleanup)


async def test_a_direct_grant_on_a_knowledge_base_counts_only_with_a_role(world: tuple) -> None:
    await check(world)
