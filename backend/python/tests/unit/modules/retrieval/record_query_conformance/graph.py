"""An in-memory graph that answers the provider calls a record query makes over
work records and content: PARENT_CHILD and ATTACHMENT edges, record links, ticket
fields, the stored content state, and the parent read. It decides nothing about access: ``WorkGraph.readable`` is what the access
check admits, enforced through ``check_access`` the way the real check is
reached (``entity_permissions.admitted_node_ids``).

The walk follows the pushed spec as the providers document it: the roots'
children and attachments (unless ``root_children`` is off) and one link hop in the
pushed direction, then the pushed containment relations into the pushed record types, one level past
the depth, at most ``max_nodes`` records. A record under both relations is one edge.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_types import CONTENT_TYPES, family_of
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
    matches_nothing,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

ORG = "org-1"


@dataclass
class Node:
    id: str
    name: str
    record_type: str = "TICKET"
    connector_id: str = "tracker"
    connector_name: str = "TRACKER"
    item_type: str | None = None
    state: str | None = "open"
    external_id: str | None = None
    iteration_ids: list[str] = field(default_factory=list)
    updated: int = 0
    # (person-role edge type, person id)
    people: list[tuple[str, str]] = field(default_factory=list)
    # Whether the node names an assignee, linked or not; None as for a record with no Ticket or pull request node.
    states_assignee: bool | None = None
    content_state: str | None = None


@dataclass
class WorkGraph:
    nodes: dict[str, Node] = field(default_factory=dict)
    children: list[tuple[str, str]] = field(default_factory=list)  # (parent, child), PARENT_CHILD
    attachments: list[tuple[str, str]] = field(default_factory=list)  # (carrier, file), ATTACHMENT
    links: list[tuple[str, str, str]] = field(default_factory=list)  # (from, to, relation), RECORD_LINK
    readable: set[str] = field(default_factory=set)
    walk_cap: int = 10_000
    calls: list[str] = field(default_factory=list)
    facts_read: list[str] = field(default_factory=list)
    # The RECORD_TYPE:EDGE_TYPE pairs each connector writes; a connector left out is not known yet.
    carriers: dict[str, frozenset[str]] = field(default_factory=dict)

    def add(self, node: Node, parent: str | None = None, *, readable: bool = True) -> Node:
        node.updated = node.updated or 1_000 + len(self.nodes)
        node.external_id = node.external_id or f"ext-{node.id}"
        self.nodes[node.id] = node
        if parent is not None:
            self.children.append((parent, node.id))
        if readable:
            self.readable.add(node.id)
        return node

    # --- the access check ---------------------------------------------------------------------------------------

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_: Any) -> dict[str, Any]:  # noqa: ANN401
        self.calls.append("grants")
        return {"grantees": frozenset({user_key}), "apps": frozenset()}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: Any, **_: Any) -> AccessCheck:  # noqa: ANN401
        self.calls.append("check")
        return AccessCheck(node_ids=frozenset(i for i in node_ids if i in self.readable),
                           node_ids_in_scope=frozenset())

    # --- the scan and the walk ----------------------------------------------------------------------------------

    def _hop(self, root: str, relations: list[str], direction: str) -> list[str]:
        out = []
        for a, b, rel in self.links:
            if rel not in relations:
                continue
            if a == root and direction in ("out", "any"):
                out.append(b)
            if b == root and direction in ("in", "any"):
                out.append(a)
        return out

    def _contained(self, relations: Any = ("PARENT_CHILD", "ATTACHMENT")) -> list[tuple[str, str]]:  # noqa: ANN401
        return list(dict.fromkeys([*(self.children if "PARENT_CHILD" in relations else []),
                                   *(self.attachments if "ATTACHMENT" in relations else [])]))

    def _walk(self, spec: dict[str, Any], cap: int) -> tuple[tuple[WalkEdge, ...], bool]:
        types = set(spec["record_types"])
        cap = min(cap, int(spec.get("max_nodes") or cap), self.walk_cap)
        edges: list[WalkEdge] = []
        frontier = set(spec["ids"])
        for level in range(int(spec["depth"]) + 1):
            step = []
            if level != 0 or spec.get("root_children", True):
                step += [(p, c) for p, c in self._contained(spec.get("containment") or ("PARENT_CHILD", "ATTACHMENT"))
                         if p in frontier]
            if level == 0:
                step += [(r, m) for r in frontier
                         for m in self._hop(r, list(spec["link_relations"]), spec.get("link_direction", "any"))]
            step = [(p, c) for p, c in step if c in self.nodes and self.nodes[c].record_type in types]
            edges += [WalkEdge(c, p, self.nodes[c].connector_id) for p, c in step]
            frontier = {c for _, c in step}
        return bounded_walk(list(spec["ids"]), edges, cap)

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.calls.append("scan")
        pushed = kw["pushdown"]
        if matches_nothing(pushed):
            return RecordCandidates()
        rows = [n for n in self.nodes.values() if n.connector_id in kw["connector_ids"]]
        walk, capped = (), False
        if "walk" in pushed:
            walk, capped = self._walk(pushed["walk"], kw["scan_cap"])
            rows = [n for n in rows if n.id in {e.id for e in walk}]
        if "record_types" in pushed:
            rows = [n for n in rows if n.record_type in pushed["record_types"]]
        for edges in pushed.get("role_missing", []):
            rows = [n for n in rows if not any(e in edges for e, _ in n.people)]
        rows.sort(key=lambda n: (-n.updated, n.id))
        return RecordCandidates([CandidateKey(n.id, n.updated) for n in rows[: kw["scan_cap"]]],
                                capped=len(rows) > kw["scan_cap"], walk=walk, walk_capped=capped)

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        self.calls.append("carriers")
        return {a: self.carriers.get(a) for a in app_ids}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        return True

    async def get_chat_author_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        return dict.fromkeys(app_ids, 2)

    async def chat_records_unmarked(self, org_id: str, app_id: str) -> bool:
        return False

    # --- the row read ---------------------------------------------------------------------------------------------

    def _parents(self, node: Node) -> list[str]:
        family = family_of(node.record_type)
        above = [(p, family_of(self.nodes[p].record_type)) for p, c in self._contained() if c == node.id and p in self.nodes]
        # A parent of no family (a mail) holds content only.
        return [p for p, of in above if of is family or (of is None and node.record_type in CONTENT_TYPES)]

    def _row(self, node: Node, *, parents: bool) -> dict[str, Any]:
        ticket = None if node.record_type not in ("TICKET", "CASE") else {
            "status": None, "type": node.item_type, "stateCategory": node.state, "iterationIds": node.iteration_ids,
        }
        row = {
            "_key": node.id, "externalRecordId": node.external_id, "recordName": node.name,
            "recordType": node.record_type, "connectorName": node.connector_name, "connectorId": node.connector_id,
            "recordGroupId": f"group-{node.connector_id}", "createdAt": node.updated, "updatedAt": node.updated,
            "contentState": node.content_state, "ticket": ticket, "project": {"stateCategory": node.state} if node.record_type == "PROJECT" else None,
            "people": [{"role": e, "id": pid, "name": pid} for e, pid in node.people], "organizations": [],
            "links": [{"id": b if a == node.id else a, "relation": rel} for a, b, rel in self.links
                      if node.id in (a, b)],
            "assigneeStated": node.states_assignee,
        }
        if parents:
            row["parentIds"] = self._parents(node)
        return row

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, pushdown: Any, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.calls.append("rows")
        admitted.check_org(org_id)
        self.facts_read += list(admitted.ids)
        parents = bool((pushdown.get("facts") or {}).get("parents"))
        return [self._row(self.nodes[i], parents=parents) for i in admitted.ids if i in self.nodes]


def context(*connector_ids: str, user: str = "asker") -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG, user_key=user, app_level_app_ids=frozenset(), record_level_app_ids=frozenset(connector_ids),
        record_group_ids=frozenset(), app_names={c: c.title() for c in connector_ids},
    )
