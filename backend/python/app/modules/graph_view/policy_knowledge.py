"""Which knowledge-graph nodes and edges a caller may see.

Records, record groups and apps go through ``check_access``, including for an
org admin. Team members follow ``get_user_teams`` (a member's own teams, or
every team in the org for an admin). A synced group shows the caller's
membership and not the other members. Share-list reads are not used.
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import EntityRelations, RecordRelations

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .models import Candidates, NodeId

RECORD_KINDS = frozenset({"record", "record_group", "app"})
TAXONOMY_KINDS = frozenset({"topic", "category", "subcategory", "language", "department", "named_entity"})
PRINCIPAL_KINDS = frozenset({"user", "person", "team", "group", "role"})

_RECORD_EDGES = frozenset(r.value for r in RecordRelations)
_PEOPLE_EDGES = frozenset(r.value for r in EntityRelations)
_TOPIC_EDGES = frozenset({
    "belongsToTopic", "belongsToCategory", "belongsToLanguage", "belongsToDepartment", "interCategoryRelations",
})
# Membership is listed so a caller's own team, group or role can be drawn.
# A permission edge (someone else's grant) is not in this set.
KNOWLEDGE_EDGE_TYPES = _RECORD_EDGES | _PEOPLE_EDGES | _TOPIC_EDGES | frozenset({
    "mentionsEntity", "memberOf", "PARENT_CHILD", "userAppRelation",
})

_BATCH = 1000
_TEAM_PAGE = 200


async def all_teams(graph: IGraphDBProvider, user_key: str, org_id: str, *, is_org_admin: bool) -> list[dict]:
    """Every team ``get_user_teams`` lists for the caller, past its first page."""
    rows: list[dict] = []
    page = 1
    while True:
        batch, total = await graph.get_user_teams(
            user_key, org_id=org_id, is_org_admin=is_org_admin, include_service_accounts=False,
            page=page, limit=_TEAM_PAGE,
        )
        rows.extend(batch or [])
        if not batch or len(rows) >= total:
            return rows
        page += 1


def node_id(kind: str, key: str) -> NodeId:
    return f"{kind}:{key}"


def parse_knowledge_id(nid: str) -> tuple[str, str] | None:
    kind, _, key = nid.partition(":")
    if kind in RECORD_KINDS | TAXONOMY_KINDS | PRINCIPAL_KINDS and key:
        return kind, key
    return None


class KnowledgeVisibilityPolicy:
    """The knowledge allow-list. ``trim`` drops anything ``visible`` does not name."""

    allowed_edge_types = KNOWLEDGE_EDGE_TYPES

    def __init__(
        self, graph_provider: IGraphDBProvider, org_id: str, user_id: str, *,
        is_org_admin: bool = False,
        outside_limit: Callable[[set[str]], Awaitable[set[str]]] | None = None,
        groups_outside: Callable[[dict[str, str]], Awaitable[set[str]]] | None = None,
    ) -> None:
        self._graph = graph_provider
        self._org_id = org_id
        self._user_id = user_id
        self._admin = is_org_admin
        self._outside_limit = outside_limit
        self._groups_outside = groups_outside
        self._user_key: str | None = None
        self._teams: list[dict] | None = None

    async def trim(self, c: Candidates) -> Candidates:
        shown = await self.visible({n.id for n in c.nodes} | set(c.anchors))
        anchors = [a for a in c.anchors if a in shown]
        start = set(anchors)
        edges = [e for e in c.edges
                 if e.type in self.allowed_edge_types and e.from_ in shown and e.to in shown
                 and (e.from_ in start or e.to in start)]
        keep = start | {end for e in edges for end in (e.from_, e.to)}
        return replace(c, anchors=anchors, edges=edges, nodes=[n for n in c.nodes if n.id in keep])

    async def visible(self, ids: Iterable[NodeId]) -> set[NodeId]:
        wanted = list(dict.fromkeys(ids))
        out: set[NodeId] = set()
        for i in range(0, len(wanted), _BATCH):
            out |= await self._visible_batch(wanted[i:i + _BATCH])
        return out

    async def user_key(self) -> str:
        if self._user_key is None:
            # A failed read raises (the route answers 503); only a user who is really absent gets the empty key.
            user = await self._graph.get_user_by_user_id(user_id=self._user_id, org_id=self._org_id, raise_on_error=True)
            self._user_key = str((user or {}).get("_key") or "")
        return self._user_key

    async def teams(self) -> list[dict]:
        if self._teams is None:
            self._teams = await all_teams(self._graph, await self.user_key(), self._org_id, is_org_admin=self._admin)
        return self._teams

    async def _own_app_ids(self) -> set[str]:
        """Apps the caller passes the same gate as All records. Not a share list."""
        getter = getattr(self._graph, "get_user_apps", None)
        if getter is None:
            return set()
        key = await self.user_key()
        if not key:
            return set()
        apps = await getter(key)
        ids: set[str] = set()
        for app in apps or []:
            if isinstance(app, str) and app:
                ids.add(app)
            elif isinstance(app, dict):
                ident = app.get("id") or app.get("_key")
                if ident:
                    ids.add(str(ident))
        return ids

    async def _visible_batch(self, ids: list[NodeId]) -> set[NodeId]:
        parsed = [(nid, p) for nid in ids if (p := parse_knowledge_id(nid))]
        key = await self.user_key()
        if not key:
            return set()
        edges = await self._graph.knowledge_view_edges(org_id=self._org_id, anchors=None)
        mentioned_from: dict[str, set[str]] = {}
        for edge in edges:
            if edge["type"] in _PEOPLE_EDGES | {"mentionsEntity"} | _TOPIC_EDGES and edge["fromKind"] == "record":
                mentioned_from.setdefault(f"{edge['toKind']}:{edge['toId']}", set()).add(edge["fromId"])
        record_ids = [pair[1] for _nid, pair in parsed if pair[0] in RECORD_KINDS]
        # A lone entity is still visible when a record the caller can read mentions it.
        asked = list(dict.fromkeys([*record_ids, *(rid for ids in mentioned_from.values() for rid in ids)]))
        access = await self._graph.check_access(key, self._org_id, node_ids=asked) if asked else None
        readable = set(access.node_ids) if access else set()
        if readable and self._outside_limit:
            readable -= await self._outside_limit(set(readable))
        if self._groups_outside:
            groups = {}
            for _nid, (kind, ident) in parsed:
                if kind == "record_group" and ident in readable:
                    group = await self._graph.get_record_group_by_id(ident)
                    groups[ident] = str((group or {}).get("connectorId") or "")
            if groups:
                readable -= await self._groups_outside(groups)

        team_rows = await self.teams()
        team_ids = {t["id"] for t in team_rows}
        own_apps = await self._own_app_ids()
        if own_apps and self._outside_limit:
            own_apps -= await self._outside_limit(set(own_apps))
        # Human members of a team the Teams page would list. Service accounts are already absent.
        co_members = {m["id"] for t in team_rows for m in t.get("members") or [] if m.get("id")}

        own_groups = {e["toId"] for e in edges
                      if e["type"] == "memberOf" and e["fromKind"] == "user" and e["fromId"] == key
                      and e["toKind"] in {"group", "role"}}

        out: set[NodeId] = set()
        for nid, (kind, ident) in parsed:
            if kind == "app" and ident in own_apps:
                out.add(nid)
            elif kind in RECORD_KINDS and ident in readable:
                out.add(nid)
            elif kind == "team" and ident in team_ids:
                out.add(nid)
            elif kind == "user" and ident in {key, self._user_id, "me"}:
                out.add(nid)
            elif kind in {"user", "person"} and (ident == key or ident in co_members or _supported(nid, mentioned_from, readable)):
                out.add(nid)
            elif kind in {"group", "role"} and ident in own_groups:
                out.add(nid)
            elif kind in TAXONOMY_KINDS and _supported(nid, mentioned_from, readable):
                out.add(nid)
        return out


def _supported(nid: str, mentioned_from: dict[str, set[str]], readable: set[str]) -> bool:
    return bool(mentioned_from.get(nid, set()) & readable)
