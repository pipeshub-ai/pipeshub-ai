"""Expand and revalidate: validate, ask the policy, read through the source, shape.

Hidden and missing look the same everywhere in here, and nothing a hidden node
holds changes a response. The routes are thin; this is the only place the two
operations are defined.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import replace
from typing import TYPE_CHECKING

from .models import (
    COUNT_CAP,
    MAX_READ_ROWS,
    AccessPathRequest,
    Anchor,
    Candidates,
    ExpandQuery,
    ExpandRequest,
    ExpandResponse,
    GraphNode,
    KnowledgeSearchRequest,
    Page,
    PathRequest,
    ResolveRequest,
    RevalidateRequest,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.agents.actions.code_graph.ops import RecordAccess

    from .policy import VisibilityPolicy
    from .ports import GraphSource

# A cursor re-walks from the top, so the offset it names is bounded by the most rows a read takes.
MAX_OFFSET = MAX_READ_ROWS
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,32}")

NOT_FOUND = "No readable node matches the request."
BAD_CURSOR = "Invalid cursor."


class GraphViewError(Exception):
    """A refusal the route answers as ``status`` with ``detail``; the words never depend on hidden data."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"v1:{offset}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        if not _CURSOR.fullmatch(cursor):
            raise ValueError
        version, _, offset = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode().partition(":")
        if version != "v1" or not offset.isascii() or not offset.isdigit() or int(offset) > MAX_OFFSET:
            raise ValueError
        return int(offset)
    except (ValueError, binascii.Error):
        raise GraphViewError(400, BAD_CURSOR) from None


class GraphViewService:
    def __init__(self, sources: Mapping[str, GraphSource]) -> None:
        self._sources = sources

    def scope_for(self, source: str) -> str:
        return self._sources[source].scope

    async def expand(self, req: ExpandRequest, *, access: RecordAccess, policy: VisibilityPolicy) -> dict:
        allowed = policy.allowed_edge_types
        if set(req.edgeTypes or ()) - allowed:
            raise GraphViewError(400, f"Unknown edgeTypes. Valid: {', '.join(sorted(allowed))}")
        offset = decode_cursor(req.cursor)
        ids = list(dict.fromkeys(req.nodeIds))
        shown = await policy.visible(ids)
        anchors = [i for i in ids if i in shown]
        if not anchors:
            # Every anchor hidden, missing or malformed: one answer.
            raise GraphViewError(404, NOT_FOUND)
        q = ExpandQuery(anchors, req.direction, req.edgeTypes, req.includeTests, req.limit, offset,
                        count=req.count and offset == 0)
        return _shape(await self._read(self._sources[req.source], q, access, policy), q).model_dump(
            by_alias=True, exclude_none=True)

    async def _read(
        self, source: GraphSource, q: ExpandQuery, access: RecordAccess, policy: VisibilityPolicy,
    ) -> Candidates:
        """Enough trimmed rows to show the page and to know whether another shown edge follows it.

        A read stops at ``rows`` readable rows, so a page costs what it shows, not the hub's degree. Fewer
        edges can come out of those rows: parallel edges and an edge between two anchors merge, and the policy
        drops what a connected app's limit leaves out. So a read that stopped at its limit without one edge
        past the page is read again with a larger one (the rows read first are the same ones), up to the most a
        read takes. The page is then judged on shown edges alone, whatever lay outside the limit.
        """
        # A counted read reads on to the cap, so the count is the same whatever the page size.
        rows = max(q.offset + q.limit + 1, COUNT_CAP + 1) if q.count else q.offset + q.limit + 1
        while True:
            found = await policy.trim(await source.expand(replace(q, rows=rows), access))
            if not found.truncated or len(found.edges) > q.offset + q.limit or rows >= MAX_READ_ROWS:
                return found
            rows = min(2 * rows, MAX_READ_ROWS)

    async def resolve(
        self, req: ResolveRequest, connector_id: str, group_id: str, *, access: RecordAccess, policy: VisibilityPolicy,
    ) -> dict:
        nid = await self._sources[req.source].resolve(req, connector_id, group_id, access)
        if not nid or nid not in await policy.visible([nid]):
            raise GraphViewError(404, NOT_FOUND)
        return {"nodeId": nid}

    async def path(self, req: PathRequest, *, access: RecordAccess, policy: VisibilityPolicy) -> dict:
        """The hops from ``fromId`` to ``toId``, or, when it does not reach it, from ``toId`` to ``fromId``.

        Every node and edge passes the policy, as an expand's do; a path that loses a hop to it is no path,
        because showing the rest would show that something hidden joins them.
        """
        if req.source == "knowledge":
            raise GraphViewError(400, "Paths are not available for the knowledge graph.")
        ends = [req.fromId, req.toId]
        shown = await policy.visible(ends)
        if any(i not in shown for i in ends):
            raise GraphViewError(404, NOT_FOUND)
        found, reversed_, limited = await self._sources[req.source].path(req, access)
        if found is None:
            # ``limited``: the search stopped at its cap, so "no path" is only "none within what was searched".
            return {"found": False, "limited": limited, "nodes": [], "edges": []}
        kept = await policy.trim(found)
        if len(kept.edges) != len(found.edges):
            return {"found": False, "limited": False, "nodes": [], "edges": []}
        return {
            "found": True,
            "reversed": reversed_,
            "nodes": [n.model_dump(exclude_none=True) for n in kept.nodes],
            "edges": [e.model_dump(by_alias=True, exclude_none=True) for e in kept.edges],
        }

    async def access_path(self, req: AccessPathRequest, *, policy: VisibilityPolicy) -> dict:
        if req.nodeId not in await policy.visible([req.nodeId]):
            raise GraphViewError(404, NOT_FOUND)
        build = getattr(self._sources[req.source], "access_path", None)
        if build is None:
            raise GraphViewError(404, NOT_FOUND)
        payload = await build(req.nodeId)
        shown = await policy.visible([n["id"] for n in payload.get("nodes") or []])
        payload["nodes"] = [n for n in payload.get("nodes") or [] if n["id"] in shown]
        payload["edges"] = [e for e in payload.get("edges") or [] if e.get("from") in shown and e.get("to") in shown]
        return payload

    async def search(self, req: KnowledgeSearchRequest, *, policy: VisibilityPolicy) -> dict:
        find = getattr(self._sources[req.source], "search", None)
        if find is None:
            raise GraphViewError(404, NOT_FOUND)
        found = await find(req.query, req.limit)
        shown = await policy.visible([n["id"] for n in found.get("nodes") or []])
        # The limit counts what the caller may see, not what was found.
        nodes = [n for n in found.get("nodes") or [] if n["id"] in shown][:req.limit]
        return {"nodes": nodes, **({"incomplete": True} if found.get("incomplete") else {})}

    async def revalidate(self, req: RevalidateRequest, *, policy: VisibilityPolicy) -> dict:
        ids = list(dict.fromkeys(req.nodeIds))
        shown = await policy.visible(ids)
        return {"visible": [i for i in ids if i in shown]}


def _shape(c: Candidates, q: ExpandQuery) -> ExpandResponse:
    """The page ``q`` asks for.

    There is more when an edge follows the page. A read that stopped at the most rows a read takes can also
    say so, but never on an empty page. ``total`` counts the anchor's edges in the read, at most up to the
    first edge after the page, so it is exact only when there is no more and nothing was left unread, and is otherwise
    a lower bound that does not depend on how many rows the read took to get there.
    """
    page = c.edges[q.offset:q.offset + q.limit]
    more = len(c.edges) > q.offset + q.limit or (c.truncated and bool(page))
    counted = c.edges if q.count else c.edges[:q.offset + q.limit + 1] if more else c.edges
    totals = {a: sum(1 for e in counted if a in (e.from_, e.to)) for a in c.anchors}
    # A counted read is exact unless it stopped at its row limit or the scan budget, or a source was left out.
    floor = c.truncated or c.incomplete
    # Only a counted read is capped; an uncounted one keeps its page-bounded total, however large.
    anchors = [Anchor(id=a, total=min(t, COUNT_CAP), atLeast=floor or t > COUNT_CAP) if q.count else Anchor(id=a, total=t)
               for a, t in totals.items()]
    by_id: dict[str, GraphNode] = {n.id: n for n in c.nodes}
    next_offset = q.offset + len(page)
    ends = dict.fromkeys([*c.anchors, *(end for e in page for end in (e.from_, e.to))])
    return ExpandResponse(
        nodes=[by_id[i] for i in ends if i in by_id],
        edges=page,
        anchors=anchors,
        page=Page(truncated=more, incomplete=c.incomplete,
                  nextCursor=encode_cursor(next_offset) if more and page and next_offset <= MAX_OFFSET else None),
        graphStatus=c.graph_status,
    )
