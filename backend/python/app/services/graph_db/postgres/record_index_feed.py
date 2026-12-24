"""What the record index reads from the graph and writes back to it: the change feed of a connector's records (graph_0049's vetted reads and
their index), the full pass by id, and each record's resolved values in the ``rv`` column of its ``graph.nodes`` row (graph_0048).

``rv`` is outside ``doc``: graph_0043's trigger fires on ``UPDATE OF doc``, so a write of it moves neither ``attrRev`` nor ``changedAt``.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import current_org_id
from app.services.graph_db import attr_rev
from app.services.graph_db.postgres.base import PgBase, _j

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.core.db import Tx

_RECORDS = CollectionNames.RECORDS.value


def _number(raw: Any) -> int | None:  # noqa: ANN401
    """A jsonb counter as the vetted reads return it (text of a number, or None)."""
    if raw is None:
        return None
    value = json.loads(raw) if isinstance(raw, str) else raw
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [{"_key": r["node_id"], "attrRev": _number(r["attr_rev"]), "changedAt": _number(r["changed_at"])} for r in rows]


class RecordIndexFeedMixin(PgBase):

    async def get_records_changed_since(self, org_id: str, connector_id: str, *, since_ms: int,
                                        after: tuple[int, str] | None, limit: int) -> list[dict[str, Any]]:
        """``graph.records_changed_since`` (index nodes_record_changed), from the larger of ``since_ms`` and the cursor's time."""
        current_org_id()
        n = attr_rev.feed_page(limit)
        after_at, after_key = (int(after[0]), str(after[1])) if after is not None else (0, "")
        since = max(int(since_ms), after_at) if after is not None else int(since_ms)
        rows = await self._q(lambda tx: tx.fetch(
            "/* pipeshub:graph.records_changed_since */ SELECT node_id, attr_rev, changed_at FROM graph.records_changed_since($1, $2, $3, $4, $5)",
            connector_id, since, after_at, after_key, n), None)
        return _rows(rows)

    async def get_connector_record_keys(self, org_id: str, connector_id: str, *, after_key: str | None,
                                        limit: int) -> list[dict[str, Any]]:
        """``graph.record_versions_by_connector`` (index nodes_record_connector_c): by id, in byte order."""
        current_org_id()
        n = attr_rev.feed_page(limit)
        rows = await self._q(lambda tx: tx.fetch(
            "/* pipeshub:graph.record_versions_by_connector */ SELECT node_id, attr_rev, changed_at FROM graph.record_versions_by_connector($1, $2, $3)",
            connector_id, after_key or "", n), None)
        return _rows(rows)

    async def write_resolved_values(self, org_id: str, rows: Sequence[attr_rev.ResolvedValuesRow]) -> list[str]:
        """``UPDATE graph.nodes SET rv``. The rows are locked first, in id order and a statement of their own, as ``compare_and_set_nodes``
        does, so this and a claim writer never wait on each other in opposite orders; the UPDATE's checks then read the newest row."""
        org = current_org_id()
        ordered = attr_rev.resolved_values_batch(rows)
        if not ordered:
            return []
        keys = [row.key for row in ordered]
        items = _j({row.key: {"c": row.connector_id, "n": row.attr_rev, "v": row.stored()} for row in ordered})

        async def go(tx: Tx) -> list[str]:
            await tx.execute("/* pipeshub:graph.write_resolved_values_lock */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) "
                             "ORDER BY id FOR UPDATE", org, _RECORDS, keys)
            return [r["id"] for r in await tx.fetch("""/* pipeshub:graph.write_resolved_values */ UPDATE graph.nodes n SET rv = r.row->'v'
                FROM jsonb_each($3::jsonb) AS r(id, row)
                WHERE n.org_id = $1 AND n.coll = $2 AND n.id = r.id AND n.doc->>'connectorId' = r.row->>'c'
                  AND CASE WHEN jsonb_typeof(n.doc->'attrRev') = 'number' THEN n.doc->'attrRev' ELSE to_jsonb(0) END = r.row->'n'
                  AND (jsonb_typeof(n.rv->'rvFence') IS DISTINCT FROM 'number' OR n.rv->'rvFence' <= r.row->'v'->'rvFence')
                  AND (n.rv->'rvHash' IS DISTINCT FROM r.row->'v'->'rvHash'
                       OR CASE WHEN jsonb_typeof(n.rv->'rvFence') = 'number'
                               THEN ((n.rv->>'rvFence')::numeric % 4294967296) <> (r.row->>'n')::numeric ELSE true END)
                RETURNING n.id""", org, _RECORDS, items)]
        return await self._q(go, None, write=True)

    async def read_resolved_values(self, org_id: str, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        org = current_org_id()
        if not keys:
            return {}
        rows = await self._q(lambda tx: tx.fetch(
            "/* pipeshub:graph.read_resolved_values */ SELECT id, rv, doc->'attrRev' AS attr_rev FROM graph.nodes "
            "WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[]) AND rv IS NOT NULL",
            org, _RECORDS, sorted(set(keys))), None)
        out = {}
        for r in rows:
            held = json.loads(r["rv"]) if isinstance(r["rv"], str) else dict(r["rv"])
            values = {name: held.get(name) for name in attr_rev.RESOLVED_VALUE_PROPERTIES}
            if attr_rev.current_values(values, _number(r["attr_rev"])):
                out[r["id"]] = values
        return out
