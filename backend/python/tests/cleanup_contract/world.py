"""The world the cleanup contract runs in, written only through ``IGraphDBProvider`` writes.

Two orgs, A and B, with fixed keys and timestamps under a namespace that keeps parallel runs apart. A scenario
builds only the parts it reads (``PARTS``); the org erase builds all of them. Nothing here knows the backend: a
driver hands in ``Ctx``, whose ``graph(org)`` is the provider as that org's caller sees it (bound to the org where the
backend partitions by org).

``CLEANUP_CONTRACT_SCALE`` picks the size: ``1`` (the default, the CI world: one case per rule) or ``big`` (the VM
world: the same cases plus bulk). The bulk sizes are ``CLEANUP_CONTRACT_BIG_RECORDS`` (records across both orgs;
each has a type node and six edges, so 100000 is 200k nodes and 600k edges), ``..._BIG_DEPTH`` (chain depth),
``..._BIG_FANOUT`` (children of one folder), ``..._BIG_STUBS`` (stub users), ``..._BIG_TAXONOMY`` (topic nodes),
``..._BIG_POINTS`` (vector points), ``..._BIG_PAGE`` (page size) and ``..._BIG_BUDGET`` (org erase budget).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

C = CollectionNames
RECORDS, FILES, USERS, ORGS, PEOPLE = C.RECORDS.value, C.FILES.value, C.USERS.value, C.ORGS.value, C.PEOPLE.value
APPS, TEAMS, GROUPS, RECORD_GROUPS = C.APPS.value, C.TEAMS.value, C.GROUPS.value, C.RECORD_GROUPS.value
TOPICS, CATEGORIES, SUB1 = C.TOPICS.value, C.CATEGORIES.value, C.SUBCATEGORIES1.value
PERMISSION, BELONGS_TO, IS_OF_TYPE, NODE_RELATIONS = C.PERMISSION.value, C.BELONGS_TO.value, C.IS_OF_TYPE.value, C.NODE_RELATIONS.value
INHERIT, ORG_APP = C.INHERIT_PERMISSIONS.value, C.ORG_APP_RELATION.value
TO_TOPIC, TO_CATEGORY, INTER_CATEGORY = C.BELONGS_TO_TOPIC.value, C.BELONGS_TO_CATEGORY.value, C.INTER_CATEGORY_RELATIONS.value
AGENTS, KNOWLEDGE, TOOLSETS, TOOLS, MCP = (C.AGENT_INSTANCES.value, C.AGENT_KNOWLEDGE.value, C.AGENT_TOOLSETS.value,
                                           C.AGENT_TOOLS.value, C.AGENT_MCP_SERVERS.value)
HAS_KNOWLEDGE, HAS_TOOLSET, HAS_MCP = C.AGENT_HAS_KNOWLEDGE.value, C.AGENT_HAS_TOOLSET.value, C.AGENT_HAS_MCP_SERVER.value
TOOLSET_TOOL, MCP_TOOL = C.TOOLSET_HAS_TOOL.value, C.MCP_SERVER_HAS_TOOL.value
ROLES, SYNC_POINTS, SOURCE_ACCOUNTS = C.ROLES.value, C.SYNC_POINTS.value, C.SOURCE_ACCOUNTS.value
USER_APP, AUTHENTICATED_AS = C.USER_APP_RELATION.value, C.AUTHENTICATED_AS.value
CONTACT, LEAD, MEMBER_OF = C.CONTACT.value, C.LEAD.value, C.MEMBER_OF.value
PROSPECT, CUSTOMER, DEAL_OF = C.PROSPECT.value, C.CUSTOMER.value, C.DEAL_OF.value
ENTITY_RELATIONS = C.ENTITY_RELATIONS.value

#: Fixed clock: OLD is before every cutoff the scenarios use, RECENT after.
OLD, CUTOFF, RECENT = 1_600_000_000_000, 1_650_000_000_000, 1_700_000_000_000
CONNECTOR_NAME = Connectors.SLACK_WORKSPACE.value
_CHUNK = 2000


@dataclass(frozen=True)
class Scale:
    name: str
    records: int = 0
    depth: int = 12
    fanout: int = 0
    stubs: int = 0
    taxonomy: int = 0
    points: int = 0
    page: int = 2
    budget: int = 3

    @property
    def big(self) -> bool:
        return self.name == "big"


def scale_from_env() -> Scale:
    if os.environ.get("CLEANUP_CONTRACT_SCALE", "1").strip() != "big":
        return Scale("1")

    def n(name: str, default: int) -> int:
        return int(os.environ.get(f"CLEANUP_CONTRACT_BIG_{name}", default))
    return Scale("big", records=n("RECORDS", 100_000), depth=n("DEPTH", 12), fanout=n("FANOUT", 20_000),
                 stubs=n("STUBS", 5_000), taxonomy=n("TAXONOMY", 10_000), points=n("POINTS", 300_000),
                 page=n("PAGE", 500), budget=n("BUDGET", 2_000))


@dataclass
class Ctx:
    """What a driver hands a scenario.

    ``graph(org)`` is the provider for a caller of that org. ``aside(fn)`` runs ``fn(graph_for)`` to completion on a
    second connection in another thread, while the caller's loop is blocked: a write that lands between two
    statements of one provider call. ``timings`` collects seconds per phase.
    """

    backend: str
    graph: Callable[[str], IGraphDBProvider]
    raw: IGraphDBProvider
    aside: Callable[[Callable[[Callable[[str], IGraphDBProvider]], Awaitable[None]]], None]
    scale: Scale
    #: The graph keeps each org apart (PostgreSQL): an edge cannot join two orgs' nodes, so the world writes none.
    partitioned: bool = False
    #: A store-native teardown by key prefix (the namespace and the org ids); None: delete through the interface.
    wipe: Callable[[list[str]], Awaitable[None]] | None = None
    timings: dict[str, float] = field(default_factory=dict)

    @contextmanager
    def timed(self, phase: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self.timings[phase] = self.timings.get(phase, 0.0) + time.perf_counter() - start


@dataclass(frozen=True)
class Edge:
    org: str          # the org whose caller writes it
    coll: str
    frm: tuple[str, str]
    to: tuple[str, str]
    props: tuple[tuple[str, Any], ...] = ()


def org_id_of(ns: str, letter: str) -> str:
    """A 24-hex org id (PostgreSQL wants one), fixed per namespace."""
    return hashlib.sha1(f"{ns}:{letter}".encode()).hexdigest()[:24]


class World:
    def __init__(self, ns: str, scale: Scale) -> None:
        self.ns, self.scale = ns, scale
        self.orgs = {x: org_id_of(ns, x) for x in ("A", "B")}
        self.nodes: dict[str, dict[str, dict[str, dict[str, Any]]]] = {x: defaultdict(dict) for x in self.orgs}
        self.edges: list[Edge] = []
        self.parts: set[str] = set()
        self.bulk: dict[tuple[str, str], list[str]] = {}
        #: The parts that get their bulk at scale big: the scenario's own, not those the org erase pulls in.
        self.bulk_for: set[str] = set()

    # ---- naming and registration
    def k(self, org: str, name: str) -> str:
        return f"{self.ns}{org}-{name}"

    def node(self, org: str, coll: str, key: str, **doc: Any) -> str:  # noqa: ANN401
        self.nodes[org][coll][key] = {"id": key, **doc}
        return key

    def edge(self, org: str, coll: str, frm: tuple[str, str], to: tuple[str, str], **props: Any) -> None:  # noqa: ANN401
        self.edges.append(Edge(org, coll, frm, to, tuple(sorted(props.items()))))

    def wants_bulk(self, part: str) -> bool:
        return self.scale.big and part in self.bulk_for

    def keys(self, org: str, coll: str) -> list[str]:
        return list(self.nodes[org].get(coll, {}))

    def keys_like(self, org: str, coll: str, part: str) -> list[str]:
        return [k for k in self.nodes[org].get(coll, {}) if f"-{part}" in k]

    def all_nodes(self, org: str) -> list[tuple[str, str]]:
        return [(coll, key) for coll, docs in self.nodes[org].items() for key in docs]

    def doc(self, org: str, coll: str, key: str) -> dict[str, Any]:
        return self.nodes[org][coll][key]

    def owner(self, coll: str, key: str) -> str | None:
        return next((x for x in self.orgs if key in self.nodes[x].get(coll, {})), None)

    # ---- writes
    async def write(self, ctx: Ctx) -> None:
        with ctx.timed("build"):
            for org, by_coll in self.nodes.items():
                g = ctx.graph(self.orgs[org])
                for coll, docs in by_coll.items():
                    rows = list(docs.values())
                    for i in range(0, len(rows), _CHUNK):
                        assert await g.batch_upsert_nodes(rows[i:i + _CHUNK], coll), f"upsert {coll} failed"
            grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for e in self.edges:
                grouped[(e.org, e.coll)].append({"from_id": e.frm[1], "from_collection": e.frm[0], "to_id": e.to[1],
                                                 "to_collection": e.to[0], **dict(e.props)})
            for (org, coll), rows in grouped.items():
                g = ctx.graph(self.orgs[org])
                for i in range(0, len(rows), _CHUNK):
                    assert await g.batch_create_edges(rows[i:i + _CHUNK], coll), f"edges {coll} failed"

    async def remove(self, ctx: Ctx) -> None:
        """Teardown through the interface: every node it wrote, with its edges."""
        for org, by_coll in self.nodes.items():
            g = ctx.graph(self.orgs[org])
            for coll, docs in by_coll.items():
                keys = list(docs)
                for i in range(0, len(keys), _CHUNK):
                    with contextlib.suppress(Exception):      # a node a scenario already removed
                        await g.delete_nodes_and_edges(keys[i:i + _CHUNK], coll)

    def summary(self) -> str:
        n = sum(len(d) for o in self.nodes.values() for d in o.values())
        return json.dumps({"nodes": n, "edges": len(self.edges), "parts": sorted(self.parts)})


def _ts(at: int) -> dict[str, int]:
    return {"createdAtTimestamp": at, "updatedAtTimestamp": at}


# ---- parts -----------------------------------------------------------------------------------------------------------

def base(w: World, org: str) -> None:
    """The org node, its connector (with the org->app link the app listing reads) and one active user."""
    oid = w.orgs[org]
    w.node(org, ORGS, oid, accountType="enterprise", isActive=True, name=f"org {org}", **_ts(OLD))
    app = w.node(org, APPS, w.k(org, "app"), name="app", type="Slack", appGroup="Slack", scope="team", isActive=True,
                 orgId=oid, createdBy=w.k(org, "active"), **_ts(OLD))
    w.edge(org, ORG_APP, (ORGS, oid), (APPS, app), createdAtTimestamp=OLD)
    user(w, org, "active", is_active=True, at=OLD)


def user(w: World, org: str, name: str, *, is_active: bool, at: int, stub: bool | None = None, kind: str | None = None,
         belongs: bool = True) -> str:
    oid = w.orgs[org]
    doc: dict[str, Any] = {"userId": w.k(org, name), "orgId": oid, "email": f"{w.k(org, name)}@example.com",
                           "isActive": is_active, **_ts(at)}
    if stub is not None:
        doc["connectorStub"] = stub
    if kind is not None:
        doc["kind"] = kind
    key = w.node(org, USERS, w.k(org, name), **doc)
    if belongs:
        w.edge(org, BELONGS_TO, (USERS, key), (ORGS, oid), entityType="ORGANIZATION", **_ts(at))
    return key


def record(w: World, org: str, name: str, *, at: int = OLD, typed: bool = True, connector: str | None = None,
           org_field: bool = True, **extra: Any) -> str:  # noqa: ANN401
    """A record with its type node (``files``, same key) and the isOfType edge."""
    oid = w.orgs[org]
    doc: dict[str, Any] = {"recordName": name, "externalRecordId": f"ext-{w.k(org, name)}", "recordType": "FILE",
                           "origin": OriginTypes.CONNECTOR.value, "connectorName": CONNECTOR_NAME,
                           "connectorId": connector or w.k(org, "app"), "isDeleted": False,
                           "sourceCreatedAtTimestamp": at, **_ts(at), **extra}
    if org_field:
        doc["orgId"] = oid
    key = w.node(org, RECORDS, w.k(org, name), **doc)
    if typed:
        tdoc: dict[str, Any] = {"name": name, "isFile": True, "extension": "txt", "mimeType": "text/plain"}
        if org_field:
            tdoc["orgId"] = oid
        w.node(org, FILES, key, **tdoc)
        w.edge(org, IS_OF_TYPE, (RECORDS, key), (FILES, key), **_ts(at))
    return key


def child_of(w: World, org: str, parent: str, child: str, *, kind: str = "PARENT_CHILD", to_coll: str = RECORDS) -> None:
    w.edge(org, NODE_RELATIONS, (RECORDS, parent), (to_coll, child), relationshipType=kind, **_ts(OLD))


def grant(w: World, org: str, frm: tuple[str, str], to: tuple[str, str], kind: str = "USER") -> None:
    w.edge(org, PERMISSION, frm, to, type=kind, role="READER", **_ts(OLD))


def orphans(w: World, org: str) -> None:
    """One case per orphan rule (``IGraphDBProvider.delete_orphan_nodes``)."""
    oid = w.orgs[org]
    w.parts.add("orphans")
    linked = record(w, org, "o-rec")
    user(w, org, "stub-old", is_active=False, at=OLD, stub=True)                        # deleted, with its BELONGS_TO
    perm = user(w, org, "stub-perm", is_active=False, at=OLD, stub=True)                 # kept: a grant
    grant(w, org, (USERS, perm), (RECORDS, linked))
    user(w, org, "kind", is_active=False, at=OLD, kind="human")                          # kept: a person's account
    user(w, org, "legacy", is_active=False, at=OLD)                                       # counted; deleted with legacy
    user(w, org, "stub-new", is_active=False, at=RECENT, stub=True)                      # kept: recent
    w.node(org, PEOPLE, w.k(org, "person-lone"), email=f"{w.k(org, 'pl')}@x.example", orgId=oid, **_ts(OLD))
    plinked = w.node(org, PEOPLE, w.k(org, "person-linked"), email=f"{w.k(org, 'pk')}@x.example", orgId=oid, **_ts(OLD))
    grant(w, org, (PEOPLE, plinked), (RECORDS, linked))
    w.node(org, ORGS, w.k(org, "ext-lone"), accountType="enterprise", isActive=False, isExternal=True,
           parentOrgId=oid, name="ext lone", **_ts(OLD))
    ext_linked = w.node(org, ORGS, w.k(org, "ext-linked"), accountType="enterprise", isActive=False, isExternal=True,
                        parentOrgId=oid, name="ext linked", **_ts(OLD))
    w.edge(org, BELONGS_TO, (PEOPLE, plinked), (ORGS, ext_linked), entityType="ORGANIZATION", **_ts(OLD))
    tax = {"orgId": oid, **_ts(OLD)}
    w.node(org, TOPICS, w.k(org, "topic-lone"), name="lone", **tax)
    t_linked = w.node(org, TOPICS, w.k(org, "topic-linked"), name="linked", **tax)
    w.edge(org, TO_TOPIC, (RECORDS, linked), (TOPICS, t_linked), createdAtTimestamp=OLD)
    winner = w.node(org, TOPICS, w.k(org, "topic-winner"), name="winner", **tax)
    w.node(org, TOPICS, w.k(org, "topic-loser"), name="loser", mergedInto=winner, **tax)
    w.node(org, TOPICS, w.k(org, "topic-new"), name="new", orgId=oid, **_ts(RECENT))
    cat = w.node(org, CATEGORIES, w.k(org, "cat-linked"), name="cat", **tax)
    w.edge(org, TO_CATEGORY, (RECORDS, linked), (CATEGORIES, cat), createdAtTimestamp=OLD)
    sub = w.node(org, SUB1, w.k(org, "sub1-lone"), name="sub", **tax)                    # deleted with its hierarchy edge
    w.edge(org, INTER_CATEGORY, (SUB1, sub), (CATEGORIES, cat), createdAtTimestamp=OLD)
    if w.wants_bulk("orphans"):
        bulk_orphans(w, org)


def bulk_orphans(w: World, org: str) -> None:
    oid = w.orgs[org]
    holder = record(w, org, "bulk-holder")
    for i in range(w.scale.stubs // 2):
        key = user(w, org, f"bulk-stub-{i:06d}", is_active=False, at=OLD, stub=True)
        if i % 2:
            grant(w, org, (USERS, key), (RECORDS, holder))
    for i in range(w.scale.taxonomy // 2):
        t = w.node(org, TOPICS, w.k(org, f"bulk-topic-{i:06d}"), name=f"t{i}", orgId=oid, **_ts(OLD))
        if i % 2:
            w.edge(org, TO_TOPIC, (RECORDS, holder), (TOPICS, t), createdAtTimestamp=OLD)


def orphans_expected(w: World, org: str, *, legacy: bool) -> dict[str, set[str]]:
    """What the sweep deletes in ``org``, per collection, from the rules (not from any backend)."""
    out: dict[str, set[str]] = defaultdict(set)
    out[USERS].add(w.k(org, "stub-old"))
    if legacy:
        out[USERS].add(w.k(org, "legacy"))
    out[PEOPLE].add(w.k(org, "person-lone"))
    out[ORGS].add(w.k(org, "ext-lone"))
    out[TOPICS].add(w.k(org, "topic-lone"))
    out[SUB1].add(w.k(org, "sub1-lone"))
    for i in range(0, w.scale.stubs // 2, 2):
        out[USERS].add(w.k(org, f"bulk-stub-{i:06d}"))
    for i in range(0, w.scale.taxonomy // 2, 2):
        out[TOPICS].add(w.k(org, f"bulk-topic-{i:06d}"))
    return out


def full_sync(w: World, org: str = "A") -> None:
    """A connector's records, groups and a user group after a full sync that saw only some of them."""
    w.parts.add("full_sync")
    app = w.k(org, "app")
    window = OLD + 100
    thread = w.node(org, RECORD_GROUPS, w.k(org, "fs-thread"), groupName="thread", groupType="SLACK_THREAD",
                    connectorName=CONNECTOR_NAME, connectorId=app, orgId=w.orgs[org], sourceCreatedAtTimestamp=OLD,
                    **_ts(OLD))
    w.node(org, RECORD_GROUPS, w.k(org, "fs-channel"), groupName="channel", groupType="SLACK_CHANNEL",
           connectorName=CONNECTOR_NAME, connectorId=app, orgId=w.orgs[org], sourceCreatedAtTimestamp=window + 1,
           **_ts(window + 1))
    w.node(org, GROUPS, w.k(org, "fs-ugroup"), name="ugroup", connectorId=app, orgId=w.orgs[org], **_ts(window + 1))
    seen_child = record(w, org, "fs-seen-child", at=window + 1)
    parent = record(w, org, "fs-parent", at=window + 1)
    child_of(w, org, parent, seen_child)
    record(w, org, "fs-gone", at=window + 1)
    record(w, org, "fs-trashed", at=window + 1, isDeleted=True)
    record(w, org, "fs-upload", at=window + 1, origin=OriginTypes.UPLOAD.value)
    record(w, org, "fs-old", at=OLD)
    record(w, org, "fs-thread-rec", at=window + 1, recordGroupId=thread)
    granted = record(w, org, "fs-granted", at=window + 1)
    grant(w, org, (USERS, w.k(org, "active")), (RECORDS, granted))
    inherit = record(w, org, "fs-inherit", at=window + 1)
    w.edge(org, INHERIT, (RECORDS, inherit), (RECORDS, parent), **_ts(OLD))
    record(w, org, "fs-nogrant", at=window + 1)
    if w.wants_bulk("full_sync"):
        bulk_records(w, org, "fs-bulk", w.scale.records // 2, at=window + 1)


def full_sync_seen(w: World, org: str = "A") -> set[str]:
    seen = {w.k(org, "fs-seen-child"), w.k(org, "fs-granted"), w.k(org, "fs-inherit"), w.k(org, "fs-nogrant")}
    seen |= {k for i, k in enumerate(w.bulk.get((org, "fs-bulk"), [])) if i % 2 == 0}
    return seen


def bulk_records(w: World, org: str, tag: str, n: int, *, at: int = OLD, trashed: bool = False) -> list[str]:
    """``n`` records: the first ``fanout`` children of one folder, the rest in chains ``depth`` deep. Each has a type
    node and six edges: isOfType, PARENT_CHILD from its parent, inheritPermissions to it, a user grant, BELONGS_TO a
    record group and belongsToTopic."""
    oid, app = w.orgs[org], w.k(org, "app")
    user_key = w.k(org, "active")
    rg = w.node(org, RECORD_GROUPS, w.k(org, f"{tag}-rg"), groupName=tag, groupType="SLACK_CHANNEL",
                connectorName=CONNECTOR_NAME, connectorId=app, orgId=oid, **_ts(at))
    wide = record(w, org, f"{tag}-wide", at=at, isDeleted=trashed, **({"deletedAtTimestamp": at} if trashed else {}))
    keys: list[str] = w.bulk.setdefault((org, tag), [])
    topic = None
    fanout = min(w.scale.fanout, n)
    prev = None
    for j in range(n):
        extra = {"isDeleted": True, "deletedAtTimestamp": at + j} if trashed else {}
        key = record(w, org, f"{tag}-{j:07d}", at=at, **extra)
        keys.append(key)
        parent = wide if j < fanout else (prev if (j - fanout) % w.scale.depth else None)
        if parent:
            child_of(w, org, parent, key)
            w.edge(org, INHERIT, (RECORDS, key), (RECORDS, parent), **_ts(at))
        else:
            w.edge(org, INHERIT, (RECORDS, key), (RECORD_GROUPS, rg), **_ts(at))
        grant(w, org, (USERS, user_key), (RECORDS, key))
        w.edge(org, BELONGS_TO, (RECORDS, key), (RECORD_GROUPS, rg), **_ts(at))
        if j % 100 == 0:
            topic = w.node(org, TOPICS, w.k(org, f"{tag}-topic-{j:07d}"), name=f"{tag}{j}", orgId=oid, **_ts(RECENT))
        w.edge(org, TO_TOPIC, (RECORDS, key), (TOPICS, topic), createdAtTimestamp=at)
        prev = key
    return keys


def trash(w: World, org: str = "A") -> None:
    """The purge walk's cases: purgeable, held by a trashed child, held by a live child, a non-record child, a
    deleting connector, too recent, and out of attempts."""
    w.parts.add("trash")
    oid = w.orgs[org]
    dele = w.node(org, APPS, w.k(org, "app-del"), name="deleting", type="Slack", appGroup="Slack", scope="team",
                  isActive=False, status="DELETING", orgId=oid, createdBy=w.k(org, "active"), **_ts(OLD))
    w.edge(org, ORG_APP, (ORGS, oid), (APPS, dele), createdAtTimestamp=OLD)

    def trashed(name: str, at: int, **extra: Any) -> str:  # noqa: ANN401
        return record(w, org, name, isDeleted=True, deletedAtTimestamp=at, **extra)
    trashed("t-old", OLD + 1)
    held = trashed("t-held", OLD + 2)
    child_of(w, org, held, trashed("t-held-child", OLD + 5))
    live_held = trashed("t-liveheld", OLD + 3)
    child_of(w, org, live_held, record(w, org, "t-live-child"))
    nonrec = trashed("t-nonrec", OLD + 4)
    rg = w.node(org, RECORD_GROUPS, w.k(org, "t-rg"), groupName="rg", groupType="SLACK_CHANNEL",
                connectorName=CONNECTOR_NAME, connectorId=w.k(org, "app"), orgId=oid, **_ts(OLD))
    child_of(w, org, nonrec, rg, to_coll=RECORD_GROUPS)
    trashed("t-deleting", OLD + 6, connectorId=dele)
    trashed("t-new", RECENT)
    trashed("t-stuck", OLD + 7, purgeAttempts=5, purgeLastFailedAt=OLD)
    if w.wants_bulk("trash"):
        bulk_records(w, org, "t-bulk", w.scale.fanout, at=OLD + 10, trashed=True)


def stuck(w: World, org: str = "A") -> None:
    w.parts.add("stuck")
    t = {"isDeleted": True, "deletedAtTimestamp": OLD}
    record(w, org, "s-a", purgeAttempts=5, purgeLastFailedAt=OLD, purgeLastError="e", **t)      # reset
    record(w, org, "s-b", purgeAttempts=7, **t)                                                # reset: no failure time
    record(w, org, "s-c", purgeAttempts=5, purgeLastFailedAt=RECENT, **t)                      # failed too recently
    record(w, org, "s-d", purgeAttempts=4, purgeLastFailedAt=OLD, **t)                         # attempts left
    record(w, org, "s-live", purgeAttempts=5, purgeLastFailedAt=OLD)                           # not in the trash
    record(w, org, "s-undated", purgeAttempts=5, purgeLastFailedAt=OLD, isDeleted=True)        # no deletedAtTimestamp


def stuck_bulk(w: World, org: str = "A") -> None:
    """Many records out of attempts (scale big: ``FANOUT`` of them), to time the reset in batches."""
    w.parts.add("stuck_bulk")
    for i in range(w.scale.fanout if w.wants_bulk("stuck_bulk") else 3):
        record(w, org, f"bulk-sb-{i:06d}", isDeleted=True, deletedAtTimestamp=OLD, purgeAttempts=5, purgeLastFailedAt=OLD)


def backfill_bulk(w: World, org: str = "A") -> None:
    """Many trashed records without a deletion time, to time the backfill in batches."""
    w.parts.add("backfill_bulk")
    for i in range(w.scale.fanout if w.wants_bulk("backfill_bulk") else 3):
        record(w, org, f"bulk-bb-{i:06d}", isDeleted=True, reason="r1", at=OLD + i)


def backfill(w: World, org: str = "A") -> None:
    w.parts.add("backfill")
    record(w, org, "b-a", isDeleted=True, reason="r1", at=OLD + 9)                             # stamped
    record(w, org, "b-a2", isDeleted=True, reason="r1", at=OLD + 8)                            # stamped
    record(w, org, "b-type", isDeleted=True, reason="r1", recordType="WEBPAGE", typed=False)
    record(w, org, "b-reason", isDeleted=True, reason="r2")
    record(w, org, "b-live", reason="r1")
    record(w, org, "b-dated", isDeleted=True, reason="r1", deletedAtTimestamp=OLD + 3)


def teams(w: World, org: str = "A") -> None:
    w.parts.add("teams")
    oid = w.orgs[org]
    team = w.node(org, TEAMS, w.k(org, "team"), name="team", orgId=oid, createdBy=w.k(org, "active"), **_ts(OLD))
    member = user(w, org, "member", is_active=True, at=OLD, kind="human")
    grant(w, org, (USERS, member), (TEAMS, team))
    grant(w, org, (USERS, w.k(org, "active")), (TEAMS, team))
    rec = record(w, org, "team-rec")
    grant(w, org, (TEAMS, team), (RECORDS, rec), kind="TEAM")
    w.edge(org, BELONGS_TO, (USERS, member), (TEAMS, team), entityType="GROUP", **_ts(OLD))


def links(w: World) -> None:
    """Storage documents the records of A name (live, trashed, a file path) and one only B's record names."""
    w.parts.add("links")
    record(w, "A", "l-live", externalRecordId=f"{w.ns}docA1")
    record(w, "A", "l-trash", externalRecordId=f"{w.ns}docA2", isDeleted=True)
    key = record(w, "A", "l-file", typed=False)
    w.node("A", FILES, key, name="f", isFile=True, orgId=w.orgs["A"], path=f"storage://{w.ns}docA3")
    w.edge("A", IS_OF_TYPE, (RECORDS, key), (FILES, key), **_ts(OLD))
    record(w, "B", "l-other", externalRecordId=f"{w.ns}docB1")


#: Stored values for the condition probes: absent, null, false, a string, true and a number.
COND_VALUES: dict[str, Any] = {"absent": None, "null": None, "false": False, "str": "x", "true": True, "num": 5}


def conditions(w: World, org: str = "A") -> None:
    """Nodes in an unvalidated collection whose ``flag`` holds each probe value."""
    w.parts.add("conditions")
    for name, value in COND_VALUES.items():
        doc: dict[str, Any] = {"orgId": w.orgs[org], "name": name, **_ts(RECENT)}
        if name != "absent":
            doc["flag"] = value
        w.node(org, TOPICS, w.k(org, f"cond-{name}"), **doc)


def org_erase_extras(w: World, *, partitioned: bool) -> None:
    """What an org erase must also reach: a record that names only its connector (and its type node, which names
    nothing), edges between the two orgs written by each, and A's bulk."""
    w.parts.add("org_erase")
    record(w, "A", "conn-only", org_field=False)
    if not partitioned:
        grant(w, "A", (USERS, w.k("A", "active")), (USERS, w.k("B", "active")))
        grant(w, "B", (USERS, w.k("B", "active")), (RECORDS, w.k("A", "o-rec")))
    if w.wants_bulk("org_erase"):
        half = w.scale.records // 2
        bulk_records(w, "A", "oe-bulk", half)
        bulk_records(w, "B", "oe-bulk", half)


def agents(w: World, org: str = "A") -> None:
    """A deleted agent and a live one: knowledge, a toolset and an MCP server only the deleted one holds (with their
    tools), a knowledge source both hold, and a tool both toolsets name. Knowledge sources whose limit names a knowledge
    base about to be deleted."""
    w.parts.add("agents")
    oid, creator = w.orgs[org], w.k(org, "active")

    from app.services.graph_db.arango.arango_http_provider import NODE_COLLECTIONS

    schemas = dict(NODE_COLLECTIONS)

    def org_of(coll: str) -> dict[str, str]:
        """The node's org, where its collection's schema has the field (ArangoDB validates it; elsewhere the org is the
        creator's)."""
        schema = schemas.get(coll)
        return {"orgId": oid} if schema is None or "orgId" in schema["rule"]["properties"] else {}

    def agent(name: str, deleted: bool) -> str:
        return w.node(org, AGENTS, w.k(org, name), name=name, description="d", startMessage="s", systemPrompt="p", models=[],
                      createdBy=creator, isDeleted=deleted, **org_of(AGENTS), **_ts(OLD))

    def knowledge(name: str, groups: list[str]) -> str:
        return w.node(org, KNOWLEDGE, w.k(org, name), connectorId=w.k(org, "app"), filters=json.dumps({"recordGroups": groups}),
                      createdBy=creator, **org_of(KNOWLEDGE), **_ts(OLD))

    def toolset(name: str) -> str:
        return w.node(org, TOOLSETS, w.k(org, name), name=name, displayName=name, type="app", userId=creator, createdBy=creator,
                      **org_of(TOOLSETS), **_ts(OLD))

    def tool(name: str) -> str:
        return w.node(org, TOOLS, w.k(org, name), name=name, fullName=f"x.{name}", toolsetName="x", createdBy=creator,
                      **org_of(TOOLS), **_ts(OLD))

    def link(coll: str, frm: tuple[str, str], to: tuple[str, str]) -> None:
        w.edge(org, coll, frm, to, **_ts(OLD))

    gone, kept = agent("ag-gone", True), agent("ag-kept", False)
    own_k, shared_k = knowledge("ag-k-own", []), knowledge("ag-k-shared", [])
    link(HAS_KNOWLEDGE, (AGENTS, gone), (KNOWLEDGE, own_k))
    link(HAS_KNOWLEDGE, (AGENTS, gone), (KNOWLEDGE, shared_k))
    link(HAS_KNOWLEDGE, (AGENTS, kept), (KNOWLEDGE, shared_k))
    own_ts, kept_ts = toolset("ag-ts-own"), toolset("ag-ts-kept")
    link(HAS_TOOLSET, (AGENTS, gone), (TOOLSETS, own_ts))
    link(HAS_TOOLSET, (AGENTS, kept), (TOOLSETS, kept_ts))
    own_tool, shared_tool = tool("ag-tool-own"), tool("ag-tool-shared")
    link(TOOLSET_TOOL, (TOOLSETS, own_ts), (TOOLS, own_tool))
    link(TOOLSET_TOOL, (TOOLSETS, own_ts), (TOOLS, shared_tool))
    link(TOOLSET_TOOL, (TOOLSETS, kept_ts), (TOOLS, shared_tool))
    mcp = w.node(org, MCP, w.k(org, "ag-mcp-own"), name="m", displayName="m", instanceId="i", userId=creator, createdBy=creator,
                 **org_of(MCP), **_ts(OLD))
    link(HAS_MCP, (AGENTS, gone), (MCP, mcp))
    link(MCP_TOOL, (MCP, mcp), (TOOLS, tool("ag-tool-mcp")))
    gone_kb, kept_kb = w.k(org, "kb-gone"), w.k(org, "kb-kept")
    knowledge("kn-two", [gone_kb, kept_kb])
    knowledge("kn-only", [gone_kb])
    knowledge("kn-other", [kept_kb])


def late_writes(w: World, org: str = "A") -> None:
    """Records a sync wrote for a connector whose app is already gone: a live one with a grant, and one written
    already in the trash."""
    w.parts.add("late_writes")
    gone_app = w.k(org, "late-app")
    live = record(w, org, "late-live", connector=gone_app)
    grant(w, org, (USERS, w.k(org, "active")), (RECORDS, live))
    record(w, org, "late-trashed", connector=gone_app, isDeleted=True, deletedAtTimestamp=OLD)


PARTS: dict[str, Callable[[World], None]] = {
    "orphans": lambda w: orphans(w, "A") or orphans(w, "B"),
    "full_sync": lambda w: full_sync(w),
    "trash": lambda w: trash(w),
    "stuck": lambda w: stuck(w),
    "backfill": lambda w: backfill(w),
    "stuck_bulk": lambda w: stuck_bulk(w),
    "backfill_bulk": lambda w: backfill_bulk(w),
    "teams": lambda w: teams(w),
    "links": lambda w: links(w),
    "conditions": lambda w: conditions(w),
    "agents": lambda w: agents(w),
    "late_writes": lambda w: late_writes(w),
}


def make_world(ns: str, scale: Scale, parts: list[str], *, partitioned: bool = False) -> World:
    w = World(ns, scale)
    w.bulk_for = set(parts)
    base(w, "A")
    base(w, "B")
    for p in parts:
        if p == "org_erase":
            for q in PARTS:
                # Agents are left out: where their schema has no org field they name no org, so the graph sweep of an
                # org cannot find them; the agent scenarios cover them.
                if q not in w.parts and q != "agents":
                    PARTS[q](w)
            org_erase_extras(w, partitioned=partitioned)
        else:
            PARTS[p](w)
    return w
