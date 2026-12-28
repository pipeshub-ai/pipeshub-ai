"""graph: the record index's change feed, a connector's records by the store's write clock (changedAt) and id, with its index, and the full pass by
id; vetted reads, which row-level security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0049"
down_revision = "graph_0048"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and two functions only; older code does not call them and reads the same rows"

FUNCTIONS = {"records_changed_since": "text, bigint, bigint, text, int", "record_versions_by_connector": "text, text, int"}
# Keyed by the jsonb value (numbers order numerically), as nodes_record_change: a vetted body may not cast row data. Only records the store has
# stamped are in it. db.migrate builds it before the upgrade's transaction without blocking writers; here it is found valid.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_changed", "cols": "org_id, (doc->>'connectorId'), (doc->'changedAt'), (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND jsonb_typeof(doc->'changedAt') = 'number'"},
]


def upgrade():
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.records_changed_since(text, bigint, bigint, text, int)")
    op.execute("DROP FUNCTION IF EXISTS graph.record_versions_by_connector(text, text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_changed")
