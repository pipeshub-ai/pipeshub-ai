"""``GraphImportMixin``: the PostgreSQL provider as the target of a graph copied from another graph store (``GraphImportTarget``).

A copy writes what the source holds. ``batch_upsert_nodes`` is the application's write and is wrong for it: on ``records`` it drops a carried
``incarnationId`` (and mints a new one when ``RECORD_INCARNATION_WRITE`` is on) and leaves ``isDeleted`` and the trash state of an existing
record alone, and on every collection it merges, so a field the source removed stays.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import current_org_id
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.interface.graph_import import ImportRefusal
from app.services.graph_db.postgres.base import (
    _VALIDATOR,
    CODE_FILE,
    SCOPE_FIELDS,
    _j,
    _node,
    _sync_code_file_scope,
)

if TYPE_CHECKING:
    from app.core.db import Tx

_NO_ID = "the document has no string id"

# A re-copy of an unchanged document updates no row: a resumed or repeated copy adds no dead row versions.
_IMPORT_NODES = """/* pipeshub:graph.import_nodes */ INSERT INTO graph.nodes (org_id, coll, id, doc)
    SELECT $1, $2, x.id, x.doc FROM jsonb_to_recordset($3::jsonb) AS x(id text, doc jsonb)
    ON CONFLICT (org_id, coll, id) DO UPDATE SET doc = EXCLUDED.doc WHERE graph.nodes.doc IS DISTINCT FROM EXCLUDED.doc"""


class GraphImportMixin:
    async def import_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> list[ImportRefusal]:
        """See ``GraphImportTarget.import_nodes``. Each document is checked on its own: a refused one is returned and the rest are written in
        one statement. A key given twice raises, as a copy reads each key once."""
        org = current_org_id()      # first: no org bound raises, whatever the nodes
        refused: list[ImportRefusal] = []
        docs: dict[str, dict] = {}
        seen: set[str] = set()
        for n in nodes:
            key = n.get("_key", n.get("id"))
            if not isinstance(key, str) or not key:      # _node would mint a random id: a new row on every copy
                refused.append(ImportRefusal(collection, None, _NO_ID))
                continue
            if key in seen:
                raise ValueError(f"{collection}: key {key!r} is given twice in one import")
            seen.add(key)
            doc = {k: v for k, v in _node(n, collection).items() if v is not None}      # a top-level null is an absent field, as every writer stores it
            try:
                _VALIDATOR.validate_node(collection, doc)
            except SchemaValidationError as e:      # its message names the field and the rule, never the value
                refused.append(ImportRefusal(collection, key, str(e)))
                continue
            docs[key] = doc
        if docs:
            payload = _j([{"id": k, "doc": d} for k, d in docs.items()])

            async def go(tx: Tx) -> None:
                await tx.execute(_IMPORT_NODES, org, collection, payload)
                if collection == CollectionNames.RECORDS.value:      # the code files' scope is derived from their code record, as the application's record write keeps it
                    await _sync_code_file_scope(tx, org, [k for k, d in docs.items() if d.get("recordType", CODE_FILE) == CODE_FILE and any(f in d for f in SCOPE_FIELDS)])
            await self._q(go, transaction, write=True)
        return refused
