"""``GraphImportMixin``: the PostgreSQL provider as the target of a graph copied from another graph store (``GraphImportTarget``).

A copy writes what the source holds. ``batch_upsert_nodes`` is the application's write and is wrong for it: on ``records`` it drops a carried
``incarnationId`` (and mints a new one when ``RECORD_INCARNATION_WRITE`` is on) and leaves ``isDeleted`` and the trash state of an existing
record alone, and on every collection it merges, so a field the source removed stays. The store-set ``attrRev`` and ``changedAt`` of a
record are copied too, never set by the target's trigger.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import TYPE_CHECKING

from app.core.org_context import current_org_id, org_of
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.interface.graph_import import ImportRefusal
from app.services.graph_db.postgres.base import _j, _node

if TYPE_CHECKING:
    from app.core.db import Tx

_NOT_JSONB = "a value PostgreSQL cannot store (NaN, Infinity, U+0000 or an unpaired surrogate)"

# A re-copy of an unchanged document updates no row: a resumed or repeated copy adds no dead row versions.
_IMPORT_NODES = """/* pipeshub:graph.import_nodes */ INSERT INTO graph.nodes (org_id, coll, id, doc)
    SELECT $1, $2, x.id, x.doc FROM jsonb_to_recordset($3::jsonb) AS x(id text, doc jsonb)
    ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc WHERE graph.nodes.doc IS DISTINCT FROM EXCLUDED.doc"""
# The copy carries the source's attrRev and changedAt: with the store-clock switch on the record trigger (graph_0046) would set them
# afresh on every copied record, and on its record again for every copied type row, so a re-copy would rewrite every record and verify
# would find each one changed. For this transaction only; the unit started with the switch as the code says.
_AS_STORED = "/* pipeshub:graph.import_nodes_as_stored */ SELECT set_config('pipeshub.attr_rev_write', 'off', true)"
# Readers find a sync point by its syncPointKey (the first by id), so a second row of one key decides which point a connector resumes from.
_HELD_POINTS = """/* pipeshub:graph.import_nodes_held_points */ SELECT id, doc->>'syncPointKey' AS point FROM graph.nodes
    WHERE org_id = $1 AND coll = 'syncPoints' AND doc->>'syncPointKey' = ANY($2::text[])"""
_ONE_POINT_ONE_ROW = "another row holds this syncPointKey; a sync point is one row per key"


def _bad_text(v: object) -> bool:
    """Whether a string anywhere in ``v``, a key included, holds what jsonb cannot store: U+0000 or an unpaired surrogate (which
    ``json.dumps`` writes as an escape PostgreSQL refuses). A supplementary character is one code point here and encodes fine."""
    if isinstance(v, str):
        if "\x00" in v:
            return True
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if isinstance(v, dict):
        return any(_bad_text(k) or _bad_text(x) for k, x in v.items())
    return isinstance(v, (list, tuple)) and any(_bad_text(x) for x in v)


class GraphImportMixin:
    async def import_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> list[ImportRefusal]:
        """See ``GraphImportTarget.import_nodes``. Each document is checked on its own: a refused one is returned and the rest are written in
        one statement. A key given twice raises, as a copy reads each key once. Nothing is derived: a field another collection keeps in step
        with this one is copied with that collection's documents. A sync point whose syncPointKey another row holds (stored under another id, or
        another document of this import) is refused: it is never written beside the point a reader would pick instead."""
        org = current_org_id()      # first: no org bound raises, whatever the nodes
        refused: list[ImportRefusal] = []
        docs: dict[str, str] = {}
        points: dict[str, str] = {}      # syncPoints: document key -> its syncPointKey
        seen: set[str] = set()
        for n in nodes:
            if not isinstance(n, dict):
                refused.append(ImportRefusal(collection, None, f"the element is not a document ({type(n).__name__})"))
                continue
            key = n.get("_key", n.get("id"))
            if not isinstance(key, str) or not key:      # _node would mint a random id: a new row on every copy
                refused.append(ImportRefusal(collection, None, f"the document has no string id: {key!r}"))
                continue
            if key in seen:
                raise ValueError(f"{collection}: key {key!r} is given twice in one import")
            seen.add(key)
            if (named := org_of(n)) is not None and named != org:      # row security pins the row's org; readers also match the document's
                refused.append(ImportRefusal(collection, key, "the document names another org"))
                continue
            # a top-level null is an absent field, as every writer stores it; the revision is the source store's, never the copy's
            doc = {k: v for k, v in _node(n, collection).items() if v is not None and k != "_rev"}
            try:
                self._validator.validate_node(collection, doc)
            except SchemaValidationError as e:      # its message names the field and the rule, never the value
                refused.append(ImportRefusal(collection, key, str(e)))
                continue
            try:
                encoded = json.dumps(doc, allow_nan=False, default=str)      # one bad value must not fail the statement for the rest
            except ValueError:
                encoded = None
            if encoded is None or _bad_text(doc):
                refused.append(ImportRefusal(collection, key, _NOT_JSONB))
                continue
            docs[key] = encoded
            if collection == "syncPoints" and isinstance(point := doc.get("syncPointKey"), str):
                points[key] = point
        if not docs:
            return refused
        shared = {p for p, n in Counter(points.values()).items() if n > 1}

        async def go(tx: Tx) -> list[str]:      # may run again on a retry: it changes nothing outside the transaction
            held = await tx.fetch(_HELD_POINTS, org, sorted(set(points.values()))) if points else []
            clash = sorted(k for k, p in points.items() if p in shared or any(r["point"] == p and r["id"] != k for r in held))
            if kept := sorted(set(docs) - set(clash)):
                # by id, as the record writer locks: two writes of overlapping keys cannot wait on each other
                payload = "[" + ",".join(f'{{"id": {_j(k)}, "doc": {docs[k]}}}' for k in kept) + "]"
                await tx.execute(_AS_STORED)
                await tx.execute(_IMPORT_NODES, org, collection, payload)
            return clash
        refused += [ImportRefusal(collection, k, _ONE_POINT_ONE_ROW) for k in await self._q(go, transaction, write=True)]
        return refused
