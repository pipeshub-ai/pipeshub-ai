"""One hop of the knowledge graph, for nodes the policy has already admitted.

Labels of a named entity are spellings on records the caller can read. Stored
names and aliases are not copied onto the node. Team members come from
``get_user_teams``, never from an unscoped member list.
"""
from __future__ import annotations

import hashlib
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.config.constants.service import OAuthScopes

from ..models import Candidates, GraphEdge, GraphNode
from ..policy_knowledge import KNOWLEDGE_EDGE_TYPES, parse_knowledge_id

if TYPE_CHECKING:
    from app.agents.actions.code_graph.ops import RecordAccess
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from ..models import ExpandQuery, ResolveRequest
    from ..policy_knowledge import KnowledgeVisibilityPolicy

_MEMBERSHIP = "memberOf"
_DEFAULT_SKIP = frozenset({_MEMBERSHIP})


def _edge_id(src: str, dst: str, kind: str) -> str:
    return "e:" + hashlib.sha1(f"{src}|{dst}|{kind}".encode()).hexdigest()[:12]


def _nid(kind: str, key: str) -> str:
    return f"{kind}:{key}"


class KnowledgeSource:
    scope = OAuthScopes.KB_READ.value

    def __init__(self, graph_provider: IGraphDBProvider, org_id: str, user_id: str) -> None:
        self._graph = graph_provider
        self._org_id = org_id
        self._user_id = user_id

    async def expand(self, q: ExpandQuery, access: RecordAccess) -> Candidates:
        del access  # the policy admits anchors; this read does not decide
        policy_edges = set(q.edge_types) if q.edge_types else KNOWLEDGE_EDGE_TYPES - _DEFAULT_SKIP
        # Expanding the caller or a team they can see is how membership is asked for.
        if any(parse_knowledge_id(a) and parse_knowledge_id(a)[0] in {"user", "person", "team", "group", "role"}
               for a in q.anchors):
            policy_edges = set(policy_edges) | {_MEMBERSHIP}

        key = await self._user_key()
        caller_anchor = self._caller_anchor(q.anchors, key)
        raw = await self._graph.knowledge_view_edges(org_id=self._org_id, anchors=q.anchors)
        teams, _total = await self._graph.get_user_teams(
            key, org_id=self._org_id, is_org_admin=await self._admin(q), include_service_accounts=False, limit=500,
        )
        rows = list(raw)
        rows.extend(self._membership_rows(q.anchors, key, teams))

        nodes: dict[str, GraphNode] = {}
        edges: dict[str, GraphEdge] = {}
        for anchor in q.anchors:
            parsed = parse_knowledge_id(anchor)
            if parsed:
                nodes.setdefault(anchor, await self._node(parsed[0], parsed[1], rows, key))
        ordered = []
        for row in rows:
            if row["type"] not in policy_edges and row["type"] != _MEMBERSHIP:
                continue
            if row["type"] == _MEMBERSHIP and _MEMBERSHIP not in policy_edges:
                continue
            if row["type"] not in KNOWLEDGE_EDGE_TYPES and row["type"] != _MEMBERSHIP:
                continue
            src, dst = _nid(row["fromKind"], row["fromId"]), _nid(row["toKind"], row["toId"])
            if caller_anchor and src == _nid("user", key):
                src = caller_anchor
            if caller_anchor and dst == _nid("user", key):
                dst = caller_anchor
            anchors = set(q.anchors)
            if caller_anchor:
                anchors.add(_nid("user", key))
            if src not in anchors and dst not in anchors:
                continue
            # Another person's membership of a synced group is not a hop.
            if row["type"] == _MEMBERSHIP and row["toKind"] in {"group", "role"} and row["fromId"] != key:
                continue
            eid = _edge_id(src, dst, row["type"])
            if eid in edges:
                continue
            edges[eid] = GraphEdge(id=eid, from_=src, to=dst, type=row["type"])
            ordered.append(edges[eid])
            for kind, ident, nid in ((row["fromKind"], row["fromId"], src), (row["toKind"], row["toId"], dst)):
                nodes.setdefault(nid, await self._node(kind, ident, rows, key))

        ordered.sort(key=lambda e: (e.type, e.from_, e.to, e.id))
        truncated = len(ordered) > q.rows
        return Candidates(
            nodes=list(nodes.values()), edges=ordered[:q.rows] if q.rows else ordered,
            anchors=list(q.anchors), truncated=truncated, graph_status="ready",
        )

    def _caller_anchor(self, anchors: list[str], key: str) -> str | None:
        """The anchor that is this caller, including ``user:me`` and the account id."""
        aliases = {key, self._user_id, "me"}
        for anchor in anchors:
            parsed = parse_knowledge_id(anchor)
            if parsed and parsed[0] == "user" and parsed[1] in aliases:
                return anchor
        return None

    def _membership_rows(self, anchors: list[str], key: str, teams: list[dict]) -> list[dict]:
        anchor_set = set(anchors)
        rows: list[dict] = []
        caller = self._caller_anchor(anchors, key) or _nid("user", key)
        for team in teams:
            tid = team["id"]
            team_nid = _nid("team", tid)
            if caller in anchor_set or _nid("user", key) in anchor_set or team_nid in anchor_set:
                parsed = parse_knowledge_id(caller)
                rows.append({"fromKind": "user", "fromId": parsed[1] if parsed else key, "toKind": "team", "toId": tid, "type": _MEMBERSHIP})
            if team_nid in anchor_set:
                for member in team.get("members") or []:
                    mid = member.get("id")
                    if mid and mid != key:
                        rows.append({"fromKind": "user", "fromId": mid, "toKind": "team", "toId": tid, "type": _MEMBERSHIP})
        return rows

    async def _admin(self, q: ExpandQuery) -> bool:
        del q
        return bool(getattr(self, "_is_admin", False))

    async def _user_key(self) -> str:
        user = await self._graph.get_user_by_user_id(user_id=self._user_id, org_id=self._org_id)
        return str((user or {}).get("_key") or "")

    async def _node(self, kind: str, ident: str, rows: list[dict], key: str) -> GraphNode:
        props: dict[str, Any] = {}
        label = ident
        if kind == "named_entity":
            spellings: Counter[str] = Counter()
            readable = await self._readable_records()
            for row in rows:
                if row.get("toKind") == "named_entity" and row.get("toId") == ident and row.get("fromId") in readable:
                    for name in row.get("extractedNames") or []:
                        if isinstance(name, str) and name.strip():
                            spellings[name.strip()] += 1
            if spellings:
                label = spellings.most_common(1)[0][0]
            count = len({row.get("fromId") for row in rows
                         if row.get("toId") == ident and row.get("type") == "mentionsEntity" and row.get("fromId") in readable})
            ent = await self._entity(ident)
            props["recordCount"] = count
            props["recordCountAtLeast"] = bool(ent.get("capped"))
        elif kind in {"user", "person"}:
            who = self._user_id if kind == "user" and ident in {key, self._user_id, "me"} else ident
            user = await self._graph.get_user_by_user_id(user_id=who, org_id=self._org_id)
            if user:
                label = user.get("fullName") or ident
                if user.get("email"):
                    props["email"] = user["email"]
        elif kind == "team":
            teams, _n = await self._graph.get_user_teams(
                key, org_id=self._org_id, is_org_admin=self._is_admin, include_service_accounts=False, limit=500,
            )
            match = next((t for t in teams if t["id"] == ident), None)
            if match:
                label = match.get("name") or ident
        return GraphNode(id=_nid(kind, ident), kind=kind, label=label, recordId=ident if kind == "record" else None,
                         properties=props or None)

    async def _readable_records(self) -> set[str]:
        key = await self._user_key()
        # The records this caller can read, asked as the ids the edges name.
        rows = await self._graph.knowledge_view_edges(org_id=self._org_id, anchors=None)
        ids = sorted({row["fromId"] for row in rows if row.get("fromKind") == "record"})
        if not ids:
            return set()
        access = await self._graph.check_access(key, self._org_id, node_ids=ids)
        return set(access.node_ids)

    async def _entity(self, ident: str) -> dict:
        catalog = await self._graph.knowledge_catalog(org_id=self._org_id)
        for row in catalog:
            if row.get("kind") == "named_entity" and row.get("id") == ident:
                return row
        return {}

    async def resolve(self, req: ResolveRequest, connector_id: str, group_id: str, access: RecordAccess) -> str | None:
        del connector_id, group_id, access
        if req.virtualRecordId:
            key = await self._user_key()
            found = await self._graph.check_access(key, self._org_id, virtual_record_ids=[req.virtualRecordId])
            rid = found.records_by_vrid.get(req.virtualRecordId)
            return _nid("record", rid) if rid else None
        if req.recordId:
            return _nid("record", req.recordId)
        return None

    async def path(self, req: object, access: RecordAccess) -> tuple[None, bool, bool]:
        del req, access
        return None, False, False

    async def access_path(self, node_id: str) -> dict:
        key = await self._user_key()
        grants = await self._graph.knowledge_grants(org_id=self._org_id, target=node_id)
        # The chain is the caller's own membership, never every team an admin can list.
        teams, _n = await self._graph.get_user_teams(
            key, org_id=self._org_id, is_org_admin=False, include_service_accounts=False, limit=500,
        )
        mine = {t["id"] for t in teams}
        edges_raw = await self._graph.knowledge_view_edges(org_id=self._org_id, anchors=None)
        my_groups = {e["toId"] for e in edges_raw
                     if e["type"] == _MEMBERSHIP and e["fromId"] == key and e["toKind"] in {"group", "role"}}
        chosen = None
        for grant in grants:
            kind, ident = grant["principalKind"], grant["principalId"]
            if (kind == "user" and ident == key) or (kind == "team" and ident in mine) or (
                kind in {"group", "role"} and ident in my_groups
            ) or (kind == "record_group" and ident):
                # A record group step is kept only when the caller reaches that group.
                if kind == "record_group":
                    group_id = f"record_group:{ident}"
                    if not any(g["target"] == group_id and (
                        (g["principalKind"] == "user" and g["principalId"] == key)
                        or (g["principalKind"] == "team" and g["principalId"] in mine)
                    ) for g in await self._graph.knowledge_grants(org_id=self._org_id, target=group_id)):
                        continue
                chosen = grant
                break
        nodes = [GraphNode(id=_nid("user", key), kind="user", label=key)]
        edges: list[GraphEdge] = []
        if chosen and not (chosen["principalKind"] == "user" and chosen["principalId"] == key):
            principal = _nid(chosen["principalKind"], chosen["principalId"])
            nodes.append(GraphNode(id=principal, kind=chosen["principalKind"], label=chosen["principalId"]))
            edges.append(GraphEdge(id=_edge_id(nodes[0].id, principal, _MEMBERSHIP), from_=nodes[0].id, to=principal,
                                   type=_MEMBERSHIP if chosen["principalKind"] != "record_group" else "grant"))
            if chosen["principalKind"] == "record_group":
                # The team that reaches the group, when that is why the group is on the chain.
                via = next((g for g in await self._graph.knowledge_grants(org_id=self._org_id, target=principal)
                            if g["principalKind"] == "team" and g["principalId"] in mine), None)
                if via:
                    team = _nid("team", via["principalId"])
                    nodes.insert(1, GraphNode(id=team, kind="team", label=via["principalId"]))
                    edges = [GraphEdge(id=_edge_id(nodes[0].id, team, _MEMBERSHIP), from_=nodes[0].id, to=team,
                                       type=_MEMBERSHIP),
                             GraphEdge(id=_edge_id(team, principal, "grant"), from_=team, to=principal, type="grant")]
        nodes.append(GraphNode(id=node_id, kind=parse_knowledge_id(node_id)[0] if parse_knowledge_id(node_id) else "record",
                               label=node_id.split(":", 1)[-1]))
        if len(nodes) >= 2:
            prev = nodes[-2].id
            via_type = "inherit" if chosen and chosen.get("via") == "inherit" else "grant"
            edges.append(GraphEdge(id=_edge_id(prev, node_id, via_type), from_=prev, to=node_id, type=via_type))
        return {
            "nodes": [n.model_dump(exclude_none=True) for n in nodes],
            "edges": [e.model_dump(by_alias=True, exclude_none=True) for e in edges],
        }

    async def search(self, query: str, limit: int) -> dict:
        key = await self._user_key()
        catalog = await self._graph.knowledge_catalog(org_id=self._org_id)
        needle = query.casefold()
        readable = await self._readable_records()
        teams, _n = await self._graph.get_user_teams(
            key, org_id=self._org_id, is_org_admin=self._is_admin, include_service_accounts=False, limit=200,
        )
        own_groups = set()
        edges = await self._graph.knowledge_view_edges(org_id=self._org_id, anchors=None)
        for edge in edges:
            if edge["type"] == _MEMBERSHIP and edge["fromId"] == key and edge["toKind"] in {"group", "role"}:
                own_groups.add(edge["toId"])
        team_ids = {t["id"] for t in teams}
        member_ids = {m["id"] for t in teams for m in t.get("members") or [] if m.get("id")}
        nodes = []
        for row in catalog:
            kind, ident = row.get("kind"), row.get("id")
            label = str(row.get("label") or "")
            if not kind or not ident or needle not in label.casefold():
                continue
            if kind in {"named_entity", "topic"} and not (set(row.get("records") or []) & readable):
                continue
            elif kind in {"group", "role"} and ident not in own_groups:
                continue
            elif kind == "team" and ident not in team_ids:
                continue
            elif kind in {"record", "record_group", "app"} and ident not in readable:
                continue
            elif kind == "person" and ident not in member_ids:
                continue
            elif kind == "user" and ident not in member_ids and ident not in {key, self._user_id, "me"}:
                continue
            elif kind not in {"named_entity", "topic", "group", "role", "team", "record", "record_group", "app", "user", "person"}:
                continue
            nodes.append(GraphNode(id=_nid(kind, ident), kind=kind, label=label).model_dump(exclude_none=True))
            if len(nodes) >= limit:
                break
        return {"nodes": nodes}

    _is_admin: bool = False


def bind_admin(source: KnowledgeSource, is_admin: bool) -> KnowledgeSource:
    source._is_admin = is_admin
    return source
