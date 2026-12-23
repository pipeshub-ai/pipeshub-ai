"""graph: the partial index of the records that owe a version-time read, and the vetted reads of a connector's page of them (newest marker first) and of their count,
which row-level security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0045"
down_revision = "graph_0044"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and two functions only; older code never writes the field the index covers and does not call the functions"

FUNCTIONS = {"records_version_time_pending": "text, int, bigint, text", "records_version_time_pending_count": "text"}
# Only a record that owes a read carries the marker (a read that lands removes it), so the index holds those records alone. Keyed by the jsonb value, not a cast:
# numbers order numerically in jsonb, and a vetted function's body may not cast row data. The connector key is in ucs_basic, as the reads compare it:
# no other index of the table has that key, so no other index can serve a read by connector and the planner cannot trade this one for a scan of the
# connector's whole range with a sort (with the default collation, several (org_id, connectorId, …) indexes tied with it on cost).
# A database migrated by a pre-release build of this change (where it was graph_0042 or graph_0043, revisions main now uses for other steps) is not
# repaired by migrate, which never runs an applied revision again: with that build run `PG_MIGRATE_ALLOW_DOWNGRADE=1 python -m db.migrate downgrade`
# to the revision before it (graph_0041 or graph_0042), then `python -m db.migrate` with this one, or reset the database.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_version_time_pending",
     "cols": "org_id, ((doc->>'connectorId') COLLATE ucs_basic), (doc->'sourceVersionPendingAt'), (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND doc->>'sourceVersionPendingAt' IS NOT NULL"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    for name, args in FUNCTIONS.items():
        op.execute(f"DROP FUNCTION IF EXISTS graph.{name}({args})")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_version_time_pending")
