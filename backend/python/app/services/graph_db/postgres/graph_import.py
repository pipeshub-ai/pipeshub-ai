"""``GraphImportMixin``: the PostgreSQL provider as the target of a graph copied from another graph store (``GraphImportTarget``).

A copy writes what the source holds. ``batch_upsert_nodes`` is the application's write and is wrong for it: on ``records`` it drops a carried
``incarnationId`` (and mints a new one when ``RECORD_INCARNATION_WRITE`` is on) and leaves ``isDeleted`` and the trash state of an existing
record alone, and on every collection it merges, so a field the source removed stays.
"""
from __future__ import annotations

import json

from app.core.org_context import current_org_id, org_of
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.interface.graph_import import ImportRefusal
from app.services.graph_db.postgres.base import _VALIDATOR, _j, _node

_NOT_JSONB = "a value PostgreSQL cannot store (NaN, Infinity or U+0000)"

# A re-copy of an unchanged document updates no row: a resumed or repeated copy adds no dead row versions.
_IMPORT_NODES = """/* pipeshub:graph.import_nodes */ INSERT INTO graph.nodes (org_id, coll, id, doc)
    SELECT $1, $2, x.id, x.doc FROM jsonb_to_recordset($3::jsonb) AS x(id text, doc jsonb)
    ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc WHERE graph.nodes.doc IS DISTINCT FROM EXCLUDED.doc"""


def _has_nul(v: object) -> bool:
    """Whether a string anywhere in ``v``, a key included, holds U+0000, which jsonb cannot store."""
    if isinstance(v, str):
        return "\x00" in v
    if isinstance(v, dict):
        return any(_has_nul(k) or _has_nul(x) for k, x in v.items())
    return isinstance(v, (list, tuple)) and any(_has_nul(x) for x in v)


class GraphImportMixin:
    async def import_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> list[ImportRefusal]:
        """See ``GraphImportTarget.import_nodes``. Each document is checked on its own: a refused one is returned and the rest are written in
        one statement. A key given twice raises, as a copy reads each key once. Nothing is derived: a field another collection keeps in step
        with this one is copied with that collection's documents."""
        org = current_org_id()      # first: no org bound raises, whatever the nodes
        refused: list[ImportRefusal] = []
        docs: dict[str, str] = {}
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
                _VALIDATOR.validate_node(collection, doc)
            except SchemaValidationError as e:      # its message names the field and the rule, never the value
                refused.append(ImportRefusal(collection, key, str(e)))
                continue
            try:
                encoded = json.dumps(doc, allow_nan=False, default=str)      # one bad value must not fail the statement for the rest
            except ValueError:
                encoded = None
            if encoded is None or _has_nul(doc):
                refused.append(ImportRefusal(collection, key, _NOT_JSONB))
                continue
            docs[key] = encoded
        if docs:
            # by id, as the record writer locks: two writes of overlapping keys cannot wait on each other
            payload = "[" + ",".join(f'{{"id": {_j(k)}, "doc": {docs[k]}}}' for k in sorted(docs)) + "]"
            await self._q(lambda tx: tx.execute(_IMPORT_NODES, org, collection, payload), transaction, write=True)
        return refused
