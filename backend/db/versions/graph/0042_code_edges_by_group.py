"""Graph: the partial index of edges by their record group, so a repo's code-graph build counter restarts above the highest generation
its edges carry (``max_edge_generation``) by a seek on the repo's group, not by a scan of the organisation's partition"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0042"
down_revision = "graph_0041"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a function; older code reads the same rows through the indexes it used"

# The vetted read's own condition (`doc->>'recordGroupId' = $n`) proves the predicate; only edges that name a record group are in it.
GROUPED = "(doc->>'recordGroupId') IS NOT NULL"
ONLINE_INDEXES = [
    {"table": "graph.edges", "name": "edges_by_record_group", "cols": "org_id, (doc->>'recordGroupId')", "where": GROUPED},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    # the build counter's read: row-level security keeps the group's equality out of a plain statement's index conditions, so it is a
    # vetted read, and the edges opt into vetted reads (a SELECT-only policy for the graph's vetted role on every partition)
    op.execute("SELECT kernel.apply_rls('graph.edges', 'org', p_jobs => true, p_vetted => true)")
    run_vetted(__file__, "edges_max_generation")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.edges_max_generation(text[], int, text, text[], jsonb[])")
    # undo the opt-in of upgrade(): the vetted_read policy of every partition and the vetted role's SELECT on the root
    op.execute("SELECT kernel.apply_rls('graph.edges', 'org', p_jobs => true, p_vetted => false)")
    op.execute("REVOKE SELECT ON graph.edges FROM pipeshub_vetted_graph")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
