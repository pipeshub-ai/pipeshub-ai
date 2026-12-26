"""The explorer's graph reads: call the store with bounded arguments, shape the answer, redact it.

Answers use one shape for every store: ``{"nodes": [{id, collection, label, props}], "edges": [{id, collection, from, to, props}]}``, where a
node id is ``collection/id``. Cursors are opaque to the client.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import time
from typing import TYPE_CHECKING, Any

from app.schema.node_schema_registry import get_node_schema

from .models import FIELD
from .redaction import hides_secret, redact, secret_key
from .settings import COUNT_CAP, EDGE_COUNT_CAP, READ_ON_S, READ_TIMEOUT_S, SEARCH_MAX

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .models import ExpandRequest, NodeRequest, SearchRequest

CAPTION_FIELDS = ("name", "recordName", "fullName", "displayName", "title", "groupName", "email", "connectorName", "type")


class BadCursor(ValueError):
    pass


class SecretField(ValueError):
    """A filter on a field the answers mask: repeated prefix searches would spell its value out."""


def collection_fields(collection: str) -> list[dict[str, str]]:
    """The fields a node collection declares (its JSON Schema's top-level properties), for the search field picker.

    ``id`` comes first; fields a filter could not use (nested names, secrets) are left out. A collection without a
    declared schema has only ``id`` here; the page adds the fields it has seen on loaded nodes.
    """
    props = (get_node_schema(collection) or {}).get("properties") or {}
    out = [{"name": "id", "type": "string"}]
    for name, spec in sorted(props.items()):
        if name == "id" or not re.match(FIELD, name) or secret_key(name):
            continue
        kind = spec.get("type") if isinstance(spec, dict) else None
        if isinstance(kind, list):
            kind = next((k for k in kind if k != "null"), None)
        out.append({"name": name, "type": kind if isinstance(kind, str) else "any"})
    return out


def encode_cursor(value: Any) -> str:  # noqa: ANN401
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, kind: type) -> Any:  # noqa: ANN401
    if not cursor:  # an empty cursor is the first page, like an omitted one
        return None
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, binascii.Error):
        raise BadCursor from None
    if not isinstance(value, kind) or (isinstance(value, list) and not all(isinstance(x, str) for x in value)):
        raise BadCursor
    return value


def caption(doc: dict[str, Any] | None, fallback: str) -> str:
    for f in CAPTION_FIELDS:
        v = (doc or {}).get(f)
        if isinstance(v, str) and v.strip():
            return v[:120]
    return fallback


def node_out(collection: str, node_id: str, doc: dict[str, Any] | None) -> dict[str, Any]:
    props = redact({k: v for k, v in (doc or {}).items() if k not in ("_key", "_id", "_rev")}) if doc is not None else None
    return {"id": f"{collection}/{node_id}", "collection": collection, "key": node_id,
            "label": caption(props, node_id), "props": props, "missing": doc is None}


class DataExplorerService:
    def __init__(self, graph: IGraphDBProvider, org_id: str) -> None:
        self._graph, self._org = graph, org_id

    async def schema(self) -> dict[str, Any]:
        counts = await self._graph.explorer_collection_counts(self._org, cap=COUNT_CAP)
        return {
            "nodeCollections": [{"name": k, "count": v, "capped": v >= COUNT_CAP, "fields": collection_fields(k)}
                                for k, v in sorted(counts["nodes"].items())],
            "edgeCollections": [{"name": k, "count": v, "capped": v >= COUNT_CAP} for k, v in sorted(counts["edges"].items())],
        }

    async def search(self, req: SearchRequest) -> dict[str, Any]:
        after = decode_cursor(req.cursor, str)
        f = req.filter
        if f and secret_key(f.field):
            raise SecretField(f.field)
        # A hit on a value the answer masks (a token in a description, a secret inside a JSON field) is dropped: repeated prefix
        # or contains searches would otherwise recover the hidden value one character at a time. So nothing of the answer may
        # depend on one, the cursor included: it reads on until the page is full or the hits end. Reading on that takes too
        # long ends inside the search's own time limit, never past it: a timeout would say that many masked values matched.
        async def read(limit: int) -> list[dict[str, Any]]:
            return await self._graph.explorer_find_nodes(
                self._org, req.collection, field=f.field if f else None, op=f.op if f else "eq", value=f.value if f else None,
                limit=limit, after=after)

        shown: list[dict[str, Any]] = []
        started, cut_short = time.monotonic(), False
        limit, stop_at = req.limit + 1, None
        while len(shown) <= req.limit:
            if stop_at is None:
                docs = await read(limit)
                stop_at = min(time.monotonic() + READ_ON_S, started + READ_TIMEOUT_S - 1)
            else:
                limit = SEARCH_MAX + 1
                try:
                    docs = await asyncio.wait_for(read(limit), max(0.0, stop_at - time.monotonic()))
                except TimeoutError:
                    cut_short = True
                    break
            shown += [d for d in docs if not (f and f.field != "id" and hides_secret(d.get(f.field)))]
            if len(docs) < limit:
                break
            after = str(docs[-1]["id"])
        # Cut short after hits that are shown: the next page goes on from the last of them, so none of the rest is lost.
        page, more = shown[:req.limit], len(shown) > req.limit or (cut_short and bool(shown))
        return {"nodes": [node_out(req.collection, str(d["id"]), d) for d in page], "edges": [],
                "nextCursor": encode_cursor(str(page[-1]["id"])) if more else None}

    async def node(self, req: NodeRequest) -> dict[str, Any] | None:
        docs = await self._graph.explorer_find_nodes(self._org, req.collection, field="id", op="eq", value=req.id, limit=1)
        if not docs:
            return None
        counts = await self._graph.explorer_edge_counts(self._org, req.collection, req.id, cap=EDGE_COUNT_CAP)
        return {"node": node_out(req.collection, req.id, docs[0]),
                "edgeCounts": [{**c, "capped": c["count"] >= EDGE_COUNT_CAP} for c in counts]}

    async def expand(self, req: ExpandRequest) -> dict[str, Any]:
        after = decode_cursor(req.cursor, list)
        items = await self._graph.explorer_neighbours(
            self._org, req.collection, req.id, edge_collection=req.edgeCollection, direction=req.direction,
            limit=req.limit + 1, after=after)
        page, more = items[:req.limit], len(items) > req.limit
        nodes, seen = [], set()
        edges = []
        for it in page:
            n, e = it["node"], it["edge"]
            nid = f"{n['collection']}/{n['id']}"
            if nid not in seen:
                seen.add(nid)
                nodes.append(node_out(n["collection"], str(n["id"]), n["doc"]))
            edges.append({"id": f"{e['collection']}:{e['from']}->{e['to']}:{e['key']}", "collection": e["collection"],
                          "from": e["from"], "to": e["to"], "props": redact(e["props"])})
        return {"nodes": nodes, "edges": edges, "nextCursor": encode_cursor(page[-1]["cursor"]) if more and page else None}
