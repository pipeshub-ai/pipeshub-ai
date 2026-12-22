"""Which knowledge-graph nodes and edges a caller may see.

Records, record groups and apps go through ``check_access``, including for an
org admin. Team members follow ``get_user_teams`` (a member's own teams, or
every team in the org for an admin). A synced group shows the caller's
membership and not the other members. Share-list reads are not used.
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import (
    CollectionNames,
    EntityRelations,
    RecordRelations,
)
from app.modules.retrieval.entity_permissions import (
    get_entity_access_context,
    list_accessible_person_records,
    probe_permitted_entities,
)

from . import knowledge_reads

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .models import Candidates, GraphEdge, NodeId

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

# Kinds that exist for a caller only through a record they can read.
_BY_RECORD_KINDS = TAXONOMY_KINDS
_BATCH = 1000
_TEAM_PAGE = 200
_PROOF_RECORDS = 5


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
        self._access_context: EntityAccessContext | None = None
        self._memberships: dict[tuple[str, str], str] | None = None

    async def trim(self, c: Candidates) -> Candidates:
        shown = await self.visible({n.id for n in c.nodes} | set(c.anchors), linked=_linked_records(c.edges))
        anchors = [a for a in c.anchors if a in shown]
        start = set(anchors)
        edges = [e for e in c.edges
                 if e.type in self.allowed_edge_types and e.from_ in shown and e.to in shown
                 and (e.from_ in start or e.to in start)]
        keep = start | {end for e in edges for end in (e.from_, e.to)}
        return replace(c, anchors=anchors, edges=edges, nodes=[n for n in c.nodes if n.id in keep])

    async def visible(
        self, ids: Iterable[NodeId], *, linked: dict[NodeId, set[str]] | None = None,
    ) -> set[NodeId]:
        """The ids the caller may see. ``linked``: record ids a read found joined to a node, which saves looking again."""
        wanted = list(dict.fromkeys(ids))
        out: set[NodeId] = set()
        for i in range(0, len(wanted), _BATCH):
            out |= await self._visible_batch(wanted[i:i + _BATCH], linked or {})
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
        """Apps the caller passes the same gate as All records (``get_gated_apps``, for this org). Not a share list."""
        getter = getattr(self._graph, "get_gated_apps", None)
        if getter is None:
            return set()
        key = await self.user_key()
        if not key:
            return set()
        apps = await getter(key, self._org_id)
        ids: set[str] = set()
        for app in apps or []:
            if isinstance(app, str) and app:
                ids.add(app)
            elif isinstance(app, dict):
                ident = app.get("id") or app.get("_key")
                if ident:
                    ids.add(str(ident))
        return ids

    async def memberships(self) -> dict[tuple[str, str], str]:
        if self._memberships is None:
            self._memberships = await knowledge_reads.memberships(
                self._graph, await self.user_key(), self._org_id, {t["id"] for t in await self.teams()},
            )
        return self._memberships

    async def access_context(self) -> EntityAccessContext:
        if self._access_context is None:
            self._access_context = await get_entity_access_context(
                None, self._graph, org_id=self._org_id, user_id=self._user_id,
            )
        return self._access_context

    async def _within_limit(self, record_ids: set[str]) -> set[str]:
        if record_ids and self._outside_limit:
            record_ids -= await self._outside_limit(set(record_ids))
        return record_ids

    async def _visible_batch(self, ids: list[NodeId], linked: dict[NodeId, set[str]]) -> set[NodeId]:
        parsed = [(nid, p) for nid in ids if (p := parse_knowledge_id(nid))]
        key = await self.user_key()
        if not key:
            return set()
        record_ids = [pair[1] for _nid, pair in parsed if pair[0] in RECORD_KINDS]
        evidence = [rid for nid, _pair in parsed for rid in linked.get(nid, ())]
        asked = list(dict.fromkeys([*record_ids, *evidence]))
        access = await self._graph.check_access(key, self._org_id, node_ids=asked) if asked else None
        readable = await self._within_limit(set(access.node_ids) if access else set())
        if self._groups_outside:
            groups = {}
            for _nid, (kind, ident) in parsed:
                if kind == "record_group" and ident in readable:
                    group = await self._graph.get_record_group_by_id(ident)
                    groups[ident] = str((group or {}).get("connectorId") or "")
            if groups:
                readable -= await self._groups_outside(groups)

        # Each read below decides only its own kinds of node and is made only when the batch holds one: a failed read fails
        # the batch (an outage is not "none"), and must not fail one whose answer does not depend on it.
        kinds = {pair[0] for _nid, pair in parsed}
        team_rows = await self.teams() if kinds & {"team", "user", "person"} else []
        team_ids = {t["id"] for t in team_rows}
        own_apps = await self._within_limit(await self._own_app_ids()) if "app" in kinds else set()
        # Human members of a team the Teams page would list. Service accounts are already absent.
        co_members = {m["id"] for t in team_rows for m in t.get("members") or [] if m.get("id")}
        own_groups = set(await self.memberships()) if kinds & {"group", "role"} else set()

        out: set[NodeId] = set()
        unproven: list[tuple[NodeId, str, str]] = []
        for nid, (kind, ident) in parsed:
            if kind == "app":
                if ident in own_apps or ident in readable:
                    out.add(nid)
            elif kind in RECORD_KINDS:
                if ident in readable:
                    out.add(nid)
            elif kind == "team":
                if ident in team_ids:
                    out.add(nid)
            elif kind in {"group", "role"}:
                if (kind, ident) in own_groups:
                    out.add(nid)
            elif kind == "user" and ident in {key, self._user_id, "me"}:
                out.add(nid)
            elif kind in {"user", "person"} and (ident == key or ident in co_members):
                out.add(nid)
            elif linked.get(nid, set()) & readable:
                out.add(nid)
            elif kind in _BY_RECORD_KINDS or (kind in {"user", "person"} and ident != "me"):
                unproven.append((nid, kind, ident))
        return out | await self._proven(unproven)

    async def _proven(self, wanted: list[tuple[NodeId, str, str]]) -> set[NodeId]:
        """Of the topics, entities and people no read tied to a record, those with a record the caller can read."""
        if not wanted:
            return set()
        context = await self.access_context()
        entities = [(ident, kind) for _nid, kind, ident in wanted if kind in _BY_RECORD_KINDS]
        found = (await probe_permitted_entities(self._graph, context, entities)).permitted if entities else {}
        out: set[NodeId] = set()
        for nid, kind, ident in wanted:
            if kind in _BY_RECORD_KINDS:
                records = found[ident].records if ident in found else []
            else:
                coll = CollectionNames.USERS if kind == "user" else CollectionNames.PEOPLE
                page = await list_accessible_person_records(
                    self._graph, context, nodes=[(coll.value, ident)], edge_types=_PEOPLE_EDGES, limit=_PROOF_RECORDS,
                )
                records = page.records
            # shortcut: a connected app's limit is applied to the newest few records only; read more if that hides nodes.
            if await self._within_limit({str(r["_key"]) for r in records if r.get("_key")}):
                out.add(nid)
        return out


def _linked_records(edges: Iterable[GraphEdge]) -> dict[NodeId, set[str]]:
    """The records each other node is joined to by these edges."""
    linked: dict[NodeId, set[str]] = {}
    for edge in edges:
        for end, other in ((edge.from_, edge.to), (edge.to, edge.from_)):
            kind, _, ident = end.partition(":")
            if kind == "record":
                linked.setdefault(other, set()).add(ident)
    return linked
