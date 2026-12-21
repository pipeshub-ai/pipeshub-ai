"""Record history documents on PostgreSQL: rows of ``graph.record_history`` (graph_0044), one per record.

The table's foreign key to the record's row in ``graph.nodes`` (``ON DELETE CASCADE``) removes a document in the statement that deletes its
record, whichever statement that is, so no purge here has to name the table. It also closes the race of a first write against a delete: the
insert locks the record's row as the foreign key would, waits for the delete, and then skips the record. See
``app/services/graph_db/record_history.py``.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.core.org_context import current_org_id
from app.modules.attributes import history
from app.services.graph_db.postgres.base import PgBase, _j
from app.services.graph_db.record_history import (
    PURGE_PAGE,
    SCOPE_CONNECTOR,
    check_scope,
    fit_budget,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

class RecordHistoryMixin(PgBase):
    def _bound(self, org_id: str, op: str) -> str:
        org = current_org_id()
        if org_id != org:
            raise ValueError(f"{op} works in the bound org only")
        return org

    async def read_record_histories(
        self, org_id: str, record_ids: Sequence[str], *, max_bytes: int,
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """See the interface: the sizes first, then the documents that fit."""
        org = self._bound(org_id, "read_record_histories")
        ids = sorted(set(record_ids))
        if len(ids) > history.MAX_HISTORY_IDS:
            raise ValueError(f"read_record_histories reads at most {history.MAX_HISTORY_IDS} records")
        if not ids:
            return {}, []
        sizes = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.record_history_sizes */ SELECT record_id, bytes FROM graph.record_history
            WHERE org_id = $1 AND coll = 'records' AND record_id = ANY($2::text[]) ORDER BY record_id""", org, ids), None)
        taken, rest = fit_budget([(r["record_id"], int(r["bytes"])) for r in sizes], max_bytes)
        if not taken:
            return {}, rest
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.record_history_read */ SELECT record_id, connector_id, doc::text AS doc, hrev
            FROM graph.record_history WHERE org_id = $1 AND coll = 'records' AND record_id = ANY($2::text[])""", org, taken), None)
        return ({r["record_id"]: {"connectorId": r["connector_id"], "doc": json.loads(r["doc"]), "hrev": int(r["hrev"])} for r in rows},
                rest)

    async def cas_record_histories(
        self, org_id: str, rows: Sequence[tuple[str, str, Mapping[str, Any], int | None]],
    ) -> list[str]:
        """See the interface. Both halves in one statement: an update refused because another writer moved ``hrev`` re-reads the row it
        waited on (read committed), and two first inserts leave one row (``ON CONFLICT DO NOTHING``). An insert first takes its record's
        row ``FOR KEY SHARE``, the lock the foreign key would take: a delete holding the row makes it wait, and once that delete commits
        the row is skipped, so that record gets no document. Checked by the foreign key alone, the insert failed instead, and the whole
        batch with it."""
        org = self._bound(org_id, "cas_record_histories")
        if len(rows) > history.MAX_HISTORY_IDS:
            raise ValueError(f"cas_record_histories writes at most {history.MAX_HISTORY_IDS} records")
        if not rows:
            return []
        payload = []
        for record_id, connector_id, doc, expected in sorted(rows, key=lambda r: r[0]):
            text = history.encode(doc)
            payload.append({"id": record_id, "c": connector_id, "d": text, "b": len(text.encode()), "e": expected})
        statement = """/* pipeshub:graph.record_history_cas */ WITH r AS (
              SELECT x.id, x.c, x.d::jsonb AS d, x.b, x.e FROM jsonb_to_recordset($2::jsonb) AS x(id text, c text, d text, b int, e bigint)),
            upd AS (UPDATE graph.record_history h SET doc = r.d, bytes = r.b, connector_id = r.c, hrev = h.hrev + 1 FROM r
              WHERE h.org_id = $1 AND h.coll = 'records' AND h.record_id = r.id AND r.e IS NOT NULL AND h.hrev = r.e RETURNING h.record_id),
            ins AS (INSERT INTO graph.record_history (org_id, record_id, connector_id, doc, hrev, bytes)
              SELECT $1, r.id, r.c, r.d, 1, r.b FROM r JOIN graph.nodes n ON n.org_id = $1 AND n.coll = 'records' AND n.id = r.id
              WHERE r.e IS NULL ORDER BY r.id FOR KEY SHARE OF n
              ON CONFLICT (org_id, coll, record_id) DO NOTHING RETURNING record_id)
            SELECT record_id FROM upd UNION ALL SELECT record_id FROM ins"""
        written = await self._q(lambda tx: tx.fetch(statement, org, _j(payload)), None, write=True)
        return [r["record_id"] for r in written]

    async def list_history_holders(self, org_id: str, connector_id: str, *, after_id: str, limit: int) -> list[str]:
        """See the interface: a keyset on ``record_history_connector``."""
        org = self._bound(org_id, "list_history_holders")
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.record_history_holders */ SELECT record_id FROM graph.record_history
            WHERE org_id = $1 AND connector_id = $2 AND record_id > $3 ORDER BY connector_id, record_id LIMIT $4""",
                                                 org, connector_id, after_id, max(1, int(limit))), None)
        return [r["record_id"] for r in rows]

    async def purge_record_histories(self, org_id: str, scope: str, connector_id: str | None = None, *, limit: int) -> int:
        """See the interface. The foreign key has removed the documents of every deleted record already, so a connector scope, which
        takes only documents whose record is gone, finds nothing; an org scope removes what is left of the org."""
        org = self._bound(org_id, "purge_record_histories")
        check_scope(scope, connector_id)
        connector = connector_id if scope == SCOPE_CONNECTOR else None
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.record_history_purge */ WITH d AS (DELETE FROM graph.record_history
            WHERE org_id = $1 AND (coll, record_id) IN (SELECT h.coll, h.record_id FROM graph.record_history h WHERE h.org_id = $1
              AND ($2::text IS NULL OR (h.connector_id = $2 AND NOT EXISTS (SELECT 1 FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = h.coll AND n.id = h.record_id))) LIMIT $3) RETURNING 1) SELECT count(*) FROM d""",
                                                        org, connector, max(1, min(int(limit), PURGE_PAGE))), None, write=True) or 0)

    async def list_history_orgs(self, *, after: str, limit: int) -> list[str]:
        """See the interface: the vetted cross-org read, one seek per org."""
        rows = await self._system_read(lambda tx: tx.fetch(
            "/* pipeshub:graph.system_record_history_orgs */ SELECT org_id AS listed FROM graph.system_record_history_orgs($1, $2)",
            after, max(1, min(int(limit), 1000))))
        return [r["listed"] for r in rows]

    async def sweep_record_histories(self, org_id: str, *, limit: int) -> int:
        """See the interface. Nothing to remove here: the foreign key deletes a history with its record, in the same statement."""
        self._bound(org_id, "sweep_record_histories")
        return 0
