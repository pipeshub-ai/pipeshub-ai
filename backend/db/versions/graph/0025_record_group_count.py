"""graph (on top of graph_0024, the owed-enrichment indexes: merge that change and its surface.snapshot.txt hunk first): the count of a record group's records by indexing status reads a partial index (graph.nodes_record_group_status) through a vetted function
(graph.records_count_by_group), which row-level security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0025"
down_revision = "graph_0024"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a function only; older code does not call the function and reads the same rows"

FUNCTIONS = {"records_count_by_group": "text, text[], text"}
# The group and the status are keys of the btree, so the count of one group's records at some statuses reads those records, never the org's.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_group_status", "cols": "org_id, (doc->>'recordGroupId'), (doc->>'indexingStatus')",
     "where": "coll = 'records'"},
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
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
