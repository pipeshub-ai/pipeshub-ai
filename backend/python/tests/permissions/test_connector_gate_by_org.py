"""The connector gate must give every viewer the Apps it gave before it stopped reading every edge of a grantee that holds many.
On Neo4j it finds the Apps a grantee holds a PERMISSION to from the grantee while it holds few PERMISSION edges, and from the org's Apps
beyond ``GATE_GRANTEE_SCAN_MAX``. On ArangoDB it reads a membership edge's type only once the edge index has kept it.

Each world is drawn fresh (the seed is logged; ``CONNECTOR_GATE_SEED`` replays one) and every viewer is asked four ways: the gate as it
read before it chose a side (the reference, a frozen copy of that text below; the shared helpers it calls stay live), and the gate forced to read from the grantee, forced to read from the org's
Apps, and switching at a degree some grantees hold exactly (and one more); the forcing reaches Neo4j only. A grantee then crosses that
degree through an added grant, and back through its revocation, between two asks; an App grant and membership edges are revoked too. The worlds hold what the gate decides on:
viewers with no grant, users of another org or none, deleted, limited and other-org Apps, Apps with no orgId of their own (their org is
the one linking them), knowledge bases reached with and without a knowledge-base role, user-app relations, linked source accounts, and
grantees holding many grants on records. Every world also holds a user above the switch with a role-less grant on a knowledge base
and a team membership whose team holds an App, a user whose only membership edge has no type, and one App for each other fault the
broken gates below have, so that every one of them shows in every world whatever the seed. Needs the throwaway stores of ``tests/integration/graph_permissions/docker-compose.yml``.
"""

from __future__ import annotations

import logging
import os
import random
import re
from typing import Any

import pytest
from neo4j import AsyncGraphDatabase

from app.config.constants.arangodb import CollectionNames, Connectors
from app.services.graph_db.arango import arango_http_provider
from app.services.graph_db.arango.arango_http_provider import (
    _aql_kb_edge_role_ok,
    aql_app_in_org,
    aql_app_not_deleting,
    aql_has_org,
    aql_principal_of_org,
)
from app.services.graph_db.interface.graph_db_provider import GATE_GRANTEE_SCAN_MAX
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.neo4j_provider import (
    _kb_edge_role_ok,
    cypher_app_in_org,
    cypher_app_not_deleting,
    cypher_principal_of_org,
    cypher_user_in_org,
)
from tests.integration.graph_permissions.loaders import NEO4J_LABELS, NODE_TARGETS

from .graph import Namespace
from .layers import GraphCheckLayer, world_org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]
logger = logging.getLogger("connector-gate-differential")

FROM_GRANTEE, FROM_APPS = 2_000_000_000, -1  # GATE_GRANTEE_SCAN_MAX forcing each way (Cypher compares to a 32-bit int)
SWITCH = 4                                 # a switching point the worlds put grantees exactly at and just above
TS = 1_700_000_000_000
# A direct grant on a knowledge base passes the gate only with a knowledge-base role (retired roles read as READER); no role fails.
KB_ROLES = ["OWNER", "WRITER", "READER", "ORGANIZER", "COMMENTER", None]
WORLDS = int(os.environ.get("CONNECTOR_GATE_WORLDS", "12"))


def _seed() -> int:
    chosen = os.environ.get("CONNECTOR_GATE_SEED")
    seed = int(chosen) if chosen else random.SystemRandom().randrange(2**32)
    logger.warning("connector-gate differential seed=%d (replay with CONNECTOR_GATE_SEED=%d)", seed, seed)
    return seed


class GateWorld:
    """A random graph around the gate, in the loaders' node and edge form."""

    def __init__(self, rng: random.Random, prefix: str) -> None:
        self.ns = Namespace(prefix)
        self.rng = rng
        self.nodes: list[dict] = []
        self.edges: list[dict] = []
        self.users: list[str] = []
        self.degree: dict[str, int] = {}
        self.records: list[str] = []
        self.kinds: dict[str, str] = {}
        self.memberships: list[tuple[str, str]] = []
        self._build()

    def _id(self, local: str) -> str:
        return self.ns.id(local)

    def node(self, kind: str, local: str, **props: Any) -> str:  # noqa: ANN401
        sid = local if local.startswith(self.ns.prefix) else self._id(local)
        self.nodes.append({"kind": kind, "id": sid, "props": {"id": sid, **{k: v for k, v in props.items() if v is not ...}}})
        self.kinds[sid] = kind
        return sid

    def edge(self, kind: str, src: str, dst: str, **props: Any) -> None:  # noqa: ANN401
        self.edges.append({"type": kind, "from": src, "to": dst, "props": {"createdAtTimestamp": TS, **props}})
        if kind == "PERMISSION":
            self.degree[src] = self.degree.get(src, 0) + 1

    def _build(self) -> None:
        self.node("Organization", self.ns.org, name="Org", accountType="individual", isActive=True)
        self.node("Organization", f"{self.ns.org}-elsewhere", name="Other", accountType="individual", isActive=True)
        self._random_part()
        self._fixed_part()

    def _random_part(self) -> None:
        rng, org = self.rng, self.ns.org
        other = f"{org}-elsewhere"
        users = []
        for i in range(6):
            own = rng.choices([org, other, ""], [8, 1, 1])[0]
            uid = self.node("User", f"u{i}", orgId=own, userId=self._id(f"u{i}"), email=f"u{i}@x.example", fullName=f"u{i}")
            users.append(uid)
            if rng.random() < 0.85:
                self.edge("BELONGS_TO", uid, org, entityType="ORGANIZATION")
            if rng.random() < 0.15:
                self.edge("BELONGS_TO", uid, other, entityType="ORGANIZATION")
        self.users = users
        principals = [self.node("Group", f"g{i}", orgId=rng.choices([org, other], [9, 1])[0], name=f"g{i}") for i in range(4)]
        principals.append(self.node("Teams", "t0", orgId=org, name="t0"))
        apps = []
        for i in range(8):
            stamp = rng.choices(["own", "other", "blank", "none"], [6, 1, 1, 2])[0]
            orgid = {"own": org, "other": other, "blank": "", "none": ...}[stamp]
            limit = rng.choices([..., "CREATOR", "ORG"], [8, 1, 1])[0]
            app = self.node("App", f"app{i}", name=f"app{i}", type=rng.choice(["KB", "DRIVE", "CONFLUENCE"]), orgId=orgid,
                            accessLimit=limit, createdBy=rng.choice(users) if limit is not ... else ...,
                            status=rng.choices([..., "DELETING", "ACTIVE"], [7, 2, 1])[0], isActive=rng.random() < 0.9,
                            appGroup="Group", scope="team", createdAtTimestamp=TS)
            apps.append(app)
            for linker in rng.choices([[], [org], [other], [org, other], [org, org]], [3, 4, 1, 1, 1])[0]:
                self.edge("ORG_APP_RELATION", linker, app)
        for i in range(10):
            self.records.append(self.node(
                "Record", f"r{i}", orgId=org, connectorId=rng.choice(apps), recordName=f"r{i}", externalRecordId=f"ext-r{i}",
                recordType="FILE", origin="CONNECTOR", createdAtTimestamp=TS, virtualRecordId=self._id(f"v-r{i}"), isDeleted=False,
                isPlaceholder=False, isInternal=False, indexingStatus="COMPLETED"))
        # Membership: the edge's type decides (only USER makes a member), and a user may hold several edges to one group, of mixed
        # types or none. One user is in every group.
        principals += [self.node("Group", f"m{i}", orgId=org, name=f"m{i}") for i in range(8)]
        for i, u in enumerate(users):
            for p in principals if i == 1 else rng.sample(principals, rng.randint(0, 4)):
                for kind in rng.choices([["USER"], ["GROUP"], [None], ["GROUP", "USER"], [None, "USER"], ["GROUP", None]], [6, 1, 1, 1, 1, 1])[0]:
                    self.edge("PERMISSION", u, p, **({"type": kind} if kind else {}), role="READER")
                    self.memberships.append((u, p))
        for who in [*users, *principals, org]:
            for app in rng.sample(apps, rng.randint(0, 3)):
                via = rng.choices(["PERMISSION", "USER_APP_RELATION", "ORG_APP_RELATION"], [5, 4, 1])[0]
                props: dict[str, Any] = {
                    "PERMISSION": {"type": "USER", "role": rng.choice(KB_ROLES)},
                    "USER_APP_RELATION": {"syncState": "COMPLETED", "lastSyncUpdate": TS},
                }.get(via, {})
                self.edge(via, who, app, **{k: v for k, v in props.items() if v is not None})
            # grants on records set the PERMISSION degree, the gate's switch
            for _ in range(rng.choice([0, 1, SWITCH - 2, SWITCH - 1, SWITCH, SWITCH + 1, SWITCH + 3])):
                self.edge("PERMISSION", who, rng.choice(self.records), type="USER", role="READER")
        if rng.random() < 0.6:
            src = self.node("User", "src", orgId=org, userId=self._id("src"), email="src@x.example", fullName="src")
            self.edge("AUTHENTICATED_AS", users[0], src, connectorId=rng.choice(apps), orgId=org)

    def _fixed_part(self) -> None:
        rng, org = self.rng, self.ns.org
        # Above the switch in every world: a role-less grant on a knowledge base (the gate refuses it to a user) and a team
        # membership whose team holds an App, so both rules are asked on the org's side too.
        heavy = self.node("User", "heavy", orgId=org, userId=self._id("heavy"), email="heavy@x.example", fullName="heavy")
        self.users.append(heavy)
        self.edge("BELONGS_TO", heavy, org, entityType="ORGANIZATION")
        kb = self.node("App", "kb-heavy", name="kb-heavy", type="KB", orgId=org, isActive=True, appGroup="Group", scope="team",
                       createdAtTimestamp=TS)
        team_app = self.node("App", "team-app", name="team-app", type="DRIVE", orgId=org, isActive=True, appGroup="Group",
                             scope="team", createdAtTimestamp=TS)
        team = self.node("Teams", "t-heavy", orgId=org, name="t-heavy")
        self.edge("PERMISSION", heavy, kb, type="USER")
        self.edge("PERMISSION", heavy, team, type="USER", role="READER")
        self.memberships.append((heavy, team))
        self.edge("PERMISSION", team, team_app, type="USER", role="READER")
        for _ in range(SWITCH + 1):
            self.edge("PERMISSION", heavy, rng.choice(self.records), type="USER", role="READER")
        # In every world, one case per broken gate of `_mutants` that the random part shows only in some worlds. Each App is reached
        # one way only: found by its own orgId, by the org's link, held while it is being deleted, through a user-app relation, and
        # through a group with exactly SWITCH grants.
        def held(name: str, org_id: Any = org, status: Any = ...) -> str:  # noqa: ANN401
            return self.node("App", name, name=name, type="DRIVE", orgId=org_id, status=status, isActive=True, appGroup="Group",
                             scope="team", createdAtTimestamp=TS)

        for app in (held("own-orgid"), linked := held("linked-only", org_id=...), held("going", status="DELETING")):
            self.edge("PERMISSION", heavy, app, type="USER", role="READER")
        self.edge("ORG_APP_RELATION", org, linked)
        self.edge("USER_APP_RELATION", heavy, held("related"), syncState="COMPLETED", lastSyncUpdate=TS)
        at_switch = self.node("Group", "g-at-switch", orgId=org, name="g-at-switch")
        self.edge("PERMISSION", heavy, at_switch, type="USER", role="READER")
        self.memberships.append((heavy, at_switch))
        self.edge("PERMISSION", at_switch, held("at-switch"), type="USER", role="READER")
        for _ in range(SWITCH - 1):
            self.edge("PERMISSION", at_switch, rng.choice(self.records), type="USER", role="READER")
        # In every world: a user whose only membership edge has no type, to a group of the org that holds an App. It makes no member.
        untyped = self.node("User", "untyped", orgId=org, userId=self._id("untyped"), email="untyped@x.example", fullName="untyped")
        self.users.append(untyped)
        self.edge("BELONGS_TO", untyped, org, entityType="ORGANIZATION")
        untyped_group = self.node("Group", "g-untyped", orgId=org, name="g-untyped")
        self.edge("PERMISSION", untyped, untyped_group, role="READER")
        self.memberships.append((untyped, untyped_group))
        self.edge("PERMISSION", untyped_group, team_app, type="USER", role="READER")

    def viewers(self) -> list[str]:
        return [*self.users, self._id("nobody")]

    def app_grants_above_switch(self) -> list[tuple[str, str]]:
        """(grantee, App) for grantees one PERMISSION edge above SWITCH that hold a PERMISSION to that App."""
        return [(e["from"], e["to"]) for e in self.edges if e["type"] == "PERMISSION"
                and self.kinds.get(e["to"]) == "App" and self.degree.get(e["from"]) == SWITCH + 1]

    def near_switch(self) -> list[str]:
        """Grantees holding exactly SWITCH PERMISSION edges: one more grant moves them across."""
        return [g for g, d in self.degree.items() if d == SWITCH]


class _FixedWorld(GateWorld):
    """Only what every world holds: nothing in it depends on the seed but which record a grant is on."""

    def _random_part(self) -> None:
        self.records.append(self.node(
            "Record", "r0", orgId=self.ns.org, connectorId=self._id("team-app"), recordName="r0", externalRecordId="ext-r0",
            recordType="FILE", origin="CONNECTOR", createdAtTimestamp=TS, virtualRecordId=self._id("v-r0"), isDeleted=False,
            isPlaceholder=False, isInternal=False, indexingStatus="COMPLETED"))


async def _load(layer: GraphCheckLayer, world: GateWorld) -> None:
    graph = layer.shape({"nodes": world.nodes, "edges": world.edges})
    await layer._load(graph["nodes"], graph["edges"])


_SCAN_MAX = GATE_GRANTEE_SCAN_MAX
_NEO4J_GATE = neo4j_provider.Neo4jProvider._kh_gate_cypher
_ARANGO_GATE = arango_http_provider.ArangoHTTPProvider._kh_gate_aql


# The gate as it read before it chose a side (main at 005182484a), frozen: a change to the gate cannot reach its own reference.
# What an access limit does is written out here too, not asked of the live helpers, so a fault in one of them is caught.
def _neo4j_link_counts(app: str) -> str:
    return f"({app}.accessLimit IS NULL OR ({app}.accessLimit = 'CREATOR' AND {app}.createdBy = u.userId))"


def _arango_link_counts(app: str) -> str:
    return f'({app}.accessLimit == null OR ({app}.accessLimit == "CREATOR" AND {app}.createdBy != null AND {app}.createdBy == u.userId))'


def _neo4j_gate_before(org: str = "$org_id", carry: str = "") -> str:
    keep = f"u, {carry}" if carry else "u"
    return f"""
        OPTIONAL MATCH (u)-[:PERMISSION {{type: 'USER'}}]->(principal:Group|Role|Teams)
        WHERE {cypher_user_in_org('u', org)} AND {cypher_principal_of_org('principal', org)}
        WITH {keep}, collect(DISTINCT principal.id) AS viaMembership
        OPTIONAL MATCH (u)-[:BELONGS_TO]->(userOrg:Organization)
        WHERE {cypher_user_in_org('u', org)}
        WITH {keep}, viaMembership, collect(DISTINCT userOrg.id) AS viaOrg
        WITH {keep}, (CASE WHEN {cypher_user_in_org('u', org)} THEN [u.id] ELSE [] END) + viaMembership + viaOrg AS granteeIds
        UNWIND CASE WHEN size(granteeIds) = 0 THEN [null] ELSE granteeIds END AS granteeId
        OPTIONAL MATCH (grantee:User|Group|Role|Teams|Organization {{id: granteeId}})
        OPTIONAL MATCH (grantee)-[gateRel:PERMISSION|USER_APP_RELATION]->(gatedApp:App)
        WHERE {cypher_app_in_org('gatedApp', org)} AND {_neo4j_link_counts('gatedApp')}
          AND {cypher_app_not_deleting("gatedApp")}
          AND (NOT (grantee:User AND type(gateRel) = 'PERMISSION' AND gatedApp.type = 'KB')
               OR {_kb_edge_role_ok('gateRel')})
        WITH {keep}, granteeIds, collect(DISTINCT gatedApp.id) AS gatedApps
        OPTIONAL MATCH (u)-[kh_link:AUTHENTICATED_AS]->(:User)
        OPTIONAL MATCH (kh_linkedApp:App {{id: kh_link.connectorId}})
        WHERE {cypher_app_in_org('kh_linkedApp', org)} AND {_neo4j_link_counts('kh_linkedApp')} AND {cypher_user_in_org('u', org)}
          AND {cypher_app_not_deleting("kh_linkedApp")}
        WITH {keep}, granteeIds, gatedApps, collect(DISTINCT kh_linkedApp.id) AS kh_linkedApps
        WITH {keep}, granteeIds, gatedApps + [a IN kh_linkedApps WHERE NOT a IN gatedApps] AS gatedApps
        OPTIONAL MATCH (kh_limitedApp:App)
        WHERE {cypher_user_in_org('u', org)}
          AND {cypher_app_in_org("kh_limitedApp", org)}
          AND {cypher_app_not_deleting("kh_limitedApp")}
          AND kh_limitedApp.accessLimit = 'ORG'
          AND EXISTS {{ MATCH (u)-[:BELONGS_TO {{entityType: 'ORGANIZATION'}}]->(o:Organization) WHERE o.id = kh_limitedApp.orgId }}
        WITH {keep}, granteeIds, gatedApps, collect(DISTINCT kh_limitedApp.id) AS kh_limitedApps
        WITH {keep}, granteeIds, gatedApps + kh_limitedApps AS gatedApps
        """


def _arango_gate_before(org: str = "@org_id") -> str:
    return f"""
        LET kh_user_ok = {aql_has_org(org)} AND u.orgId == {org}
        LET kh_via_membership = !kh_user_ok ? [] : (
            FOR p IN {CollectionNames.PERMISSION.value}
                FILTER p._from == u._id AND p.type == "USER"
                FILTER STARTS_WITH(p._to, "{CollectionNames.GROUPS.value}/")
                    OR STARTS_WITH(p._to, "{CollectionNames.ROLES.value}/")
                    OR STARTS_WITH(p._to, "{CollectionNames.TEAMS.value}/")
                LET kh_principal = DOCUMENT(p._to)
                FILTER kh_principal != null
                FILTER {aql_principal_of_org("kh_principal", org)}
                RETURN DISTINCT p._to
        )
        LET kh_via_org = !kh_user_ok ? [] : (
            FOR b IN {CollectionNames.BELONGS_TO.value}
                FILTER b._from == u._id AND STARTS_WITH(b._to, "{CollectionNames.ORGS.value}/")
                FILTER DOCUMENT(b._to) != null
                RETURN DISTINCT b._to
        )
        LET kh_grantees = !kh_user_ok ? [] : UNION_DISTINCT([u._id], kh_via_membership, kh_via_org)
        LET kh_linked_apps = !kh_user_ok ? [] : (
            FOR kh_link IN {CollectionNames.AUTHENTICATED_AS.value}
                FILTER kh_link._from == u._id
                LET linked = DOCUMENT("{CollectionNames.APPS.value}", kh_link.connectorId)
                FILTER linked != null AND {aql_app_in_org("linked", org)} AND {_arango_link_counts("linked")}
                    AND {aql_app_not_deleting("linked")}
                RETURN linked._key
        )
        LET kh_limited_apps = !kh_user_ok ? [] : (
            FOR kh_lim IN {CollectionNames.APPS.value}
                FILTER {aql_app_in_org("kh_lim", org)}
                    AND {aql_app_not_deleting("kh_lim")}
                FILTER kh_lim.accessLimit == "ORG" AND kh_lim.orgId != null
                FILTER LENGTH(FOR m IN {CollectionNames.BELONGS_TO.value}
                    FILTER m._from == u._id AND m._to == CONCAT("{CollectionNames.ORGS.value}/", kh_lim.orgId)
                        AND m.entityType == "ORGANIZATION" AND DOCUMENT(m._to) != null
                    LIMIT 1 RETURN 1) > 0
                RETURN kh_lim._key
        )
        LET kh_gated_apps = UNION_DISTINCT(kh_linked_apps, kh_limited_apps,
            FOR g IN kh_grantees
                FOR app_handle IN UNION(
                    (FOR p IN {CollectionNames.PERMISSION.value}
                        FILTER p._from == g AND STARTS_WITH(p._to, "{CollectionNames.APPS.value}/")
                        FILTER g != u._id OR {_aql_kb_edge_role_ok("p")} OR DOCUMENT(p._to).type != "{Connectors.KNOWLEDGE_BASE.value}"
                        RETURN p._to),
                    (FOR r IN {CollectionNames.USER_APP_RELATION.value}
                        FILTER r._from == g
                        RETURN r._to))
                    LET gated = DOCUMENT(app_handle)
                    FILTER gated != null AND {aql_app_in_org("gated", org)} AND {_arango_link_counts("gated")}
                        AND {aql_app_not_deleting("gated")}
                    RETURN gated._key
        )
        """


def use_gate(monkeypatch: pytest.MonkeyPatch, *, before: bool, scan_max: int | None = None) -> None:
    """Every provider reads the gate as it is (switching at ``scan_max``, by default the code's), or as it read before the switch."""
    monkeypatch.setattr(neo4j_provider, "GATE_GRANTEE_SCAN_MAX", _SCAN_MAX if scan_max is None else scan_max)
    monkeypatch.setattr(neo4j_provider.Neo4jProvider, "_kh_gate_cypher", staticmethod(_neo4j_gate_before if before else _NEO4J_GATE))
    monkeypatch.setattr(arango_http_provider.ArangoHTTPProvider, "_kh_gate_aql", staticmethod(_arango_gate_before if before else _ARANGO_GATE))


async def _gate(provider: Any, user: str, org: str, scan_max: int, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
                *, before: bool = False) -> dict:
    """What every caller of the gate reads, with the switch at ``scan_max``, or (``before``) as the gate read it before the switch."""
    use_gate(monkeypatch, before=before, scan_max=scan_max)
    ctx = await provider.get_knowledge_hub_access_context_v2(user, org)
    gated = await provider.get_gated_apps(user, org)
    apps = await (provider.get_user_apps(user) if isinstance(provider, neo4j_provider.Neo4jProvider)
                  else provider.get_user_apps(user, raise_on_error=True))
    return {
        "grantees": sorted(ctx["grantee_ids"]),
        "gated": sorted(ctx["gated_app_ids"]),
        "gated_apps": sorted((a or {}).get("_key") or (a or {}).get("id") for a in gated),
        "user_apps": sorted((a or {}).get("_key") or (a or {}).get("id") for a in apps or []),
    }


async def run(layer: GraphCheckLayer, monkeypatch: pytest.MonkeyPatch, *, seed: int | None = None, kind: type[GateWorld] = GateWorld,
              worlds: int = WORLDS) -> dict[str, int]:
    seed = _seed() if seed is None else seed
    rng = random.Random(seed)
    tally = {"worlds": 0, "asks": 0, "gated": 0, "empty": 0, "near_switch": 0, "crossings": 0, "heavy_grantees": 0, "revoked_memberships": 0}
    provider = layer._provider
    for w in range(worlds):
        world = kind(rng, f"gate{seed % 10_000}w{w}")
        org = world.ns.org
        await _load(layer, world)
        try:
            with world_org(world.ns):
                tally["worlds"] += 1
                tally["near_switch"] += len(world.near_switch())
                tally["heavy_grantees"] += sum(d > SWITCH for d in world.degree.values())
                for viewer in world.viewers():
                    answers = {k: await _gate(provider, viewer, org, k, monkeypatch) for k in (FROM_GRANTEE, FROM_APPS, SWITCH)}
                    answers["before"] = await _gate(provider, viewer, org, SWITCH, monkeypatch, before=True)
                    assert answers["before"] == answers[FROM_APPS] == answers[FROM_GRANTEE] == answers[SWITCH], (
                        f"{layer.name}: the gate differs by where it reads from (seed={seed}, world {w}, viewer {viewer})\n{answers}")
                    tally["asks"] += 1
                    tally["gated"] += len(answers[SWITCH]["gated"])
                    tally["empty"] += not answers[SWITCH]["gated"]
                # Grantees at the switch cross it by a grant and come back by its revocation: each answer must be the one read from the
                # grantee, in the same state of the graph.
                for grantee in world.near_switch()[:2]:
                    record = rng.choice(world.records)
                    await _grant(provider, layer.name, NODE_TARGETS[world.kinds[grantee]], grantee, record)
                    for viewer in world.viewers():
                        assert await _gate(provider, viewer, org, SWITCH, monkeypatch) == \
                            await _gate(provider, viewer, org, SWITCH, monkeypatch, before=True), (
                            f"{layer.name}: after {grantee} crossed the switch (seed={seed}, world {w}, viewer {viewer})")
                    await _revoke(provider, layer.name, grantee, record, "Record")
                    for viewer in world.viewers():
                        assert await _gate(provider, viewer, org, SWITCH, monkeypatch) == \
                            await _gate(provider, viewer, org, SWITCH, monkeypatch, before=True), (
                            f"{layer.name}: after {grantee} came back under the switch (seed={seed}, world {w}, viewer {viewer})")
                    tally["crossings"] += 1
                # A user loses one of its membership edges (of whichever type) between two asks.
                for member, group in rng.sample(world.memberships, min(3, len(world.memberships))):
                    await _revoke(provider, layer.name, member, group, world.kinds[group])
                    for viewer in world.viewers():
                        assert await _gate(provider, viewer, org, SWITCH, monkeypatch) == \
                            await _gate(provider, viewer, org, SWITCH, monkeypatch, before=True), (
                            f"{layer.name}: after {member} lost a membership edge to {group} (seed={seed}, world {w}, viewer {viewer})")
                    tally["revoked_memberships"] += 1
                # A grantee just above the switch loses one of its App grants and drops under it: the App it lost must go at once.
                for grantee, app in world.app_grants_above_switch()[:2]:
                    await _revoke(provider, layer.name, grantee, app, "App")
                    for viewer in world.viewers():
                        assert await _gate(provider, viewer, org, SWITCH, monkeypatch) == \
                            await _gate(provider, viewer, org, SWITCH, monkeypatch, before=True), (
                            f"{layer.name}: after {grantee} lost its grant on {app} (seed={seed}, world {w}, viewer {viewer})")
                    tally["crossings"] += 1
        finally:
            await layer._unload([world.ns.prefix])
    line = f"{layer.name}: seed={seed} " + " ".join(f"{k}={v}" for k, v in tally.items())
    logger.warning("connector-gate differential %s", line)
    print(f"connector-gate differential {line}")
    return tally


async def _grant(provider: Any, store: str, collection: str, grantee: str, record: str) -> None:  # noqa: ANN401
    if store == "neo4j":
        await provider.client.execute_query(
            "MATCH (g {id: $g}), (r:Record {id: $r}) CREATE (g)-[:PERMISSION {type: 'USER', role: 'READER', createdAtTimestamp: $ts}]->(r)",
            parameters={"g": grantee, "r": record, "ts": TS})
    else:
        await provider.http_client.execute_aql(
            "INSERT {_from: CONCAT(@c, '/', @g), _to: CONCAT('records/', @r), type: 'USER', role: 'READER', createdAtTimestamp: @ts} INTO permission",
            bind_vars={"c": collection, "g": grantee, "r": record, "ts": TS})


async def _revoke(provider: Any, store: str, grantee: str, target: str, kind: str) -> None:  # noqa: ANN401
    """Remove one of the grantee's grants on ``target`` (the one just added, or another: the degree goes back down either way)."""
    if store == "neo4j":
        await provider.client.execute_query(
            f"MATCH (g {{id: $g}})-[p:PERMISSION]->(t:{NEO4J_LABELS[kind]} {{id: $t}}) WITH p LIMIT 1 DELETE p",
            parameters={"g": grantee, "t": target})
    else:
        await provider.http_client.execute_aql(
            "FOR p IN permission FILTER PARSE_IDENTIFIER(p._from).key == @g AND p._to == CONCAT(@c, '/', @t) LIMIT 1 REMOVE p IN permission",
            bind_vars={"g": grantee, "t": target, "c": NODE_TARGETS[kind]})


async def test_the_gate_reads_the_same_apps_from_the_grantee_and_from_the_org_as_before(graph_layers, monkeypatch) -> None:
    for layer in graph_layers:
        tally = await run(layer, monkeypatch)
        assert tally["asks"] >= 50 and tally["gated"] and tally["empty"], tally
        assert tally["near_switch"] and tally["heavy_grantees"] and tally["crossings"], tally


def _mutants() -> list[tuple[str, str, str, str]]:
    """(store, name, fragment of the gate, what it becomes): each loses or adds Apps on one side of the switch."""
    return [
        ("neo4j", "apps-without-their-own-orgid", "MATCH (kh_ga:App {orgId: ", "MATCH (kh_ga:App {kh_none: "),
        ("neo4j", "apps-only-by-orgid", "MATCH (:Organization {id: ", "MATCH (:Organization {kh_none: "),
        ("neo4j", "no-user-app-relation", "OPTIONAL MATCH (grantee)-[gateRel:USER_APP_RELATION]->(gatedApp:App)",
         "OPTIONAL MATCH (grantee)-[gateRel:USER_APP_RELATION]->(gatedApp:App) WHERE false WITH grantee, gateRel, gatedApp"),
        ("neo4j", "switch-leaves-a-gap", "kh_deg <= ", "kh_deg < "),
        ("neo4j", "org-side-no-kb-role", "kh_ga AS gatedApp\n            MATCH (grantee)-[gateRel:PERMISSION]->(gatedApp)\n            WHERE ",
         "kh_ga AS gatedApp\n            MATCH (grantee)-[gateRel:PERMISSION]->(gatedApp)\n            WHERE (gatedApp.type = 'KB' AND gateRel.role IS NULL) OR "),
        ("neo4j", "org-side-reversed", "MATCH (grantee)-[gateRel:PERMISSION]->(gatedApp)\n", "MATCH (grantee)<-[gateRel:PERMISSION]-(gatedApp)\n"),
        ("neo4j", "org-side-without-the-gate", "WITH grantee, u, kh_ga AS gatedApp\n            MATCH (grantee)-[gateRel:PERMISSION]->(gatedApp)\n            WHERE ",
         "WITH grantee, u, kh_ga AS gatedApp\n            MATCH (grantee)-[gateRel:PERMISSION]->(gatedApp)\n            WHERE true OR "),
        ("neo4j", "held-apps-not-tested", "WHERE gatedApp.id IN kh_heldIds AND ", "WHERE gatedApp.id IN kh_heldIds OR gatedApp.id IN kh_heldIds AND "),
        ("arango", "no-user-app-relation", "FILTER r._from == g\n", "FILTER false AND r._from == g\n"),
        ("arango", "membership-any-type", 'FILTER DOCUMENT(p._id).type == "USER"', "FILTER true"),
        ("arango", "no-teams", 'OR STARTS_WITH(p._to, "teams/")', ""),
        ("arango", "no-kb-role", _aql_kb_edge_role_ok("p") + " OR ", "true OR "),
        ("arango", "membership-untyped-kept", 'FILTER DOCUMENT(p._id).type == "USER"', 'FILTER DOCUMENT(p._id).type IN ["USER", null]'),
    ]


async def test_the_gate_reads_the_same_apps_in_the_fixed_part_alone(graph_layers, monkeypatch) -> None:
    for layer in graph_layers:
        tally = await run(layer, monkeypatch, kind=_FixedWorld, worlds=1)
        assert tally["gated"] and tally["near_switch"] and tally["crossings"], tally


@pytest.mark.parametrize("fixed_alone", [False, True], ids=["random-worlds", "fixed-part-alone"])
@pytest.mark.parametrize(("store", "name", "fragment", "mutated"), _mutants(), ids=[f"{m[0]}-{m[1]}" for m in _mutants()])
async def test_the_differential_catches_a_broken_gate(graph_layers, monkeypatch, store, name, fragment, mutated, fixed_alone) -> None:
    """The fixed part alone must show each broken gate at the first ask, so whether one is noticed does not hang on the seed."""
    layer = next((lay for lay in graph_layers if lay.name == store), None)
    assert layer is not None, f"no {store} layer"
    client, method = (layer._provider.client, "execute_query") if store == "neo4j" else (layer._provider.http_client, "execute_aql")
    real = getattr(client, method)
    marker = "kh_ga:App" if store == "neo4j" else "DOCUMENT(p._id).type"  # only the new gate: the reference stays as it was
    applied: list[bool] = []

    async def mutant(query: str, *args: object, **kwargs: object) -> object:
        if marker in query and fragment in query:
            applied.append(True)
            query = query.replace(fragment, mutated)
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(client, method, mutant)
    if fixed_alone:
        with pytest.raises(AssertionError, match="differs by where"):
            await run(layer, monkeypatch, kind=_FixedWorld, worlds=1)
    else:
        with pytest.raises(AssertionError, match="differs by where|crossed the switch|came back under|lost its grant|lost a membership"):
            await run(layer, monkeypatch)
    assert applied, f"the mutant {name} never matched the gate"


def _plan_details(plan: dict) -> list[str]:
    args = plan.get("args") or {}
    own = f"{plan.get('operatorType')} {args.get('Details', '')} dbHits={args.get('DbHits', plan.get('dbHits', ''))}"
    return [own, *(d for child in plan.get("children") or [] for d in _plan_details(child))]


_DEGREE = "COUNT { (grantee)-[:PERMISSION]->() }"
_EXPANDING_DEGREE = "COUNT { MATCH (grantee)-[:PERMISSION]->(kh_x) WHERE kh_x.id IS NOT NULL }"
_GRANTEE_PERMISSION_HOP = re.compile(r"\(grantee\)-\[(\w*):PERMISSION|\[(\w*):PERMISSION[^\]]*\]-\(grantee\)")


def _plan_problems(lines: list[str]) -> list[str]:
    """What in a gate plan reads more than one degree per grantee, or expands a grantee's PERMISSION edges other than to its Apps."""
    reads = sum(line.lower().count("getdegree((grantee)-[:permission]->())") for line in lines)
    problems = [] if reads == 1 else [f"the degree is read {reads} times, not once"]
    return problems + [line for line in lines if line.startswith(("Expand", "OptionalExpand", "VarLengthExpand"))
                       and any(var != "gateRel" for m in _GRANTEE_PERMISSION_HOP.finditer(line) for var in m.groups() if var is not None)]


@pytest.mark.parametrize(("degree", "comment"), [(_DEGREE, ""), (_EXPANDING_DEGREE, ""), (_EXPANDING_DEGREE, f"// {_DEGREE}\n")],
                         ids=["as-written", "degree-read-by-expanding", "expanding-with-the-degree-text-in-a-comment"])
async def test_neo4j_reads_a_grantees_degree_once_without_reading_its_edges(graph_layers, neo4j_settings, degree, comment) -> None:
    """The switch must cost one degree read per grantee (GetDegree), not an expansion of the edges it is there to avoid. The other
    cases count the degree by expanding the edges, the last with the degree's text left in a comment: the plan check must see both."""
    layer = next((lay for lay in graph_layers if lay.name == "neo4j"), None)
    assert layer is not None, "no neo4j layer"
    world = GateWorld(random.Random(7), f"gateplan{int(degree == _DEGREE)}{len(comment)}")
    await _load(layer, world)
    driver = AsyncGraphDatabase.driver(neo4j_settings["uri"], auth=(neo4j_settings["username"], neo4j_settings["password"]))
    try:
        gate = neo4j_provider.Neo4jProvider._kh_gate_cypher()
        assert _DEGREE in gate, "the gate no longer reads the degree this way"
        query = f"PROFILE MATCH (u:User {{id: $user_key}})\n{comment}{gate.replace(_DEGREE, degree)} RETURN gatedApps"
        async with driver.session(database=neo4j_settings["database"]) as session:
            result = await session.run(query, user_key=world.users[0], org_id=world.ns.org)
            summary = await result.consume()
        lines = _plan_details(summary.profile)
        print("connector gate plan:\n" + "\n".join(lines))
        problems = _plan_problems(lines)
        if degree == _DEGREE:
            assert not problems, problems
        else:
            assert [p for p in problems if p.startswith("Expand")], f"the plan check missed a degree read by expansion:\n{lines}"
    finally:
        await driver.close()
        await layer._unload([world.ns.prefix])


class _OneGrantWorld(GateWorld):
    """One user of the org holding an App grant throughout."""

    def _build(self) -> None:
        org = self.ns.org
        self.node("Organization", org, name="Org", accountType="individual", isActive=True)
        user = self.node("User", "v", orgId=org, userId=self._id("v"), email="v@x.example", fullName="v")
        self.users = [user]
        self.edge("BELONGS_TO", user, org, entityType="ORGANIZATION")
        self.app = self.node("App", "a", name="a", type="DRIVE", orgId=org, isActive=True, appGroup="Group", scope="team",
                             createdAtTimestamp=TS)
        self.edge("PERMISSION", user, self.app, type="USER", role="OWNER")


@pytest.mark.parametrize("reads", [(1, 0), (0, 1)], ids=["grant-revoked-between-reads", "grant-added-between-reads"])
async def test_an_app_granted_throughout_stays_gated_while_a_grantees_degree_crosses_the_switch(graph_layers, monkeypatch, reads) -> None:
    """Neo4j reads at read-committed: a grant committed while the gate runs can change a grantee's degree between two reads of it. Each
    degree read in the statement is answered here, in order, as GATE_GRANTEE_SCAN_MAX plus ``reads``: the App the user holds throughout
    must stay gated whichever side each read picks."""
    layer = next((lay for lay in graph_layers if lay.name == "neo4j"), None)
    assert layer is not None, "no neo4j layer"
    world = _OneGrantWorld(random.Random(0), f"gatecross{reads[0]}")
    await _load(layer, world)
    client = layer._provider.client
    real = client.execute_query
    seen: list[int] = []

    async def degrees_seen_apart(query: str, *args: object, **kwargs: object) -> object:
        if "kh_ga:App" in query:
            # Parameters, not literals: a literal comparison is folded by the planner, which then fails on the constant-false arms.
            parts = query.split(_DEGREE)
            seen.append(len(parts) - 1)
            query = parts[0] + "".join(f"$kh_degree_{n}{part}" for n, part in enumerate(parts[1:]))
            kwargs["parameters"] = {**(kwargs.get("parameters") or {}),
                                    **{f"kh_degree_{n}": _SCAN_MAX + reads[min(n, len(reads) - 1)] for n in range(len(parts) - 1)}}
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(client, "execute_query", degrees_seen_apart)
    try:
        with world_org(world.ns):
            gated = await layer._provider.get_gated_apps(world.users[0], world.ns.org)
        assert seen and all(seen), "the gate never read the degree"
        assert [a.get("id") for a in gated] == [world.app], f"the App vanished while the degree crossed (reads {reads}): {gated}"
    finally:
        monkeypatch.setattr(client, "execute_query", real)
        await layer._unload([world.ns.prefix])


_SELECTED_ARM_FAILS = {  # a runtime error (division by zero) only in the arm the degree selects
    "grantee-side": ("kh_deg WHERE kh_deg <= ", "kh_deg WHERE CASE WHEN kh_deg <= {k} THEN 1 / (size(grantee.id) - size(grantee.id)) = 1 "
                     "ELSE false END AND kh_deg <= "),
    "org-side": ("kh_deg WHERE kh_deg > ", "kh_deg WHERE CASE WHEN kh_deg > {k} THEN 1 / (size(grantee.id) - size(grantee.id)) = 1 "
                 "ELSE false END AND kh_deg > "),
}


@pytest.mark.parametrize("arm", list(_SELECTED_ARM_FAILS))
async def test_a_failure_in_the_selected_arm_fails_the_gate(graph_layers, monkeypatch, arm) -> None:
    """A read that fails in the arm the degree selected must raise from every caller, never read as fewer Apps."""
    layer = next((lay for lay in graph_layers if lay.name == "neo4j"), None)
    assert layer is not None, "no neo4j layer"
    k = _SCAN_MAX if arm == "grantee-side" else 0  # the user holds one PERMISSION edge: at most K, or above 0
    monkeypatch.setattr(neo4j_provider, "GATE_GRANTEE_SCAN_MAX", k)
    world = _OneGrantWorld(random.Random(0), f"gatefail{k}")
    await _load(layer, world)
    client = layer._provider.client
    real = client.execute_query
    fragment, failing = _SELECTED_ARM_FAILS[arm]
    applied: list[bool] = []

    async def fails_in_the_arm(query: str, *args: object, **kwargs: object) -> object:
        if "kh_ga:App" in query:
            assert fragment in query, f"the gate no longer selects the {arm} arm this way"
            applied.append(True)
            query = query.replace(fragment, failing.format(k=k))
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(client, "execute_query", fails_in_the_arm)
    user, org = world.users[0], world.ns.org
    try:
        with world_org(world.ns):
            for ask in (lambda: layer._provider.get_gated_apps(user, org),
                        lambda: layer._provider.get_knowledge_hub_access_context_v2(user, org),
                        lambda: layer._provider.get_user_apps(user)):
                with pytest.raises(Exception) as raised:  # each caller raises its own way; none may answer
                    await ask()
                assert not isinstance(raised.value, AssertionError), raised.value
        assert applied, "the failure was never planted"
    finally:
        monkeypatch.setattr(client, "execute_query", real)
        await layer._unload([world.ns.prefix])
