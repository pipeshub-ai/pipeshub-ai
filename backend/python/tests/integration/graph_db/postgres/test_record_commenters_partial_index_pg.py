"""``graph_0061`` builds the partial index of the org's records whose ``commentersPartial`` is true on a real PostgreSQL, spelled
as the security surface snapshot records it. Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]
SNAPSHOT = Path(__file__).resolve().parents[5] / "db" / "surface.snapshot.txt"
NAME = "nodes_record_commenters_partial"


async def test_the_migration_builds_the_index_the_surface_snapshot_names(pg_db, org_ctx) -> None:
    with org_ctx("org-commenters-partial-index"):
        rows = await pg_db.run(lambda tx: tx.fetch(
            "SELECT pg_get_indexdef(i.indexrelid) AS def, i.indisvalid AS valid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'graph' AND c.relname = $1", NAME))
    assert len(rows) == 1, rows
    definition = rows[0]["def"]
    assert rows[0]["valid"]
    assert "(org_id, id COLLATE ucs_basic)" in definition
    assert "(doc -> 'commentersPartial'::text) = 'true'::jsonb" in definition and "(coll = 'records'::text)" in definition
    (line,) = [ln for ln in SNAPSHOT.read_text().splitlines() if ln.startswith(f"index graph.{NAME} ")]
    assert line.endswith(f"def={hashlib.md5(definition.encode()).hexdigest()}"), (definition, line)
