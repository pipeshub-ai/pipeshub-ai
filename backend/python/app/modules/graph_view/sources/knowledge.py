"""One hop of the knowledge graph, for nodes the policy has already admitted.

Labels of a topic or named entity are spellings on records the caller can read.
Stored names and aliases are not copied onto the node. Team members come from
``get_user_teams``, never from an unscoped member list.
"""
from __future__ import annotations

import hashlib
from collections import Counter
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import FOLDER_MIME_TYPES
from app.config.constants.service import OAuthScopes
from app.exceptions.graph_db_exceptions import (
    PermissionVerificationUnavailableError,
)
from app.modules.retrieval.entity_permissions import (
    get_entity_access_context,
    search_entities_for_user,
)

from .. import knowledge_reads
from ..knowledge_reads import RELATION_CAP
from ..models import Candidates, GraphEdge, GraphNode
from ..policy_knowledge import (
    KNOWLEDGE_EDGE_TYPES,
    TAXONOMY_KINDS,
    all_teams,
    parse_knowledge_id,
)

if TYPE_CHECKING:
    from app.agents.actions.code_graph.ops import RecordAccess
    from app.agents.actions.knowledge_graph.navigator import GraphNavigator
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from ..models import ExpandQuery, ResolveRequest

_MEMBERSHIP = "memberOf"
_DEFAULT_SKIP = frozenset({_MEMBERSHIP})
# Records listed under an opened topic, entity or person when the caller asked for no page size.
_DEFAULT_ROWS = 50


def _edge_id(src: str, dst: str, kind: str) -> str:
    return "e:" + hashlib.sha1(f"{src}|{dst}|{kind}".encode()).hexdigest()[:12]


def _nid(kind: str, key: str) -> str:
    return f"{kind}:{key}"


def _kind_of(node_type: str) -> str:
    """The graph kind of a browse listing's node type."""
    return {"recordGroup": "record_group", "app": "app"}.get(node_type, "record")


class KnowledgeSource:
    scope = OAuthScopes.KB_READ.value

    def __init__(
        self, graph_provider: IGraphDBProvider, org_id: str, user_id: str, *,
        entity_store: EntityVectorStore | None = None,
    ) -> None:
        self._graph = graph_provider
        self._org_id = org_id
        self._user_id = user_id
        self._entity_store = entity_store
        self._access_context: EntityAccessContext | None = None
        self._names: dict[str, str] = {}
        self._listing_cut = False
        self._teams: list[dict] | None = None

    async def expand(self, q: ExpandQuery, access: RecordAccess) -> Candidates:
        del access  # the policy admits anchors; this read does not decide
        policy_edges = set(q.edge_types) if q.edge_types else KNOWLEDGE_EDGE_TYPES - _DEFAULT_SKIP
        # Expanding the caller or a team they can see is how membership is asked for.
        if any(parse_knowledge_id(a) and parse_knowledge_id(a)[0] in {"user", "person", "team", "group", "role"}
               for a in q.anchors):
            policy_edges = set(policy_edges) | {_MEMBERSHIP}

        key = await self._user_key()
        caller_anchor = self._caller_anchor(q.anchors, key)
        raw = await self._anchor_rows(q.anchors, key, q.rows or _DEFAULT_ROWS)
        teams = await self._team_rows(key)
        # The store returns relations in no set order; pages need one. Listing rows keep the listing's order.
        rows = sorted(raw, key=lambda r: (r["type"], r["fromKind"], str(r["fromId"]), r["toKind"], str(r["toId"])))
        relations = Counter(
            (r[f"{side}Id"], side) for r in raw if r["toKind"] == "record" for side in ("from", "to")
            if _nid("record", r[f"{side}Id"]) in q.anchors
        )
        capped = any(n >= RELATION_CAP for n in relations.values())
        rows.extend(self._membership_rows(q.anchors, key, teams))
        rows.extend(await self._group_rows(q.anchors, key, teams))
        # The app list is read only when its edges are asked for or an opened app needs its name: a failed read fails
        # the expand (an outage is not "no apps"), so it must not fail one that never uses the list.
        if "userAppRelation" in policy_edges or any(
            (p := parse_knowledge_id(a)) and p[0] == "app" for a in q.anchors
        ):
            rows.extend(await self._app_rows(q.anchors, key))
        rows.extend(await self._container_rows(q.anchors, key, q.rows or 50))

        edges: dict[str, GraphEdge] = {}
        ends_of: dict[str, tuple[str, str]] = {}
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
            if (q.direction == "outbound" and src not in anchors) or (q.direction == "inbound" and dst not in anchors):
                continue
            # Another person's membership of a synced group is not a hop.
            if row["type"] == _MEMBERSHIP and row["toKind"] in {"group", "role"} and row["fromId"] != key:
                continue
            eid = _edge_id(src, dst, row["type"])
            if eid in edges:
                continue
            edges[eid] = GraphEdge(id=eid, from_=src, to=dst, type=row["type"])
            ends_of[src] = (row["fromKind"], row["fromId"])
            ends_of[dst] = (row["toKind"], row["toId"])

        page = list(edges.values())
        truncated = bool(q.rows) and len(page) > q.rows
        if q.rows:
            page = page[:q.rows]
        # Only the endpoints that are returned are read, each once.
        wanted_nodes = {a: parsed for a in q.anchors if (parsed := parse_knowledge_id(a))}
        for edge in page:
            for nid in (edge.from_, edge.to):
                wanted_nodes.setdefault(nid, ends_of[nid])
        # One check names every record and group that arrived without a label (only what the caller may read).
        wanted = sorted({i for k, i in wanted_nodes.values() if k in {"record", "record_group"}})
        self._names = dict((await self._graph.check_access(key, self._org_id, node_ids=wanted)).names) if wanted else {}
        nodes = [await self._node(kind, ident, rows, key) for kind, ident in wanted_nodes.values()]
        return Candidates(
            nodes=nodes, edges=page, anchors=list(q.anchors), truncated=truncated,
            incomplete=capped or self._listing_cut, graph_status="ready",
        )

    async def _anchor_rows(self, anchors: list[str], key: str, limit: int) -> list[dict]:
        """The hops each opened record, topic, entity or person has in the store."""
        parsed = [p for a in anchors if (p := parse_knowledge_id(a))]
        record_ids = [ident for kind, ident in parsed if kind == "record"]
        rows = await knowledge_reads.record_rows(self._graph, self._org_id, record_ids) if record_ids else []
        for kind, ident in parsed:
            if kind in TAXONOMY_KINDS:
                context = await self._context()
                found, more = await knowledge_reads.entity_rows(self._graph, context, self._org_id, kind, ident, limit)
                rows.extend(found)
                rows.extend(await knowledge_reads.hierarchy_rows(self._graph, context, kind, ident))
            elif kind == "user" and ident not in {key, self._user_id, "me"}:
                found, more = await knowledge_reads.person_rows(
                    self._graph, await self._context(), self._org_id, ident, limit,
                )
                rows.extend(found)
            else:
                continue
            self._listing_cut = self._listing_cut or more
        return rows

    async def _context(self) -> EntityAccessContext:
        if self._access_context is None:
            self._access_context = await get_entity_access_context(
                self._graph, org_id=self._org_id, user_id=self._user_id,
            )
            self._listing_cut = self._listing_cut or self._access_context.leaves_out
        return self._access_context

    async def _memberships(self, key: str, teams: list[dict]) -> dict[tuple[str, str], str]:
        return await knowledge_reads.memberships(self._graph, key, self._org_id, {t["id"] for t in teams})

    async def _group_rows(self, anchors: list[str], key: str, teams: list[dict]) -> list[dict]:
        """The caller's own synced groups and roles, when they or one of those is opened."""
        caller = self._caller_anchor(anchors, key)
        opened = {a for a in anchors if (p := parse_knowledge_id(a)) and p[0] in {"group", "role"}}
        if not caller and not opened:
            return []
        return [
            {"fromKind": "user", "fromId": key, "toKind": kind, "toId": ident, "type": _MEMBERSHIP, "label": name}
            for (kind, ident), name in (await self._memberships(key, teams)).items()
            if caller or _nid(kind, ident) in opened
        ]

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
            # An org admin can open a team without being in it; only a real member gets the membership edge.
            joined = any(member.get("id") == key for member in team.get("members") or [])
            if joined and (caller in anchor_set or _nid("user", key) in anchor_set or team_nid in anchor_set):
                parsed = parse_knowledge_id(caller)
                rows.append({"fromKind": "user", "fromId": parsed[1] if parsed else key, "toKind": "team", "toId": tid, "type": _MEMBERSHIP})
            if team_nid in anchor_set:
                for member in team.get("members") or []:
                    mid = member.get("id")
                    if mid and mid != key:
                        rows.append({
                            "fromKind": "user", "fromId": mid, "toKind": "team", "toId": tid, "type": _MEMBERSHIP,
                            "userName": member.get("userName") or member.get("fullName") or "",
                        })
        return rows

    async def _app_rows(self, anchors: list[str], key: str) -> list[dict]:
        """The caller's own apps, the same set All records lists. Not another person's grants."""
        caller = self._caller_anchor(anchors, key)
        # An app opened on its own still shows how the caller reaches it, but only the caller's own link to it.
        opened_apps = {p[1] for a in anchors if (p := parse_knowledge_id(a)) and p[0] == "app"}
        if caller is None and _nid("user", key) not in set(anchors) and not opened_apps:
            return []
        getter = getattr(self._graph, "get_gated_apps", None)
        if getter is None:
            return []
        apps = await getter(key, self._org_id)
        parsed = parse_knowledge_id(caller) if caller else None
        from_id = parsed[1] if parsed else key
        rows: list[dict] = []
        for app in apps or []:
            if isinstance(app, str):
                ident, label = app, app
            elif isinstance(app, dict):
                ident = str(app.get("id") or app.get("_key") or "")
                label = str(app.get("name") or app.get("connectorName") or ident)
            else:
                continue
            if not ident:
                continue
            if caller is None and _nid("user", key) not in set(anchors) and ident not in opened_apps:
                continue
            connector = app.get("type") or app.get("appGroup") or app.get("connectorName") if isinstance(app, dict) else None
            rows.append({
                "fromKind": "user", "fromId": from_id, "toKind": "app", "toId": ident,
                "type": "userAppRelation", "label": label,
                "subType": str(connector) if connector else None,
            })
        return rows

    async def _container_rows(self, anchors: list[str], key: str, limit: int) -> list[dict]:
        """What the browse listing says about an opened node: its own name and parent, and what is filed directly in it.

        A listing that fails raises: an unread folder must not look empty.
        """
        per_anchor: list[list[dict]] = []
        for anchor in anchors:
            parsed = parse_knowledge_id(anchor)
            if not parsed or parsed[0] not in {"app", "record_group", "record"}:
                continue
            view = await self._navigator(key).navigate(node_id=parsed[1], limit=limit)
            pagination = getattr(view, "pagination", None)
            if pagination is not None and pagination.has_next and pagination.limit < limit:
                self._listing_cut = True  # the listing gave less than asked: its own page cap
            rows: list[dict] = []
            per_anchor.append(rows)
            current = getattr(view, "current", None)
            if current is not None and parsed[0] != "app":
                # "self" is never drawn: it only carries the node's own name and whether it is a folder.
                rows.append({"fromKind": parsed[0], "fromId": parsed[1], "toKind": parsed[0], "toId": parsed[1],
                             "type": "self", "label": current.name, "folder": current.node_type == "folder",
                             "subType": getattr(current, "sub_type", None)})
            crumbs = getattr(view, "breadcrumbs", None) or []
            if crumbs:
                rows.append({"fromKind": _kind_of(crumbs[-1].node_type), "fromId": crumbs[-1].id,
                             "toKind": parsed[0], "toId": parsed[1], "type": "PARENT_CHILD",
                             "fromSubType": getattr(crumbs[-1], "sub_type", None)})
            rows.extend({"fromKind": parsed[0], "fromId": parsed[1], "toKind": _kind_of(child.node_type),
                         "toId": child.id, "type": "PARENT_CHILD", "label": child.name,
                         "folder": child.node_type == "folder", "subType": getattr(child, "sub_type", None)}
                        for child in view.rows)
        # Taken in turn, so reading further down one listing does not move the rows already paged.
        return [row for batch in zip_longest(*per_anchor) for row in batch if row is not None]

    def _navigator(self, key: str) -> GraphNavigator:
        from app.agents.actions.knowledge_graph.navigator import GraphNavigator

        return GraphNavigator(graph_provider=self._graph, user_id=self._user_id, user_key=key, org_id=self._org_id)

    async def _own_app_name(self, key: str, ident: str) -> str | None:
        """The instance name of one of the caller's own apps (the set All records lists), or None."""
        getter = getattr(self._graph, "get_gated_apps", None)
        if getter is None:
            return None
        for app in await getter(key, self._org_id) or []:
            if isinstance(app, dict) and str(app.get("id") or app.get("_key") or "") == ident:
                name = str(app.get("name") or app.get("connectorName") or "")
                return name if name and name != ident else None
        return None

    async def _team_rows(self, key: str) -> list[dict]:
        if self._teams is None:
            self._teams = await all_teams(self._graph, key, self._org_id, is_org_admin=self._is_admin)
        return self._teams

    async def _user_key(self) -> str:
        user = await self._graph.get_user_by_user_id(user_id=self._user_id, org_id=self._org_id, raise_on_error=True)
        return str((user or {}).get("_key") or "")

    async def _node(self, kind: str, ident: str, rows: list[dict], key: str) -> GraphNode:
        props: dict[str, Any] = {}
        label = ident
        if kind == "named_entity":
            spellings: Counter[str] = Counter(
                name.strip()
                for row in rows if row.get("toKind") == kind and row.get("toId") == ident
                for name in row.get("extractedNames") or [] if isinstance(name, str) and name.strip()
            )
            if spellings:
                label = spellings.most_common(1)[0][0]
        elif kind in TAXONOMY_KINDS or kind in {"group", "role"}:
            label = str(next((row[field] for field, side in (("label", "to"), ("fromLabel", "from"))
                              for row in rows if row.get(field) and row.get(f"{side}Kind") == kind
                              and row.get(f"{side}Id") == ident), ident))
        elif kind in {"user", "person"}:
            carried = next((row["userName"] for side in ("from", "to") for row in rows
                            if row.get(f"{side}Kind") in {"user", "person"} and row.get(f"{side}Id") == ident
                            and row.get("userName")), None)
            who = self._user_id if kind == "user" and ident in {key, self._user_id, "me"} else ident
            user = await self._graph.get_user_by_user_id(user_id=who, org_id=self._org_id)
            if user is None and who != ident:
                user = await self._graph.get_user_by_user_id(user_id=ident, org_id=self._org_id)
            if carried:
                label = str(carried)
            elif user and user.get("fullName"):
                label = user.get("fullName")
            if user and user.get("email"):
                props["email"] = user["email"]
        elif kind == "app":
            carried = next((row.get("label") for row in rows
                            if row.get("toKind") == "app" and row.get("toId") == ident and row.get("label")), None)
            if carried and carried != ident:
                label = str(carried)
            else:
                # An app opened on its own has no user row to carry its name: ask for the caller's own apps.
                name = await self._own_app_name(key, ident)
                if name:
                    label = name
        elif kind in {"record", "record_group"}:
            carried = next((row.get("label") for row in rows
                            if row.get("toKind") == kind and row.get("toId") == ident and row.get("label")), None)
            label = str(carried or self._names.get(ident) or ident)
            described = [row for row in rows if row.get("toKind") == kind and row.get("toId") == ident and "folder" in row]
            if kind == "record" and described:
                props["isFolder"] = any(row["folder"] for row in described)
        elif kind == "team":
            match = next((t for t in await self._team_rows(key) if t["id"] == ident), None)
            if match:
                label = match.get("name") or ident
        if kind in {"record", "record_group", "app"}:
            # What the thing is in its own system (a Confluence space, a ticket, a web page), when the listing said.
            sub = next((str(row[field]) for field, side in (("subType", "to"), ("fromSubType", "from"))
                        for row in rows if row.get(field) and row.get(f"{side}Kind") == kind and row.get(f"{side}Id") == ident), None)
            if sub:
                props["subType"] = sub
        return GraphNode(id=_nid(kind, ident), kind=kind, label=label, recordId=ident if kind == "record" else None,
                         properties=props or None)

    async def resolve(self, req: ResolveRequest, connector_id: str, group_id: str, access: RecordAccess) -> str | None:
        del connector_id, group_id, access
        if req.virtualRecordId:
            key = await self._user_key()
            found = await self._graph.check_access(key, self._org_id, virtual_record_ids=[req.virtualRecordId])
            if req.virtualRecordId in found.undecided:
                raise PermissionVerificationUnavailableError()
            rid = found.records_by_vrid.get(req.virtualRecordId)
            return _nid("record", rid) if rid else None
        if req.recordId:
            return _nid("record", req.recordId)
        return None

    async def path(self, req: object, access: RecordAccess) -> tuple[None, bool, bool]:
        del req, access
        return None, False, False

    async def access_path(self, node_id: str) -> dict:
        """Why the caller can see a node: their own grant on it, or on what it takes permissions from."""
        key = await self._user_key()
        parsed = parse_knowledge_id(node_id)
        # The chain is the caller's own membership, never every team an admin can list.
        teams = await all_teams(self._graph, key, self._org_id, is_org_admin=False)
        own = await knowledge_reads.grantees(self._graph, key, self._org_id)
        chain = await knowledge_reads.grant_chain(self._graph, parsed[0], parsed[1], own) if parsed else None
        me = await self._graph.get_user_by_user_id(user_id=self._user_id, org_id=self._org_id)
        info = await self._graph.get_knowledge_hub_node_access(
            node_id=parsed[1], user_key=key, org_id=self._org_id, folder_mime_types=FOLDER_MIME_TYPES,
        ) if parsed and parsed[0] in {"record", "record_group", "app"} else None

        nodes = [GraphNode(id=_nid("user", key), kind="user", label=str((me or {}).get("fullName") or key))]
        edges: list[GraphEdge] = []

        def link(end: str, edge_type: str) -> None:
            start = nodes[-1].id
            edges.append(GraphEdge(id=_edge_id(start, end, edge_type), from_=start, to=end, type=edge_type))

        target = GraphNode(id=node_id, kind=parsed[0] if parsed else "record",
                           label=str((info or {}).get("name") or node_id.split(":", 1)[-1]))
        if chain:
            grantee_kind, grantee, holder = chain
            if grantee_kind in {"team", "group", "role"}:
                names = {("team", t["id"]): t.get("name") for t in teams}
                if grantee_kind != "team":
                    names = await self._memberships(key, teams)
                principal = GraphNode(id=_nid(grantee_kind, grantee), kind=grantee_kind,
                                      label=str(names.get((grantee_kind, grantee)) or grantee))
                link(principal.id, _MEMBERSHIP)
                nodes.append(principal)
            if holder != node_id:
                holder_kind, _, holder_id = holder.partition(":")
                found = await self._graph.check_access(key, self._org_id, node_ids=[holder_id])
                link(holder, "grant")
                nodes.append(GraphNode(id=holder, kind=holder_kind, label=str(found.names.get(holder_id) or holder_id)))
                link(node_id, "inherit")
            else:
                owns = grantee_kind == "user" and (info or {}).get("userRole") == "OWNER"
                link(node_id, "owner" if owns else "grant")
        elif (info or {}).get("userRole") == "OWNER":
            link(node_id, "owner")
        # With no grant found there is no link: a guess would name a way in the caller does not have.
        nodes.append(target)
        return {
            "nodes": [n.model_dump(exclude_none=True) for n in nodes],
            "edges": [e.model_dump(by_alias=True, exclude_none=True) for e in edges],
        }

    async def search(self, query: str, limit: int) -> dict:
        key = await self._user_key()
        needle = query.casefold()
        teams = await self._team_rows(key)
        nodes = [
            GraphNode(id=_nid("team", team["id"]), kind="team", label=str(team["name"])).model_dump(exclude_none=True)
            for team in teams if needle in str(team.get("name") or "").casefold()
        ]
        nodes.extend(
            GraphNode(id=_nid(kind, ident), kind=kind, label=name).model_dump(exclude_none=True)
            for (kind, ident), name in (await self._memberships(key, teams)).items() if needle in name.casefold()
        )
        # Topics, categories and named entities, from the entity index, confirmed against what the caller can read.
        if self._entity_store is not None:
            hits = await search_entities_for_user(
                self._entity_store, self._graph, await self._context(), query,
                entity_types=sorted(TAXONOMY_KINDS), top_k=limit,
            )
            nodes.extend(
                GraphNode(id=_nid(hit.entity_type, hit.entity_id), kind=hit.entity_type, label=hit.name)
                .model_dump(exclude_none=True)
                for hit in hits
            )
        # What the caller may open in the browse listing, found by name.
        # shortcut: five times the page, so hits a connected app's limit drops do not empty it; page on if one app can hide more.
        view = await self._navigator(key).navigate(name_filter=query, limit=limit * 5, everywhere=True)
        for row in view.rows:
            kind = _kind_of(row.node_type)
            props = {"isFolder": True} if row.node_type == "folder" else {}
            if getattr(row, "sub_type", None):
                props["subType"] = str(row.sub_type)
            props = props or None
            nodes.append(GraphNode(id=_nid(kind, row.id), kind=kind, label=row.name, properties=props).model_dump(exclude_none=True))
        unique = {n["id"]: n for n in nodes}  # a team or record found twice is one hit
        left_out = self._access_context is not None and self._access_context.leaves_out
        # The service cuts to the limit after the policy.
        return {"nodes": list(unique.values()), **({"incomplete": True} if left_out else {})}

    _is_admin: bool = False


def bind_admin(source: KnowledgeSource, *, is_admin: bool) -> KnowledgeSource:
    source._is_admin = is_admin
    return source
