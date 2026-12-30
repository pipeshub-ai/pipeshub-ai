"""Reference model for people and date filters: pure Python, no store.

Real-store results are compared against ``allowed`` and ``readable_people``; ``seed_into`` writes the same world to a graph provider.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.core.org_context import for_org
from tests.unit.modules.retrieval.people_world import (
    PERSON_TO_RECORD_EDGES,
    ROLE_TO_EDGE,
    Edge,
    World,
    build_spec_world,
    generated_world,
)

__all__ = ["ROLE_EDGES", "allowed", "build_spec_world", "generated_world", "node", "readable_people", "seed_into", "token"]

# A local copy of the role mapping: the oracle must not depend on the code it checks.
ROLE_EDGES = ROLE_TO_EDGE
_BOUNDS = (
    ("source_created_after_ms", "created", True),
    ("source_created_before_ms", "created", False),
    ("source_updated_after_ms", "updated", True),
    ("source_updated_before_ms", "updated", False),
)


# A node is (collection, id): ids are unique only inside a collection, so a user and a person may share one.
NodeKey = tuple[str, str]


def _nodes(world: World) -> dict[NodeKey, dict]:
    return {**{("person", i): n for i, n in world.person_nodes.items()}, **{("users", i): n for i, n in world.users.items()}}


def token(user_id: str) -> str:
    """The id a user's token carries (``userId``) for the user node ``user_id``: never the graph key itself."""
    return f"tok-{user_id}"


def node(world: World, key: NodeKey) -> dict | None:
    """The user or person node ``key`` names, or None."""
    return _nodes(world).get(key)


def _readable(world: World, org_id: str, user_id: str) -> set[str]:
    """Records the user can open: a direct grant, a group they are in, or an org-wide grant, all inside their own org."""
    user = world.users.get(user_id)
    if user is None or user["org"] != org_id:
        return set()
    groups = {g["group"] for g in world.grants if g["kind"] == "member" and g["user"] == user_id}
    out = set()
    for g in world.grants:
        kind = g["kind"]
        if (kind == "user" and g["user"] == user_id) or (kind == "group" and g["group"] in groups) or (kind == "org" and g["org"] == org_id):
            rec = world.records.get(g["record"])
            if rec is not None and rec["org"] == org_id:
                out.add(g["record"])
    return out


def _same_person(world: World, org_id: str, keys: set[NodeKey]) -> set[NodeKey]:
    """The nodes of this org that are any of ``keys`` or share an email with one; nodes of other orgs resolve to nothing."""
    nodes = _nodes(world)
    emails = {nodes[k]["email"].lower() for k in keys if k in nodes and nodes[k]["org"] == org_id and nodes[k].get("email")}
    return {k for k, n in nodes.items() if n["org"] == org_id and (k in keys or (n.get("email") or "").lower() in emails)}


def _clause_nodes(world: World, org_id: str, user_id: str, clause: dict) -> set[NodeKey]:
    """The nodes a clause names: an id names the user and the person node of that id in the org, if any."""
    nodes = _nodes(world)
    wanted = {(c, i) for i in clause.get("ids") or () for c in ("users", "person") if nodes.get((c, i), {}).get("org") == org_id}
    by_email = {e.strip().lower() for e in clause.get("emails") or ()}
    wanted |= {k for k, n in nodes.items() if n["org"] == org_id and (n.get("email") or "").lower() in by_email}
    if clause.get("self") is True and nodes.get(("users", user_id), {}).get("org") == org_id:
        wanted.add(("users", user_id))
    return _same_person(world, org_id, wanted)


def _holders(world: World, record_ids: set[str], roles: tuple[str, ...]) -> dict[str, set[NodeKey]]:
    """record id -> the (collection, id) of the nodes that hold any of ``roles`` on it, following each role's edge direction."""
    wanted = {ROLE_EDGES[r] for r in roles}
    out: dict[str, set[str]] = {}
    for e in world.edges:
        if e.edge_type not in wanted:
            continue
        inbound = e.edge_type in PERSON_TO_RECORD_EDGES
        rec, person = (e.dst, (e.src_coll, e.src)) if inbound else (e.src, (e.dst_coll, e.dst))
        if (e.dst_coll if inbound else e.src_coll) == "records" and rec in record_ids:
            out.setdefault(rec, set()).add(person)
    return out


def _in_range(record: dict, time_range: dict[str, int]) -> bool:
    for key, field_name, lower in _BOUNDS:
        if key not in time_range or time_range[key] is None:
            continue
        value = record.get(field_name)
        if value is None or (value < time_range[key] if lower else value > time_range[key]):
            return False
    return True


def allowed(
    world: World, org_id: str, user_id: str, *,
    people: list[dict] | None, time_range: dict[str, int] | None,
) -> set[str]:
    """Record ids the user may see after every filter: OR inside a people clause, AND across clauses and bounds.

    ``time_range`` bounds are inclusive epoch milliseconds.
    """
    ids = _readable(world, org_id, user_id)
    if time_range:
        ids = {i for i in ids if _in_range(world.records[i], time_range)}
    for clause in people or ():
        who = _clause_nodes(world, org_id, user_id, clause)
        held = _holders(world, ids, tuple(clause["roles"]))
        ids = {i for i in ids if held.get(i, set()) & who}
    return ids


def readable_people(world: World, org_id: str, user_id: str, roles: tuple[str, ...]) -> set[str]:
    """Ids of the nodes (members or not) of the org that hold any of ``roles`` on a record the user can open."""
    held = _holders(world, _readable(world, org_id, user_id), roles)
    nodes = _nodes(world)
    return {p[1] for people in held.values() for p in people if p in nodes and nodes[p]["org"] == org_id}


if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager


class GraphWriter(Protocol):
    """The provider methods ``seed_into`` writes through."""

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str) -> object: ...

    async def batch_create_edges(self, edges: list[dict], collection: str) -> object: ...

    async def batch_create_entity_relations(self, edges: list[dict]) -> object: ...


_T = 1_700_000_000_000  # a fixed stamp for the fields every store requires


def _named(node: dict) -> dict:
    """A node's ``fullName`` when the world gives it a ``name`` (the person lookups match names)."""
    return {"fullName": node["name"]} if node.get("name") else {}


def _edge(src: tuple[str, str], dst: tuple[str, str], **props: object) -> dict:
    return {"from_collection": src[0], "from_id": src[1], "to_collection": dst[0], "to_id": dst[1], **props}


async def seed_into(
    provider: GraphWriter, world: World, *, org_scope: Callable[[str], AbstractContextManager[object]] | None = None,
) -> None:
    """Write ``world`` through ``batch_upsert_nodes``, ``batch_create_edges`` and ``batch_create_entity_relations``.

    ``org_scope(org_id)`` is a context manager for stores that bind writes to an org (the PostgreSQL provider); the default binds it as a job does.
    """
    scope = org_scope or (lambda org: for_org(org, job="people-oracle"))
    # Every org's nodes first: an edge may end in another org's node, and stores that match existing ends drop it otherwise.
    for org in world.orgs:
        mine = {i: r for i, r in world.records.items() if r["org"] == org}
        users = [u for u in world.users.values() if u["org"] == org]
        group_ids = sorted({g["group"] for g in world.grants if g["kind"] == "group" and world.records[g["record"]]["org"] == org}
                           | {g["group"] for g in world.grants if g["kind"] == "member" and world.users[g["user"]]["org"] == org})
        with scope(org):
            await provider.batch_upsert_nodes([{"_key": org, "name": org, "accountType": "enterprise", "isActive": True}], "organizations")
            await provider.batch_upsert_nodes([{"_key": a, "name": "Drive", "type": "DRIVE", "orgId": org, "appGroup": "Google Workspace", "scope": "team", "isActive": True, "createdAtTimestamp": _T}
                                               for a in _apps(world, org)], "apps")
            await provider.batch_upsert_nodes(
                [{"_key": _group(org, a), "groupName": _group(org, a), "connectorId": a, "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL",
                  "groupType": "DRIVE", "connectorName": "DRIVE", "createdAtTimestamp": _T} for a in _apps(world, org)],
                "recordGroups",
            )
            # userId is the token's id, unlike the graph key, so code that confuses the two finds no one.
            await provider.batch_upsert_nodes([{"_key": u["id"], "userId": token(u["id"]), "orgId": org, "email": u["email"], **_named(u)}
                                               for u in users], "users")
            await provider.batch_upsert_nodes(
                [{"_key": p["id"], "orgId": org, "email": p["email"], "createdAtTimestamp": _T, "updatedAtTimestamp": _T, **_named(p)}
                 for p in world.person_nodes.values() if p["org"] == org], "person",
            )
            await provider.batch_upsert_nodes([{"_key": g, "orgId": org, "groupName": g} for g in group_ids], "groups")
            # A space someone is granted is written also when no record is in it: a grant into a missing node is refused.
            spaces = sorted({r["space"] for r in mine.values() if r.get("space")}
                            | {g["space"] for g in world.grants if g["kind"] == "space" and world.users[g["user"]]["org"] == org})
            if spaces:
                await provider.batch_upsert_nodes(
                    [{"_key": space_group(org, sp), "groupName": sp, "connectorId": f"app-{org}", "orgId": org, "accessRule": "OPEN",
                      "permissionModel": "RECORD_LEVEL", "groupType": "DRIVE", "connectorName": "DRIVE", "createdAtTimestamp": _T}
                     for sp in spaces], "recordGroups",
                )
            await provider.batch_upsert_nodes([_record_doc(r, app_of(r)) for r in mine.values()], "records")
            if any(r.get("collection") for r in mine.values()):
                await provider.batch_upsert_nodes(
                    [{"_key": f"kb-{org}", "name": "Collection", "type": "KB", "orgId": org, "appGroup": "Local Storage",
                      "scope": "team", "isActive": True, "createdAtTimestamp": _T}], "apps",
                )
            # Named entities the org's records mention (``mentions``: entity keys), as the extraction writes them.
            named = sorted({e for r in mine.values() for e in r.get("mentions") or ()})
            if named:
                await provider.batch_upsert_nodes(
                    [{"_key": e, "orgId": org, "kind": "organization", "name": e, "normKey": e.casefold()} for e in named], "namedEntities",
                )
            # Departments the org's records are filed under (``departments``: names), one node per org and name.
            departments = sorted({d for r in mine.values() for d in r.get("departments") or ()})
            if departments:
                await provider.batch_upsert_nodes(
                    [{"_key": department_key(org, d), "orgId": org, "departmentName": d} for d in departments], "departments",
                )
            # A file's extension lives on its type node (files, or codeFiles for code), as the connectors write it.
            for coll in ("files", "codeFiles"):
                typed = [_type_doc(r) for r in mine.values() if r.get("extension") is not None and _type_coll(r) == coll]
                if typed:
                    await provider.batch_upsert_nodes(typed, coll)
    for org in world.orgs:
        mine = [i for i, r in world.records.items() if r["org"] == org]
        users = [u for u in world.users.values() if u["org"] == org]
        with scope(org):
            await provider.batch_create_edges([_edge(("organizations", org), ("apps", a), createdAtTimestamp=_T) for a in _apps(world, org)], "orgAppRelation")
            await provider.batch_create_edges(
                [_edge(("records", i), ("apps", f"kb-{org}") if world.records[i].get("collection")
                       else ("recordGroups", _parent_group(org, world.records[i])))
                 for i in mine if not world.records[i].get("noGroup")], "belongsTo",
            )
            mentioning = [(i, e) for i in mine for e in world.records[i].get("mentions") or ()]
            if mentioning:
                await provider.batch_create_edges(
                    [_edge(("records", i), ("namedEntities", e), orgId=org, mentionCount=1, createdAtTimestamp=_T, extractedNames=[e])
                     for i, e in mentioning], "mentionsEntity",
                )
            filed = [(i, d) for i in mine for d in world.records[i].get("departments") or ()]
            if filed:
                await provider.batch_create_edges(
                    [_edge(("records", i), ("departments", department_key(org, d)), createdAtTimestamp=_T) for i, d in filed],
                    "belongsToDepartment",
                )
            # A record in a space hangs under it and inherits its access, as a page of a wiki space does.
            in_space = [i for i in mine if world.records[i].get("space")]
            if in_space:
                space_groups = sorted({space_group(org, world.records[i]["space"]) for i in in_space})
                await provider.batch_create_edges(
                    [_edge(("recordGroups", g), ("apps", f"app-{org}"), createdAtTimestamp=_T) for g in space_groups], "belongsTo",
                )
                await provider.batch_create_edges(
                    [_edge(("records", i), ("recordGroups", space_group(org, world.records[i]["space"])), createdAtTimestamp=_T)
                     for i in in_space], "inheritPermissions",
                )
                await provider.batch_create_edges(
                    [*(_edge(("apps", f"app-{org}"), ("recordGroups", g), relationshipType="PARENT_CHILD", createdAtTimestamp=_T)
                       for g in space_groups),
                     *(_edge(("recordGroups", space_group(org, world.records[i]["space"])), ("records", i),
                             relationshipType="PARENT_CHILD", createdAtTimestamp=_T) for i in in_space)],
                    "nodeRelations",
                )
            # Folders (``parents``: record ids, possibly of another org): a parent record holds the record, as a
            # folder holds a file. ``noGroup`` leaves out the record's own BELONGS_TO edge, as a child folder in a
            # drive has none: its only way up is its parent folder.
            held = [(p, i) for i in mine for p in world.records[i].get("parents") or () if p in world.records]
            if held:
                await provider.batch_create_edges(
                    [_edge(("records", p), ("records", i), relationshipType="PARENT_CHILD", createdAtTimestamp=_T)
                     for p, i in held], "nodeRelations",
                )
            if any(world.records[i].get("collection") for i in mine):
                # Every member of the org reads the org's Collection: its records carry org-wide grants in the model.
                await provider.batch_create_edges([_edge(("organizations", org), ("apps", f"kb-{org}"), createdAtTimestamp=_T)], "orgAppRelation")
                await provider.batch_create_edges(
                    [_edge(("users", u["id"]), ("apps", f"kb-{org}"), type="USER", role="READER") for u in users], "permission",
                )
            await provider.batch_create_edges([_edge(("users", u["id"]), ("apps", a), syncState="NOT_STARTED", lastSyncUpdate=_T)
                                               for u in users for a in _apps(world, org)], "userAppRelation")
            # Membership of the org: what an org-wide grant reaches in the stores' access queries.
            await provider.batch_create_edges(
                [_edge(("users", u["id"]), ("organizations", org), entityType="ORGANIZATION", createdAtTimestamp=_T, updatedAtTimestamp=_T)
                 for u in users], "belongsTo",
            )
            typed = [i for i in mine if world.records[i].get("extension") is not None]
            if typed:
                await provider.batch_create_edges(
                    [_edge(("records", i), (_type_coll(world.records[i]), i), createdAtTimestamp=_T) for i in typed], "isOfType",
                )
            # The typed writer: one record and one person may share several roles, and the plain writer keeps one edge per pair.
            await provider.batch_create_entity_relations(
                [_edge((e.src_coll, e.src), (e.dst_coll, e.dst), edgeType=e.edge_type, origin="CONNECTOR", createdAtTimestamp=_T,
                       **({} if e.source_timestamp is None else {"sourceTimestamp": e.source_timestamp}))
                 for e in world.edges if _edge_org(world, e) == org],
            )
            await provider.batch_create_edges(_permission_edges(world, org), "permission")


def app_of(r: dict) -> str:
    """A record's connector: ``app-<org>``, or the one its ``app`` names (``{org}`` there is the record's org)."""
    return r["app"].replace("{org}", r["org"]) if r.get("app") else f"app-{r['org']}"


def _apps(world: World, org: str) -> list[str]:
    """The org's connectors: ``app-<org>`` and any other one of its records names."""
    return [f"app-{org}", *sorted({app_of(r) for r in world.records.values() if r["org"] == org} - {f"app-{org}"})]


def _group(org: str, app: str) -> str:
    return f"rg-{org}" if app == f"app-{org}" else f"rg-{app}"


def department_key(org: str, name: str) -> str:
    return f"dept-{org}-{name}"


def space_group(org: str, space: str) -> str:
    return f"rgs-{org}-{space}"


def _parent_group(org: str, r: dict) -> str:
    return space_group(org, r["space"]) if r.get("space") else _group(org, app_of(r))


def _record_doc(r: dict, app: str) -> dict:
    """A record of the org's connector, or (``collection``) an upload to the org's Collection."""
    in_collection = bool(r.get("collection"))
    doc = {"_key": r["id"], "orgId": r["org"], "recordName": r.get("name") or r["id"], "connectorId": f"kb-{r['org']}" if in_collection else app,
           "recordType": r["recordType"], "origin": "UPLOAD" if in_collection else "CONNECTOR", "externalRecordId": r["id"],
           "createdAtTimestamp": _T, "virtualRecordId": r.get("vrid") or f"v-{r['id']}", "isDeleted": bool(r.get("deleted")),
           "indexingStatus": r.get("status") or "COMPLETED"}
    # Title-match worlds: a record whose content is not indexed yet, a stub, an internal record.
    if r.get("noVrid"):
        del doc["virtualRecordId"]
    for key, field_name in (("indexedCopy", "hasIndexedCopy"), ("placeholder", "isPlaceholder"), ("internal", "isInternal")):
        if r.get(key) is not None:
            doc[field_name] = bool(r[key])
    if r.get("created") is not None:
        doc["sourceCreatedAtTimestamp"] = r["created"]
    if r.get("updated") is not None:
        doc["sourceLastModifiedTimestamp"] = r["updated"]
    if r.get("mimeType") is not None:
        doc["mimeType"] = r["mimeType"]
    if r.get("rule") is not None:
        doc["accessRule"] = r["rule"]
    return doc


def _type_coll(r: dict) -> str:
    return "codeFiles" if r["recordType"] == "CODE_FILE" else "files"


def _type_doc(r: dict) -> dict:
    return {"_key": r["id"], "orgId": r["org"], "name": r["id"], "isFile": True, "extension": r["extension"]}


def _edge_org(world: World, e: Edge) -> str | None:
    """The org that owns an edge: the org of its record end."""
    record = e.src if e.src_coll == "records" else e.dst
    return world.records[record]["org"] if record in world.records else None


def _permission_edges(world: World, org: str) -> list[dict]:
    out = []
    for g in world.grants:
        kind = g["kind"]
        if kind == "member" and world.users[g["user"]]["org"] == org:
            out.append(_edge(("users", g["user"]), ("groups", g["group"]), type="USER", role="READER"))
        elif kind == "space" and world.users[g["user"]]["org"] == org:
            out.append(_edge(("users", g["user"]), ("recordGroups", space_group(org, g["space"])), type="USER", role="READER"))
        elif world.records.get(g.get("record"), {}).get("org") == org:
            if kind == "user":
                out.append(_edge(("users", g["user"]), ("records", g["record"]), type="USER", role="READER"))
            elif kind == "group":
                out.append(_edge(("groups", g["group"]), ("records", g["record"]), type="GROUP", role="READER"))
            elif kind == "org":
                out.append(_edge(("organizations", g["org"]), ("records", g["record"]), type="ORG", role="READER"))
    return out
