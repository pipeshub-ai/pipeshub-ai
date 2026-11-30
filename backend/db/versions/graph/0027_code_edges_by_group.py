"""graph: the partial index of edges by their record group, so a repo's code-graph build counter restarts above the highest generation
its edges carry (``max_edge_generation``) by a seek on the repo's group, not by a scan of the organisation's partition"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0027"
down_revision = "graph_0026"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code reads the same rows through the indexes it used"

# The statement's own condition (`doc->>'recordGroupId' = $n`) proves the predicate; only edges that name a record group are in it.
GROUPED = "(doc->>'recordGroupId') IS NOT NULL"
ONLINE_INDEXES = [
    {"table": "graph.edges", "name": "edges_by_record_group", "cols": "org_id, (doc->>'recordGroupId')", "where": GROUPED},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
