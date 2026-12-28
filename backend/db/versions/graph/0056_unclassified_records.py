"""graph: the records classification has not read yet, by an index that holds only those: a record query by a topic, a category or a company starts from them
beside the records that are linked to it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0056"
down_revision = "graph_0055"
branch_labels = None
depends_on = None
older_code_compatible = "adds one index only; older code reads the same rows as before"

# The values are CLASSIFICATION_UNDECIDED (app/services/graph_db/common/record_query_rows.py) and none at all, spelled as the statement spells them: the planner takes a
# partial index only for a condition that implies its predicate, and row-level security keeps every other condition on the document out of an index. Holds the ids of the
# records that wait for classification; an entry goes when its record is classified.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_unclassified", "cols": "org_id, id",
     "where": "coll = 'records' AND (doc->>'extractionStatus' IS NULL OR doc->>'extractionStatus' IN ('NOT_STARTED', 'QUEUED', 'IN_PROGRESS', 'PAUSED', 'FAILED'))"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_unclassified")
