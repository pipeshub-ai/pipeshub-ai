"""Knowledge graph view: who may see which node, and what a response must never carry.

The store here is the rule written as data. A passing test is the route agreeing with that rule.
Hidden and missing share one 404. A failed check is 503, never an empty graph.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.api.routes import graph_view as routes
from app.modules.graph_view import knowledge_reads, policy_knowledge
from app.modules.graph_view.sources import knowledge as knowledge_source
from app.services.graph_db.interface.graph_db_provider import AccessCheck

ORG = "org-1"
OTHER = "org-2"
NOT_FOUND = "No readable node matches the request."
FORBIDDEN_CALLS = ("get_team_users", "get_users_with_permission_to_node", "get_groups_with_permission_to_node")


@dataclass
class Rec:
    name: str
    org: str = ORG
    deleted: bool = False
    group: str | None = None
    app: str | None = None
    app_level: bool = False
    placeholder: bool = False
    virtual: str | None = None


@dataclass
class KSpec:
    records: dict[str, Rec] = field(default_factory=dict)
    groups: dict[str, str] = field(default_factory=dict)          # id -> name
    apps: dict[str, str] = field(default_factory=dict)            # id -> name
    acl: dict[str, set[str]] = field(default_factory=dict)        # user -> record, group and app ids
    hide_children: set[str] = field(default_factory=set)
    edges: list[dict] = field(default_factory=list)
    teams: dict[str, dict] = field(default_factory=dict)          # id -> {name, org, members}
    synced_groups: dict[str, dict] = field(default_factory=dict)  # id -> {name, members}
    roles: dict[str, dict] = field(default_factory=dict)
    users: dict[str, dict] = field(default_factory=dict)          # id -> {name, email, service}
    entities: dict[str, dict] = field(default_factory=dict)
    topics: dict[str, str] = field(default_factory=dict)          # id -> name
    grants: list[dict] = field(default_factory=list)
    taxonomy: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> (kind, name), topics aside
    roles_on: dict[tuple[str, str], str] = field(default_factory=dict)  # (user, node) -> collection role
    gate_out: dict[str, set[str]] = field(default_factory=dict)  # user -> apps the connector gate keeps them out of
    limits: dict[str, str] = field(default_factory=dict)  # app -> its accessLimit
    types: dict[str, str] = field(default_factory=dict)  # app -> its connector type
    left_out: bool = False  # the store says that a source the reader may open records in was not read


class KWorld:
    """In-memory knowledge graph. Unscoped member and share-list reads raise."""

    def __init__(self, spec: KSpec) -> None:
        self.spec = spec
        self.calls: list[str] = []
        self.fail_access: Exception | None = None

    def _forbid(self, name: str) -> None:
        self.calls.append(name)
        raise RuntimeError(name)

    async def get_team_users(self, *a: object, **k: object) -> None:
        self._forbid("get_team_users")

    async def get_users_with_permission_to_node(self, *a: object, **k: object) -> None:
        self._forbid("get_users_with_permission_to_node")

    async def get_groups_with_permission_to_node(self, *a: object, **k: object) -> None:
        self._forbid("get_groups_with_permission_to_node")

    async def get_nodes_by_field_in(self, collection: str, field_name: str, values: list, *a: object, **k: object) -> list:
        if collection == "apps":
            return [{"_key": v, "type": self.spec.types.get(v), "accessLimit": self.spec.limits.get(v)}
                    for v in values if v in self.spec.apps]
        named = {"groups": self.spec.synced_groups, "roles": self.spec.roles}.get(collection, {})
        return [{"_key": v, "name": named[v]["name"], "connectorId": named[v].get("app")} for v in values if v in named]

    async def get_user_by_user_id(self, user_id: str, **k: object) -> dict | None:
        user = self.spec.users.get(user_id)
        if not user:
            return None
        return {"_key": user_id, "userId": user_id, "fullName": user["name"], "email": user.get("email") or "",
                "service": bool(user.get("service"))}

    async def check_access(self, user_key: str, org_id: str, *, node_ids=(), virtual_record_ids=(), **k: object) -> AccessCheck:
        if self.fail_access:
            raise self.fail_access
        allowed = set(self.spec.acl.get(user_key, set())) - self.spec.gate_out.get(user_key, set())
        shown: set[str] = set()
        placeholders: set[str] = set()
        for nid in node_ids:
            rec = self.spec.records.get(nid)
            if rec is None:
                if nid in allowed and (nid in self.spec.groups or nid in self.spec.apps):
                    shown.add(nid)
                continue
            if rec.deleted or rec.org != org_id:
                continue
            if rec.group in self.spec.hide_children:
                continue
            if nid in allowed or (rec.app_level and rec.app in allowed) or (rec.placeholder and rec.group in allowed):
                shown.add(nid)
                if rec.placeholder:
                    placeholders.add(nid)
        by_virtual: dict[str, str] = {}
        for vid in virtual_record_ids:
            rec = next((r for r in self.spec.records.values() if r.virtual == vid), None)
            rid = next((i for i, r in self.spec.records.items() if r.virtual == vid), None)
            if rec and rid and not rec.placeholder and not rec.deleted and rec.org == org_id and (
                rid in allowed or (rec.app_level and rec.app in allowed)
            ):
                by_virtual[vid] = rid
        return AccessCheck(node_ids=frozenset(shown), records_by_vrid=by_virtual, placeholder_ids=frozenset(placeholders),
                           names={i: self.spec.records[i].name for i in shown if i in self.spec.records})

    async def get_knowledge_hub_node_access(self, node_id: str, user_key: str, org_id: str, folder_mime_types, **k: object) -> dict | None:
        if node_id not in (await self.check_access(user_key, org_id, node_ids=[node_id])).node_ids:
            return None
        rec = self.spec.records.get(node_id)
        name = rec.name if rec else self.spec.groups.get(node_id) or self.spec.apps.get(node_id)
        return {"id": node_id, "name": name, "userRole": self.spec.roles_on.get((user_key, node_id))}

    async def get_user_apps(self, user_id: str, transaction: str | None = None) -> list[dict]:
        # Not the gate: it knows no org and skips the narrowing a gate may add (``gate_out``).
        allowed = set(self.spec.acl.get(user_id, set()))
        return [{"id": aid, "name": name} for aid, name in self.spec.apps.items() if aid in allowed]

    async def get_gated_apps(self, user_key: str, org_id: str, transaction: str | None = None) -> list[dict]:
        if org_id != ORG:
            return []
        allowed = set(self.spec.acl.get(user_key, set())) - self.spec.gate_out.get(user_key, set())
        return [{"id": aid, "name": name} for aid, name in self.spec.apps.items() if aid in allowed]

    async def get_user_teams(self, user_key: str, *a: object, org_id: str | None = None, is_org_admin: bool = False,
                             include_service_accounts: bool = False, **k: object) -> tuple[list[dict], int]:
        self.calls.append("get_user_teams")
        found = []
        for tid, team in self.spec.teams.items():
            if org_id and team["org"] != org_id:
                continue
            if not is_org_admin and user_key not in team["members"]:
                continue
            members = []
            for uid in team["members"]:
                user = self.spec.users[uid]
                if user.get("service") and not include_service_accounts:
                    continue
                members.append({"id": uid, "userId": uid, "userName": user["name"], "userEmail": user.get("email") or "",
                                "role": "MEMBER"})
            found.append({"id": tid, "name": team["name"], "members": members, "memberCount": len(members)})
        found.sort(key=lambda t: t["id"])
        return found, len(found)

    # ---- the store reads the knowledge graph is composed from, answered from the spec -------------------------
    def _edges(self, *, org_id: str = ORG) -> list[dict]:
        return [e for e in self.spec.edges if e.get("org", ORG) == org_id]

    async def get_node_relations_batch(self, record_ids: list[str], relation_types: list[str], **k: object) -> dict:
        out = {rid: {"parents": [], "children": []} for rid in record_ids}
        for e in self._edges():
            if e["fromKind"] == e["toKind"] == "record" and e["type"] in relation_types:
                if e["fromId"] in out:
                    out[e["fromId"]]["parents"].append({"record_id": e["toId"], "relationType": e["type"]})
                if e["toId"] in out:
                    out[e["toId"]]["children"].append({"record_id": e["fromId"], "relationType": e["type"]})
        return out

    async def get_named_entity_mentions_from_records(self, org_id: str, record_ids: list[str]) -> list[dict]:
        return [{"recordId": e["fromId"], "entityId": e["toId"], "extractedNames": e.get("extractedNames")}
                for e in self._edges(org_id=org_id) if e["type"] == "mentionsEntity" and e["fromId"] in record_ids]

    async def get_record_taxonomy_links(self, record_keys: list[str], *a: object, **k: object) -> list[dict]:
        collections = {"topic": "topics", "category": "categories", "subcategory": "subcategories1",
                       "language": "languages", "department": "departments"}
        rows = []
        for e in self._edges():
            kind = e["toKind"]
            if e["fromId"] not in record_keys or kind not in collections:
                continue
            name = self.spec.topics.get(e["toId"]) if kind == "topic" else self.spec.taxonomy[e["toId"]][1]
            rows.append({"recordId": e["fromId"], "collection": collections[kind], "entityId": e["toId"], "name": name,
                         "canonical": True, "extractedName": name, "extractedNames": None, "migrated": False})
        return rows

    async def get_record_people(self, record_id: str, org_id: str) -> list[dict]:
        return [{"id": e["toId"], "name": self.spec.users[e["toId"]]["name"]} for e in self._edges(org_id=org_id)
                if e["fromId"] == record_id and e["toKind"] == "user"]

    async def get_edges_from_node(self, node_id: str, edge_collection: str, *a: object, **k: object) -> list[dict]:
        coll, _, key = node_id.partition("/")
        if edge_collection == "entityRelations":
            return [{"_from": node_id, "_to": f"users/{e['toId']}", "edgeType": e["type"]}
                    for e in self._edges() if e["fromId"] == key and e["toKind"] == "user"]
        if edge_collection == "inheritPermissions":
            return [{"_from": node_id, "_to": f"recordGroups/{g['principalId']}"} for g in self.spec.grants
                    if g.get("via") == "inherit" and g["target"] == f"record:{key}"]
        if edge_collection == "interCategoryRelations":
            return [{"_from": node_id, "_to": f"categories/{e['toId']}"}
                    for e in self._edges() if e["type"] == edge_collection and e["fromId"] == key]
        return []

    async def get_edges_to_node(self, node_id: str, edge_collection: str, *a: object, **k: object) -> list[dict]:
        coll, _, key = node_id.partition("/")
        if edge_collection == "permission":
            kind = {"records": "record", "recordGroups": "record_group", "apps": "app"}[coll]
            # The Neo4j shape: the ends in two fields each, no ``_from``.
            return [{"from_collection": f"{g['principalKind']}s", "from_id": g["principalId"]} for g in self.spec.grants
                    if g["target"] == f"{kind}:{key}" and g["principalKind"] != "record_group"]
        if edge_collection == "interCategoryRelations":
            return [{"_from": f"subcategories1/{e['fromId']}", "_to": node_id}
                    for e in self._edges() if e["type"] == edge_collection and e["toId"] == key]
        return []

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **k: object) -> dict:
        teams = [tid for tid, team in self.spec.teams.items() if user_key in team["members"]]
        held = [e["toId"] for e in self._edges() if e["type"] == "memberOf" and e["fromId"] == user_key
                and e["toKind"] in {"group", "role"}]
        gated = (self.spec.acl.get(user_key, set()) & set(self.spec.apps)) - self.spec.gate_out.get(user_key, set())
        return {"grantee_ids": [user_key, *teams, *held, org_id], "gated_app_ids": sorted(gated)}

    # ---- the entity index's permission-checked reads (``entity_permissions``) -------------------------------
    async def readable(self, user: str, kind: str, ident: str) -> list[dict]:
        ids = [e["fromId"] for e in self._edges()
               if e["fromKind"] == "record" and e["toKind"] == kind and e["toId"] == ident]
        admitted = (await self.check_access(user, ORG, node_ids=ids)).node_ids
        return [{"_key": i} for i in dict.fromkeys(ids) if i in admitted]

    def kind_of(self, ident: str) -> str:
        if ident in self.spec.entities:
            return "named_entity"
        return "topic" if ident in self.spec.topics else self.spec.taxonomy.get(ident, ("", ""))[0]


async def _context(graph: KWorld, *, org_id: str, user_id: str, **k: object) -> NS:
    return NS(user=user_id, leaves_out=graph.spec.left_out)


async def _probe(graph: KWorld, context: NS, entities: list[tuple[str, str]], **k: object) -> NS:
    found = {ident: NS(records=rows) for ident, kind in entities if (rows := await graph.readable(context.user, kind, ident))}
    return NS(permitted=found, timed_out=False)


async def _entity_records(graph: KWorld, context: NS, *, entity_id: str, entity_type: str, limit: int = 20, **k: object) -> NS:
    rows = await graph.readable(context.user, entity_type, entity_id)
    return NS(records=rows[:limit], next_offset=1 if len(rows) > limit else None, capped=False)


async def _person_records(graph: KWorld, context: NS, *, nodes: list[tuple[str, str]], limit: int = 20, **k: object) -> NS:
    rows = [r for _coll, ident in nodes for r in await graph.readable(context.user, "user", ident)]
    return NS(records=rows[:limit], next_offset=None, capped=False)


async def _entity_search(store: object, graph: KWorld, context: NS, query: str, *, entity_types: list[str], **k: object) -> list:
    """Matches on stored names, as the index does; shows only a spelling from a record the caller can read."""
    stored = {**{i: e["stored"] for i, e in graph.spec.entities.items()}, **graph.spec.topics,
              **{i: name for i, (_kind, name) in graph.spec.taxonomy.items()}}
    hits = []
    for ident, name in stored.items():
        kind = graph.kind_of(ident)
        if query.casefold() not in name.casefold() or kind not in entity_types:
            continue
        readable = {r["_key"] for r in await graph.readable(context.user, kind, ident)}
        if not readable:
            continue
        if kind == "named_entity":
            spelled = next(n for e in graph.spec.edges if e["toId"] == ident and e["fromId"] in readable
                           for n in e["extractedNames"])
        hits.append(NS(entity_type=kind, entity_id=ident, name=spelled if kind == "named_entity" else name))
    return hits


@pytest.fixture(autouse=True)
def _entity_index(monkeypatch) -> None:
    async def on(*a: object, **k: object) -> bool:
        return True

    async def store(*a: object, **k: object) -> object:
        return object()

    monkeypatch.setattr(routes, "is_knowledge_graph_view_enabled", on)
    monkeypatch.setattr(routes, "load_entity_vector_store", store)
    for module in (policy_knowledge, knowledge_source):
        monkeypatch.setattr(module, "get_entity_access_context", _context)
    monkeypatch.setattr(knowledge_source, "search_entities_for_user", _entity_search)
    for module in (policy_knowledge, knowledge_reads):
        monkeypatch.setattr(module, "probe_permitted_entities", _probe)
        monkeypatch.setattr(module, "list_accessible_person_records", _person_records)
    monkeypatch.setattr(knowledge_reads, "list_accessible_entity_records", _entity_records)


class _Container:
    def __init__(self, graph: KWorld) -> None:
        self._graph = graph

    async def graph_provider(self) -> KWorld:
        return self._graph

    def config_service(self) -> None:
        return None


def client(graph: KWorld, user: str, *, role: str = "member", oauth: list[str] | None = None,
           token_type: str | None = None) -> TestClient:
    app = FastAPI()
    app.container = _Container(graph)

    @app.middleware("http")
    async def _auth(request: Request, call_next) -> Response:
        body: dict = {"orgId": ORG, "userId": user, "role": role}
        if oauth is not None:
            body["isOAuth"] = True
            body["oauthScopes"] = oauth
        if token_type:
            body["token_type"] = token_type
        request.state.user = body
        return await call_next(request)

    app.include_router(routes.router, prefix="/api/v1")
    return TestClient(app, raise_server_exceptions=False)


def expand(graph: KWorld, user: str, ids: list[str], **body: object) -> Response:
    return client(graph, user, role=str(body.pop("role", "member"))).post(
        "/api/v1/graph/expand", json={"source": "knowledge", "nodeIds": ids, **body})


def revalidate(graph: KWorld, user: str, ids: list[str], **body: object) -> Response:
    return client(graph, user).post("/api/v1/graph/revalidate", json={"source": "knowledge", "nodeIds": ids, **body})


def access_path(graph: KWorld, user: str, nid: str, **body: object) -> Response:
    return client(graph, user, role=str(body.pop("role", "member"))).post(
        "/api/v1/graph/access-path", json={"source": body.pop("source", "knowledge"), "nodeId": nid, **body})


def search(graph: KWorld, user: str, query: str) -> Response:
    return client(graph, user).post("/api/v1/graph/search", json={"source": "knowledge", "query": query})


def ids_of(res) -> set[str]:
    return {n["id"] for n in res.json()["nodes"]}


def edge_types(res) -> set[str]:
    return {e["type"] for e in res.json()["edges"]}


def dumped(res) -> str:
    return json.dumps(res.json())


def _user(name: str, email: str, *, service: bool = False) -> dict:
    return {"name": name, "email": email, "service": service}


def persona() -> KSpec:
    """ada reads R1 (via T1) and R2 (direct). ben reads R3. admin has no record grant.

    sam is ada's teammate. svc is a service account on T1. ned shares the synced group with cara.
    """
    spec = KSpec(
        records={
            "R1": Rec("Report 1", group="G1"),
            "R2": Rec("Report 2"),
            "R3": Rec("Ben only"),
            "R4": Rec("Cara record", group="Gsecret"),
            "R5": Rec("Eve row", group="GB"),
            "R6": Rec("hidden-r6", group="GB"),
            "RA": Rec("App row", app="A", app_level=True),
            "Rtrash": Rec("Trashed", deleted=True),
            "Rother": Rec("Other org", org=OTHER),
            "S": Rec("Stub", group="Gfolder", placeholder=True, virtual="v-stub"),
            "Rreal": Rec("Real", virtual="v-real"),
            "Rchild": Rec("Child", group="Ghide"),
            "Nroot": Rec("Hub"),
        },
        groups={"G1": "Space", "Gsecret": "layoffs-2026", "GB": "Shared", "Gfolder": "Folder", "Ghide": "Quiet"},
        apps={"A": "App connector"},
        hide_children={"Ghide"},
        users={
            "ada": _user("Ada", "ada@example.com"),
            "ben": _user("Ben", "ben@example.com"),
            "admin": _user("Admin", "admin@example.com"),
            "cara": _user("Cara", "cara@example.com"),
            "dana": _user("Dana", "dana@example.com"),
            "eve": _user("Eve", "eve@example.com"),
            "sam": _user("Sam", "sam@example.com"),
            "svc": _user("Bot", "svc@example.com", service=True),
            "ned": _user("Ned", "ned@example.com"),
        },
        teams={
            "T1": {"name": "Alpha", "org": ORG, "members": ["ada", "sam", "svc"]},
            "T2": {"name": "Beta", "org": ORG, "members": ["ben"]},
            "ALL": {"name": "Everyone", "org": ORG, "members": ["ada", "sam", "svc", *[f"m{i}" for i in range(120)]]},
        },
        synced_groups={"Gsync": {"name": "layoffs-2026", "members": ["cara", "ned"]}},
        roles={"role-eng": {"name": "Engineer", "members": ["ada", "ned"]}},
        entities={
            "E1": {"stored": "ACME INC", "spelling": "Acme", "aliases": ["secret-alias"], "records": ["R1"], "capped": True,
                   "hidden_total": 999, "co": "HiddenCo"},
            "E2": {"stored": "BETA", "spelling": "Beta", "aliases": [], "records": ["R3"], "capped": False, "hidden_total": 0,
                   "co": ""},
        },
        topics={"P1": "Planning", "P3": "SecretTopic"},
    )
    for i in range(120):
        spec.users[f"m{i}"] = _user(f"Member {i}", f"m{i}@example.com")
    for i in range(130):
        spec.records[f"P{i}"] = Rec(f"Page {i}")
    spec.acl = {
        "ada": {"R1", "R2", "G1", "Gfolder", "S", "Rreal", "Ghide", "Nroot", *[f"P{i}" for i in range(130)]},
        "ben": {"R3"},
        "admin": set(),
        "cara": {"R4", "Gsecret"},
        "dana": set(),
        "eve": {"A", "R5", "GB"},
    }
    spec.edges = [
        {"fromKind": "record", "fromId": "R1", "toKind": "record", "toId": "R3", "type": "LINKED_TO"},
        {"fromKind": "record", "fromId": "R1", "toKind": "named_entity", "toId": "E1", "type": "mentionsEntity",
         "extractedNames": ["Acme"], "storedName": "ACME INC", "aliases": ["secret-alias"], "seenAt": 5000},
        {"fromKind": "record", "fromId": "R3", "toKind": "named_entity", "toId": "E1", "type": "mentionsEntity",
         "extractedNames": ["HiddenSpelling"], "storedName": "ACME INC", "seenAt": 1},
        {"fromKind": "record", "fromId": "R3", "toKind": "named_entity", "toId": "E2", "type": "mentionsEntity",
         "extractedNames": ["Beta"], "seenAt": 9},
        {"fromKind": "named_entity", "fromId": "E1", "toKind": "named_entity", "toId": "E3", "type": "coMention"},
        {"fromKind": "record", "fromId": "R1", "toKind": "topic", "toId": "P1", "type": "belongsToTopic"},
        {"fromKind": "record", "fromId": "R3", "toKind": "topic", "toId": "P3", "type": "belongsToTopic"},
        {"fromKind": "record", "fromId": "R1", "toKind": "user", "toId": "sam", "type": "CREATED_BY"},
        {"fromKind": "record", "fromId": "R1", "toKind": "record", "toId": "Rtrash", "type": "LINKED_TO"},
        {"fromKind": "record", "fromId": "R1", "toKind": "record", "toId": "Rother", "type": "LINKED_TO"},
        {"fromKind": "record_group", "fromId": "Gfolder", "toKind": "record", "toId": "S", "type": "PARENT_CHILD"},
        {"fromKind": "record_group", "fromId": "Ghide", "toKind": "record", "toId": "Rchild", "type": "PARENT_CHILD"},
        {"fromKind": "record_group", "fromId": "GB", "toKind": "record", "toId": "R5", "type": "PARENT_CHILD"},
        {"fromKind": "record_group", "fromId": "GB", "toKind": "record", "toId": "R6", "type": "PARENT_CHILD"},
        {"fromKind": "app", "fromId": "A", "toKind": "record", "toId": "RA", "type": "PARENT_CHILD"},
        {"fromKind": "record", "fromId": "R2", "toKind": "user", "toId": "ben", "type": "permission"},
        {"fromKind": "user", "fromId": "ben", "toKind": "app", "toId": "A", "type": "userAppRelation"},
        {"fromKind": "user", "fromId": "ada", "toKind": "group", "toId": "Gsync", "type": "memberOf"},
        {"fromKind": "user", "fromId": "cara", "toKind": "group", "toId": "Gsync", "type": "memberOf"},
        {"fromKind": "user", "fromId": "ned", "toKind": "group", "toId": "Gsync", "type": "memberOf"},
        {"fromKind": "user", "fromId": "ada", "toKind": "role", "toId": "role-eng", "type": "memberOf"},
        {"fromKind": "user", "fromId": "ned", "toKind": "role", "toId": "role-eng", "type": "memberOf"},
        {"fromKind": "user", "fromId": "svc", "toKind": "team", "toId": "T1", "type": "memberOf"},
    ]
    # The caller is not on Gsync; that edge above is a trap. Remove ada's synced membership.
    spec.edges = [e for e in spec.edges if not (e["fromId"] == "ada" and e["toId"] == "Gsync")]
    for i in range(130):
        spec.edges.append({"fromKind": "record", "fromId": "Nroot", "toKind": "record", "toId": f"P{i}", "type": "LINKED_TO"})
    spec.grants = [
        {"principalKind": "team", "principalId": "T1", "target": "record:R1"},
        {"principalKind": "user", "principalId": "ben", "target": "record:R1"},
        {"principalKind": "user", "principalId": "sam", "target": "record:R1"},
        {"principalKind": "user", "principalId": "ada", "target": "record:R2"},
        {"principalKind": "group", "principalId": "Gsync", "target": "record:R4"},
        {"principalKind": "user", "principalId": "ned", "target": "record:R4"},
        {"principalKind": "record_group", "principalId": "Ghide", "target": "record:Rchild", "via": "inherit"},
        {"principalKind": "team", "principalId": "T1", "target": "record_group:Ghide"},
    ]
    return spec


def world() -> KWorld:
    return KWorld(persona())


@pytest.fixture(autouse=True)
def _empty_browse(monkeypatch) -> None:
    """The browse listing is a separate service; a test that needs it sets its own."""
    from app.modules.graph_view.sources import knowledge as src

    class Nav:
        async def navigate(self, node_id=None, limit=50, name_filter=None, everywhere=False) -> NS:
            # A node's children as the spec files them; the policy decides which of them the caller keeps.
            records = self.graph.spec.records
            return NS(rows=[NS(id=e["toId"], name=records[e["toId"]].name, node_type="record")
                            for e in self.graph.spec.edges if e["type"] == "PARENT_CHILD" and e["fromId"] == node_id])

        def __init__(self, graph: KWorld) -> None:
            self.graph = graph

    monkeypatch.setattr(src.KnowledgeSource, "_navigator", lambda self, key: Nav(self._graph))


def _browse(monkeypatch, **by_node) -> list[dict]:
    """Make the browse listing answer ``by_node`` (node id -> view); ``seen`` records the calls."""
    from app.modules.graph_view.sources import knowledge as src

    seen: list[dict] = []

    class Nav:
        async def navigate(self, node_id=None, limit=50, name_filter=None, everywhere=False) -> NS:
            seen.append({"node_id": node_id, "name_filter": name_filter})
            return by_node.get(node_id or "*")

    monkeypatch.setattr(src.KnowledgeSource, "_navigator", lambda self, key: Nav())
    return seen


@pytest.mark.parametrize("left_out", [False, True])
def test_the_view_says_when_a_source_was_left_out(left_out: bool) -> None:
    """A topic keeps the records that were found and a search its hits; both say that there may be more. A record's own links
    are checked one by one, so nothing is left out of them."""
    graph = world()
    graph.spec.left_out = left_out
    for opened, by_source in (("topic:P1", True), ("record:R1", False)):
        got, same = expand(graph, "ada", [opened]).json(), expand(world(), "ada", [opened]).json()
        assert got["page"]["incomplete"] is (left_out and by_source), opened
        assert (got["nodes"], got["edges"]) == (same["nodes"], same["edges"])
        counted = expand(graph, "ada", [opened], count=True).json()
        assert [a["atLeast"] for a in counted["anchors"]] == [left_out and by_source], opened
        assert counted["page"]["truncated"] is False
    for query in ("plan", "nothing is called this"):
        found = search(graph, "ada", query).json()
        assert found.get("incomplete", False) is left_out
        assert found["nodes"] == search(world(), "ada", query).json()["nodes"]


def test_ada_sees_her_records_neighbours_and_not_bens() -> None:
    res = expand(world(), "ada", ["record:R1"])
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "private, no-store"
    assert "record:R1" in ids_of(res)
    assert "named_entity:E1" in ids_of(res) and "topic:P1" in ids_of(res) and "user:sam" in ids_of(res)
    assert "record:R3" not in ids_of(res)
    assert "permission" not in edge_types(res) and "userAppRelation" not in edge_types(res)
    text = dumped(res)
    assert "ACME INC" not in text and "secret-alias" not in text and "HiddenSpelling" not in text
    assert "HiddenCo" not in text and "999" not in text
    node = next(n for n in res.json()["nodes"] if n["id"] == "named_entity:E1")
    assert node["label"] == "Acme"


def test_ben_expand_of_adas_record_matches_a_missing_id() -> None:
    graph = world()
    hidden, missing = expand(graph, "ben", ["record:R1"]), expand(graph, "ben", ["record:nope"])
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json() == {"detail": NOT_FOUND}
    assert hidden.headers["cache-control"] == "private, no-store"


def test_admin_without_a_grant_gets_the_same_404_and_is_not_drawn_as_a_member_of_teams() -> None:
    graph = world()
    denied = expand(graph, "admin", ["record:R1"], role="admin")
    assert denied.status_code == 404 and denied.json()["detail"] == NOT_FOUND
    mine = expand(graph, "admin", ["user:admin"], role="admin")
    assert mine.status_code == 200, mine.text
    assert "team:T1" not in ids_of(mine) and "team:T2" not in ids_of(mine)
    opened = expand(graph, "admin", ["team:T2"], role="admin")
    assert opened.status_code == 200, opened.text
    assert not [e for e in opened.json()["edges"] if e["from"] == "user:admin"]


def test_other_org_trash_and_hidden_children_stay_out() -> None:
    res = expand(world(), "ada", ["record:R1"])
    assert "record:Rtrash" not in ids_of(res) and "record:Rother" not in ids_of(res)
    quiet = expand(world(), "ada", ["record_group:Ghide"])
    assert quiet.status_code == 200 and "record:Rchild" not in ids_of(quiet)


def test_a_placeholder_opens_from_its_folder_and_not_from_a_virtual_id() -> None:
    opened = expand(world(), "ada", ["record_group:Gfolder"])
    assert "record:S" in ids_of(opened)
    res = client(world(), "ada").post("/api/v1/graph/resolve", json={"source": "knowledge", "virtualRecordId": "v-stub"})
    assert res.status_code == 404


def test_a_virtual_id_the_check_could_not_decide_is_not_a_missing_one(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = world()

    async def undecided(*_: object, **__: object) -> AccessCheck:
        return AccessCheck(undecided=frozenset({"v-stub"}))

    monkeypatch.setattr(graph, "check_access", undecided)
    res = client(graph, "ada").post("/api/v1/graph/resolve", json={"source": "knowledge", "virtualRecordId": "v-stub"})
    assert res.status_code == 503


def test_eve_sees_app_level_records_and_not_the_record_level_neighbour() -> None:
    res = expand(world(), "eve", ["record_group:GB"])
    assert "record:R5" in ids_of(res) and "record:R6" not in ids_of(res)
    assert "hidden-r6" not in dumped(res)
    app = expand(world(), "eve", ["app:A"])
    assert app.status_code == 200


def test_a_connected_app_limit_removes_a_record_check_access_would_allow(monkeypatch) -> None:
    async def outside(_request, _graph, _org, user, ids) -> set[str]:
        return {"R2"} if user == "ada" else set()

    monkeypatch.setattr(routes, "ids_outside_connection", outside)
    graph = world()
    res = expand(graph, "ada", ["record:R1", "record:R2"])
    # R2 is an anchor the limit removes, so the whole request is not 404: R1 remains.
    assert res.status_code == 200 and "record:R2" not in ids_of(res)
    again = revalidate(graph, "ada", ["record:R1", "record:R2"])
    assert again.json()["visible"] == ["record:R1"]


def test_entity_search_uses_the_spelling_on_readable_records_only() -> None:
    graph = world()
    ada = search(graph, "ada", "Acme")
    assert ada.status_code == 200 and {n["id"] for n in ada.json()["nodes"]} == {"named_entity:E1"}
    assert "ACME INC" not in dumped(ada)
    ben = search(graph, "ben", "ACME")
    assert [n["label"] for n in ben.json()["nodes"]] == ["HiddenSpelling"]  # his own record's spelling, not Ada's
    assert search(graph, "dana", "ACME").json()["nodes"] == []
    assert search(graph, "ada", "SecretTopic").json()["nodes"] == []


def test_expanding_me_includes_the_apps_all_records_would_list() -> None:
    res = expand(world(), "eve", ["user:eve"])
    assert res.status_code == 200, res.text
    assert "app:A" in ids_of(res)
    app = next(n for n in res.json()["nodes"] if n["id"] == "app:A")
    assert app["label"] == "App connector"
    # A stored userAppRelation does not show an app the caller cannot open.
    hidden = expand(world(), "ben", ["user:ben"])
    assert "app:A" not in ids_of(hidden)


@pytest.mark.parametrize("gated_out", [True, False], ids=["gate-closed", "gate-open"])
def test_an_app_the_connector_gate_keeps_the_caller_out_of_is_not_drawn_or_named(gated_out: bool) -> None:
    # Twins that differ only in whether the gate admits eve to app A. The app list comes from the gate, as All records'
    # does: an app list the gate did not narrow must not draw the app or carry its name.
    graph = world()
    if gated_out:
        graph.spec.gate_out = {"eve": {"A"}}
    me, opened = expand(graph, "eve", ["user:eve"]), expand(graph, "eve", ["app:A"])
    assert me.status_code == 200, me.text
    if gated_out:
        assert "app:A" not in ids_of(me)
        assert "App connector" not in dumped(me)
        assert opened.status_code == 404 and opened.json()["detail"] == NOT_FOUND
        assert "App connector" not in dumped(opened)
    else:  # negative control: the same world with the gate open draws and names the app
        assert "app:A" in ids_of(me)
        assert next(n for n in me.json()["nodes"] if n["id"] == "app:A")["label"] == "App connector"
        assert opened.status_code == 200 and "app:A" in ids_of(opened)


def test_an_app_opened_on_its_own_has_its_name_and_the_callers_link_to_it() -> None:
    res = expand(world(), "eve", ["app:A"])
    assert res.status_code == 200, res.text
    app = next(n for n in res.json()["nodes"] if n["id"] == "app:A")
    assert app["label"] == "App connector"
    assert "user:eve" in ids_of(res)
    # Another person's link to the same app is not drawn.
    assert "user:ben" not in ids_of(res)


def test_an_opened_app_lists_what_is_filed_in_it_and_only_what_the_caller_may_read(monkeypatch) -> None:
    from app.modules.graph_view.sources import knowledge as src

    rows = [NS(id="RA", name="alpha-shared", node_type="record"), NS(id="R6", name="hidden-r6", node_type="record"),
            NS(id="GB", name="Folder", node_type="recordGroup")]

    class Nav:
        async def navigate(self, node_id, limit) -> NS:
            return NS(rows=rows if node_id == "A" else [])

    monkeypatch.setattr(src.KnowledgeSource, "_navigator", lambda self, key: Nav())
    res = expand(world(), "eve", ["app:A"])
    assert res.status_code == 200, res.text
    assert "record:RA" in ids_of(res) and "record_group:GB" in ids_of(res)
    assert "record:R6" not in ids_of(res) and "hidden-r6" not in dumped(res)
    first = next(n for n in res.json()["nodes"] if n["id"] == "record:RA")
    assert first["label"] == "alpha-shared"


def test_expanding_me_shows_my_teams_and_not_another_teams() -> None:
    res = expand(world(), "ada", ["user:ada"])
    assert res.status_code == 200, res.text
    assert "team:T1" in ids_of(res) and "team:T2" not in ids_of(res)
    assert "role:role-eng" in ids_of(res)
    assert "user:ned" not in ids_of(res)


def test_every_synced_group_of_the_caller_opens() -> None:
    graph = world()
    spec = graph.spec
    many = [f"G{i:03}" for i in range(150)]
    spec.synced_groups.update({g: {"name": g, "members": ["ada"]} for g in many})
    spec.edges += [{"fromKind": "user", "fromId": "ada", "toKind": "group", "toId": g, "type": "memberOf"} for g in many]
    assert expand(graph, "ada", ["group:G149"]).status_code == 200


def test_team_members_follow_the_teams_page_and_skip_service_accounts() -> None:
    res = expand(world(), "ada", ["team:T1"])
    assert "user:sam" in ids_of(res) and "user:svc" not in ids_of(res) and "svc@example.com" not in dumped(res)
    assert expand(world(), "ben", ["team:T1"]).status_code == 404
    admin = expand(world(), "admin", ["team:T2"], role="admin")
    assert "user:ben" in ids_of(admin)


def test_the_all_team_is_paged() -> None:
    first = expand(world(), "ada", ["team:ALL"], limit=100)
    assert first.status_code == 200, first.text
    assert first.json()["page"]["truncated"] is True and first.json()["page"]["nextCursor"]
    assert "user:svc" not in ids_of(first)
    second = expand(world(), "ada", ["team:ALL"], limit=100, cursor=first.json()["page"]["nextCursor"])
    assert second.status_code == 200 and not (ids_of(first) & ids_of(second) - {"team:ALL"})


def test_a_synced_group_shows_the_callers_membership_and_not_the_other_members() -> None:
    res = expand(world(), "cara", ["user:cara"])
    assert "group:Gsync" in ids_of(res) and "user:ned" not in ids_of(res)
    assert "layoffs-2026" not in dumped(expand(world(), "dana", ["user:dana"]))
    assert expand(world(), "dana", ["group:Gsync"]).status_code == 404
    assert expand(world(), "dana", ["record:R4"]).status_code == 404


def test_the_groups_of_a_connector_limited_to_its_creator_show_only_to_the_creator() -> None:
    """Without a licence the groups a connector copied give nobody but its creator access, so nobody else sees them."""
    graph = world()
    graph.spec.synced_groups["Gsync"]["app"] = "A"
    graph.spec.roles["role-eng"]["app"] = "A"
    graph.spec.acl["ned"] = {"A"}     # the connector's creator: the gate lets them through
    # Not in the app and no limit on it: a group is still the caller's own.
    assert "group:Gsync" in ids_of(expand(graph, "cara", ["user:cara"]))

    graph.spec.limits["A"] = "CREATOR"
    assert ids_of(expand(graph, "cara", ["user:cara"])) == {"user:cara"}
    assert expand(graph, "cara", ["group:Gsync"]).status_code == 404
    assert search(graph, "cara", "layoffs").json()["nodes"] == []
    assert revalidate(graph, "cara", ["group:Gsync"]).json()["visible"] == []
    assert "role:role-eng" not in ids_of(expand(graph, "ada", ["user:ada"]))
    assert "group:Gsync" in ids_of(expand(graph, "ned", ["user:ned"]))
    graph.spec.limits["A"] = ""     # a value nobody writes still names nobody, as at the connector gate
    assert "group:Gsync" not in ids_of(expand(graph, "cara", ["user:cara"]))


def test_the_groups_of_a_custom_source_show_only_to_whom_its_door_lets_in() -> None:
    """The door of a custom source keeps people out without any limit on the source."""
    graph = world()
    graph.spec.synced_groups["Gsync"]["app"] = "A"
    graph.spec.types["A"] = "Custom Source"
    graph.spec.acl["cara"] = {*graph.spec.acl.get("cara", set()), "A"}
    assert graph.spec.limits == {}
    assert "group:Gsync" in ids_of(expand(graph, "cara", ["user:cara"]))

    graph.spec.gate_out["cara"] = {"A"}
    assert "group:Gsync" not in ids_of(expand(graph, "cara", ["user:cara"]))
    assert expand(graph, "cara", ["group:Gsync"]).status_code == 404
    assert search(graph, "cara", "layoffs").json()["nodes"] == []
    assert revalidate(graph, "cara", ["group:Gsync"]).json()["visible"] == []
    graph.spec.types["A"] = "Slack"     # without a door and without a limit a group is still the caller's own
    assert "group:Gsync" in ids_of(expand(graph, "cara", ["user:cara"]))


def test_an_unknown_edge_type_is_400_and_a_leaked_permission_edge_is_removed() -> None:
    # The store emits a permission edge (see persona). Asking for it is a 400; leaving it on a read drops it.
    bad = expand(world(), "ada", ["record:R2"], edgeTypes=["permission"])
    assert bad.status_code == 400 and bad.headers["cache-control"] == "private, no-store"
    ok = expand(world(), "ada", ["record:R2"])
    assert "user:ben" not in ids_of(ok) and "permission" not in edge_types(ok)


def test_access_path_is_only_the_callers_chain() -> None:
    ada = access_path(world(), "ada", "record:R1")
    assert ada.status_code == 200, ada.text
    assert ada.json()["nodes"][0]["id"] == "user:ada"
    assert ada.json()["nodes"][-1]["id"] == "record:R1"
    assert "team:T1" in {n["id"] for n in ada.json()["nodes"]}
    assert "user:sam" not in {n["id"] for n in ada.json()["nodes"]}
    assert "user:ben" not in {n["id"] for n in ada.json()["nodes"]}
    direct = access_path(world(), "ada", "record:R2")
    assert {n["id"] for n in direct.json()["nodes"]} == {"user:ada", "record:R2"}
    cara = access_path(world(), "cara", "record:R4")
    assert "group:Gsync" in {n["id"] for n in cara.json()["nodes"]} and "user:ned" not in {n["id"] for n in cara.json()["nodes"]}


def test_access_path_404s_when_the_record_or_the_source_does_not_match() -> None:
    graph = world()
    assert access_path(graph, "admin", "record:R1", role="admin").status_code == 404
    assert access_path(graph, "dana", "record:R4").status_code == 404
    assert access_path(graph, "ada", "block:main").status_code == 404
    code = client(graph, "ada").post("/api/v1/graph/access-path", json={"source": "code", "nodeId": "record:R1"})
    assert code.status_code == 404


def test_revalidate_lists_only_what_is_still_visible_and_a_failed_check_is_503() -> None:
    graph = world()
    res = revalidate(graph, "ada", ["record:R1", "record:R3", "nope"])
    assert res.status_code == 200 and res.json()["visible"] == ["record:R1"]
    graph.spec.acl["ada"].discard("R1")
    assert revalidate(graph, "ada", ["record:R1"]).json()["visible"] == []
    assert expand(graph, "ada", ["record:R1"]).status_code == 404
    graph.fail_access = RuntimeError("down")
    failed = expand(graph, "ada", ["record:R2"])
    assert failed.status_code == 503 and failed.json()["detail"] == "Graph unavailable."
    assert failed.json() != {"nodes": [], "edges": []}


def test_a_failed_app_list_fails_only_an_expand_that_draws_or_names_an_app() -> None:
    # Expanding oneself for memberships alone never uses the app list, so its outage must not fail that expand; an
    # expand that draws the caller's apps, or opens one, still fails rather than reading the outage as "no apps".
    graph = world()

    async def down(*_a: object, **_k: object) -> list[dict]:
        raise RuntimeError("down")

    graph.get_gated_apps = down
    memberships = expand(graph, "ada", ["user:ada"], edgeTypes=["memberOf"])
    assert memberships.status_code == 200, memberships.text
    assert edge_types(memberships) == {"memberOf"}
    assert expand(graph, "ada", ["user:ada"]).status_code == 503
    assert expand(graph, "ada", ["user:ada"], edgeTypes=["userAppRelation"]).status_code == 503
    assert expand(graph, "eve", ["app:A"], edgeTypes=["memberOf"]).status_code == 503


def test_a_failed_app_list_fails_only_the_checks_that_need_it() -> None:
    # The app list decides app nodes alone. When it cannot be read, a check of records still answers, and a check of an
    # app is 503: a failed read is never "no apps".
    graph = world()

    async def down(*_a: object, **_k: object) -> list[dict]:
        raise RuntimeError("down")

    graph.get_gated_apps = down
    records = revalidate(graph, "ada", ["record:R1", "record:R3"])
    assert records.status_code == 200 and records.json()["visible"] == ["record:R1"]
    app = revalidate(graph, "eve", ["app:A"])
    assert app.status_code == 503 and app.json()["detail"] == "Graph unavailable."


def test_caps_scopes_and_service_tokens() -> None:
    graph = world()
    assert expand(graph, "ada", ["record:R1"], limit=0).status_code == 422
    assert expand(graph, "ada", ["record:R1"], limit=101).status_code == 422
    assert expand(graph, "ada", ["x" * 201]).status_code == 422
    assert expand(graph, "ada", [f"record:n{i}" for i in range(21)]).status_code == 422
    assert client(graph, "ada").post("/api/v1/graph/expand", json={"source": "knowledge", "nodeIds": ["record:R1"], "cursor": "@@@"}).status_code == 400
    oauth_code = client(graph, "ada", oauth=["code:read"]).post(
        "/api/v1/graph/expand", json={"source": "knowledge", "nodeIds": ["record:R1"]})
    oauth_kb = client(graph, "ada", oauth=["kb:read"]).post(
        "/api/v1/graph/expand", json={"source": "code", "nodeIds": ["block:main"]})
    assert oauth_code.status_code == 403 and oauth_kb.status_code == 403
    service = client(graph, "ada", token_type="scoped").post(
        "/api/v1/graph/expand", json={"source": "knowledge", "nodeIds": ["record:R1"]})
    assert service.status_code == 403


def test_two_expands_agree_and_a_page_walk_covers_a_wide_record() -> None:
    graph = world()
    one, two = expand(graph, "ada", ["record:Nroot"], limit=100), expand(graph, "ada", ["record:Nroot"], limit=100)
    assert ids_of(one) == ids_of(two)
    assert one.json()["page"]["truncated"] is True
    cursor, seen = one.json()["page"]["nextCursor"], ids_of(one)
    while cursor:
        page = expand(graph, "ada", ["record:Nroot"], limit=100, cursor=cursor)
        assert page.status_code == 200
        overlap = (ids_of(page) & seen) - {"record:Nroot"}
        assert not overlap
        seen |= ids_of(page)
        cursor = page.json()["page"].get("nextCursor")
    assert {f"record:P{i}" for i in range(130)} <= seen


def test_knowledge_and_code_ids_do_not_cross() -> None:
    res = expand(world(), "ada", ["record:R1"])
    assert all(not i.startswith("block:") for i in ids_of(res))
    code = client(world(), "ada").post("/api/v1/graph/expand", json={"source": "code", "nodeIds": ["record:R1"]})
    assert code.status_code == 404


def test_forbidden_reads_are_not_used() -> None:
    graph = world()
    assert expand(graph, "ada", ["record:R1", "team:T1", "user:ada"]).status_code == 200
    assert not any(name in graph.calls for name in FORBIDDEN_CALLS)


def test_search_returns_only_nodes_the_caller_can_see() -> None:
    graph = world()
    assert search(graph, "ada", "Ben only").json()["nodes"] == []
    assert search(graph, "ada", "Not Me").json()["nodes"] == []
    assert search(graph, "ada", "Beta").json()["nodes"] == []
    assert {n["id"] for n in search(graph, "ada", "Alpha").json()["nodes"]} == {"team:T1"}


def test_person_me_is_not_the_caller() -> None:
    graph = world()
    assert revalidate(graph, "ada", ["person:me"]).json()["visible"] == []
    assert revalidate(graph, "ada", ["user:me"]).json()["visible"] == ["user:me"]


def test_an_admins_access_path_does_not_borrow_another_team() -> None:
    spec = persona()
    spec.acl["admin"] = {"R1"}
    spec.grants.append({"principalKind": "team", "principalId": "T2", "target": "record:R1"})
    res = access_path(KWorld(spec), "admin", "record:R1", role="admin")
    assert res.status_code == 200, res.text
    ids = {n["id"] for n in res.json()["nodes"]}
    assert "team:T1" not in ids and "team:T2" not in ids
    assert "user:admin" in ids and "record:R1" in ids


def test_an_opened_node_has_its_name_a_parent_link_and_a_folder_flag(monkeypatch) -> None:
    _browse(monkeypatch, R5=NS(
        current=NS(id="R5", name="Eve notes", node_type="folder"),
        breadcrumbs=[NS(id="A", name="App connector", node_type="app"), NS(id="GB", name="Shared", node_type="recordGroup")],
        rows=[NS(id="RA", name="plain file", node_type="record"), NS(id="R6", name="hidden-r6", node_type="folder")],
    ))
    res = expand(world(), "eve", ["record:R5"])
    assert res.status_code == 200, res.text
    nodes = {n["id"]: n for n in res.json()["nodes"]}
    assert nodes["record:R5"]["label"] == "Eve notes" and nodes["record:R5"]["properties"]["isFolder"] is True
    assert nodes["record:RA"]["properties"]["isFolder"] is False
    assert {(e["from"], e["to"]) for e in res.json()["edges"]} >= {("record_group:GB", "record:R5"), ("record:R5", "record:RA")}
    assert "record:R6" not in nodes and "hidden-r6" not in dumped(res)


def test_a_node_reached_by_an_edge_is_named_from_what_the_caller_may_read() -> None:
    res = expand(world(), "ada", ["record_group:Gfolder"])
    assert next(n for n in res.json()["nodes"] if n["id"] == "record:S")["label"] == "Stub"


def test_search_finds_what_the_browse_listing_finds_by_name(monkeypatch) -> None:
    seen = _browse(monkeypatch, **{"*": NS(rows=[NS(id="RA", name="alpha-shared", node_type="folder"),
                                                  NS(id="R6", name="alpha-hidden", node_type="record")])})
    res = search(world(), "eve", "alpha")
    assert res.status_code == 200, res.text
    assert seen[-1]["name_filter"] == "alpha"
    assert [n["id"] for n in res.json()["nodes"]] == ["record:RA"]
    assert res.json()["nodes"][0]["properties"]["isFolder"] is True


def test_access_path_without_a_share_list_names_both_ends_and_the_callers_own_role() -> None:
    spec = persona()
    spec.roles_on[("eve", "R5")] = "OWNER"
    spec.acl["admin"] = {"R2"}
    graph = KWorld(spec)
    own = access_path(graph, "eve", "record:R5")
    assert own.status_code == 200, own.text
    assert [n["label"] for n in own.json()["nodes"]] == ["Eve", "Eve row"]
    assert [e["type"] for e in own.json()["edges"]] == ["owner"]
    spec.roles_on[("eve", "R5")] = "READER"
    # No grant of eve's is found, so no way in is drawn; the same for an admin.
    assert access_path(graph, "eve", "record:R5").json()["edges"] == []
    admin = access_path(graph, "admin", "record:R2", role="admin")
    assert admin.json()["edges"] == []
    assert not any(name in graph.calls for name in FORBIDDEN_CALLS)


def test_expand_follows_direction() -> None:
    graph = world()
    out = expand(graph, "ada", ["record:Nroot"], direction="outbound", limit=100)
    assert "record:P0" in ids_of(out)
    assert "record:P0" not in ids_of(expand(graph, "ada", ["record:Nroot"], direction="inbound", limit=100))
    assert "record:Nroot" in ids_of(expand(graph, "ada", ["record:P0"], direction="inbound"))
    assert "record:Nroot" not in ids_of(expand(graph, "ada", ["record:P0"], direction="outbound"))


def test_path_for_the_knowledge_graph_is_a_clear_400() -> None:
    res = client(world(), "ada").post("/api/v1/graph/path", json={"source": "knowledge", "fromId": "record:R1", "toId": "record:R2"})
    assert res.status_code == 400 and "knowledge graph" in res.json()["detail"]


def test_a_failed_caller_lookup_is_503_and_not_an_empty_picture() -> None:
    graph = world()

    async def broken(user_id: str, **k: object) -> dict | None:
        assert k.get("raise_on_error") is True
        raise RuntimeError("store down")

    graph.get_user_by_user_id = broken
    assert expand(graph, "ada", ["record:R1"]).status_code == 503


def test_teams_past_the_first_page_are_still_visible() -> None:
    graph = world()
    every = [{"id": f"P{i}", "name": f"P{i}", "members": []} for i in range(201)]

    async def paged(user_key: str, *a: object, page: int = 1, limit: int = 100, **k: object) -> tuple[list[dict], int]:
        return every[(page - 1) * limit:page * limit], len(every)

    graph.get_user_teams = paged
    res = client(graph, "admin", role="admin").post(
        "/api/v1/graph/revalidate", json={"source": "knowledge", "nodeIds": ["team:P200"]})
    assert res.json()["visible"] == ["team:P200"]


def labelled() -> KWorld:
    """Ada's R1 carries every kind of label; Ben's R3 carries ones she must never see."""
    spec = persona()
    spec.taxonomy = {"C1": ("category", "Finance"), "S1": ("subcategory", "Payroll"), "S2": ("subcategory", "SecretPay"),
                     "L1": ("language", "English"), "D1": ("department", "Engineering")}
    for ident, record in (("C1", "R1"), ("S1", "R1"), ("L1", "R1"), ("D1", "R1"), ("S2", "R3")):
        spec.edges.append({"fromKind": "record", "fromId": record, "toKind": spec.taxonomy[ident][0], "toId": ident,
                           "type": "belongsTo" + {"C1": "Category", "S1": "Category", "S2": "Category",
                                                  "L1": "Language", "D1": "Department"}[ident]})
    for child in ("S1", "S2"):
        spec.edges.append({"fromKind": "subcategory", "fromId": child, "toKind": "category", "toId": "C1",
                           "type": "interCategoryRelations"})
    return KWorld(spec)


def labels_of(res) -> dict[str, str]:
    return {n["id"]: n["label"] for n in res.json()["nodes"]}


def test_a_record_shows_its_category_subcategory_topic_language_and_department_by_name() -> None:
    res = expand(labelled(), "ada", ["record:R1"])
    found = labels_of(res)
    assert {k: found.get(k) for k in ("topic:P1", "category:C1", "subcategory:S1", "language:L1", "department:D1")} == {
        "topic:P1": "Planning", "category:C1": "Finance", "subcategory:S1": "Payroll", "language:L1": "English",
        "department:D1": "Engineering"}
    assert "SecretPay" not in dumped(res)


def test_an_opened_category_lists_readable_records_and_only_subcategories_with_one() -> None:
    res = expand(labelled(), "ada", ["category:C1"])
    assert res.status_code == 200, res.text
    assert {"category:C1", "record:R1", "subcategory:S1"} <= ids_of(res)
    assert labels_of(res)["subcategory:S1"] == "Payroll"
    assert "subcategory:S2" not in ids_of(res) and "record:R3" not in ids_of(res) and "SecretPay" not in dumped(res)
    assert expand(labelled(), "ada", ["subcategory:S2"]).status_code == 404
    assert expand(labelled(), "dana", ["category:C1"]).status_code == 404


def test_a_node_reached_from_a_record_stays_on_revalidate() -> None:
    res = revalidate(labelled(), "ada", ["topic:P1", "department:D1", "user:sam", "named_entity:E1", "topic:P3"])
    assert res.json()["visible"] == ["topic:P1", "department:D1", "user:sam", "named_entity:E1"]


def test_an_opened_person_lists_only_the_records_the_caller_can_read() -> None:
    graph = labelled()
    graph.spec.edges.append({"fromKind": "record", "fromId": "R3", "toKind": "user", "toId": "sam", "type": "ASSIGNED_TO"})
    res = expand(graph, "ada", ["user:sam"])
    assert "record:R1" in ids_of(res) and "record:R3" not in ids_of(res)


def test_search_finds_a_category_and_a_group_of_the_callers() -> None:
    assert [n["id"] for n in search(labelled(), "ada", "Finance").json()["nodes"]] == ["category:C1"]
    assert search(labelled(), "ada", "SecretPay").json()["nodes"] == []
    assert [n["id"] for n in search(labelled(), "cara", "layoffs").json()["nodes"]] == ["group:Gsync"]
    assert search(labelled(), "dana", "layoffs").json()["nodes"] == []


def test_access_path_follows_what_the_record_inherits_from() -> None:
    spec = persona()
    spec.acl["ada"].add("R5")
    spec.grants += [{"principalKind": "record_group", "principalId": "G1", "target": "record:R5", "via": "inherit"},
                    {"principalKind": "team", "principalId": "T1", "target": "record_group:G1"}]
    res = access_path(KWorld(spec), "ada", "record:R5").json()
    assert [n["id"] for n in res["nodes"]] == ["user:ada", "team:T1", "record_group:G1", "record:R5"]
    assert [e["type"] for e in res["edges"]] == ["memberOf", "grant", "inherit"]


def test_the_knowledge_graph_is_refused_while_labs_has_it_off(monkeypatch) -> None:
    async def off(*a: object, **k: object) -> bool:
        return False

    monkeypatch.setattr(routes, "is_knowledge_graph_view_enabled", off)
    graph = world()
    for res in (expand(graph, "ada", ["record:R1"]), search(graph, "ada", "Alpha"),
                revalidate(graph, "ada", ["record:R1"]), access_path(graph, "ada", "record:R1")):
        assert res.status_code == 403 and res.json()["detail"] == routes.GRAPH_OFF
