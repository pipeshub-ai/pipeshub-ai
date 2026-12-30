"""graph: the index of the records classification has not read yet is ordered by id in ucs_basic (nodes_record_unclassified_c replaces graph_0057's
nodes_record_unclassified)

graph_0057's index gave the ids of an organisation in id order, and so does the primary key (org_id, coll, id). The record query's seed of those records
asks for that order, so the planner could take either: with the statistics of a first sync, where every record still waits, a PostgreSQL 17 run read
the organisation's records by the primary key and filtered them. Once most records are classified, that read passes over all of them to find the few that
wait. In ucs_basic order the new index is the only one whose predicate the seed's conditions imply that gives the order it asks for
(``record_query._UNDECIDED_SEED``); the predicate is graph_0057's, in its form of its own, so no other statement takes it either."""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0059"
down_revision = "graph_0058"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces an index no release reads: graph_0057 shipped in no release, and a build between the two reads the same "
                         "records by the primary key without it")

ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_unclassified_c", "cols": "org_id, (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND coalesce(doc->>'extractionStatus', 'NOT_STARTED') IN ('NOT_STARTED', 'QUEUED', 'IN_PROGRESS', 'PAUSED', 'FAILED')"},
]
# Dropped by db.migrate after the upgrade commits: a partitioned index cannot be dropped CONCURRENTLY, and a DROP inside the upgrade would keep every
# reader of graph.nodes out until the commit.
ONLINE_DROPS = ["graph.nodes_record_unclassified"]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_unclassified_c")
    ensure_partitioned_index(op.get_bind(), "graph.nodes", "nodes_record_unclassified", "org_id, id",
                             where="coll = 'records' AND coalesce(doc->>'extractionStatus', 'NOT_STARTED') IN ('NOT_STARTED', 'QUEUED', 'IN_PROGRESS', 'PAUSED', 'FAILED')",
                             blocking=True)
