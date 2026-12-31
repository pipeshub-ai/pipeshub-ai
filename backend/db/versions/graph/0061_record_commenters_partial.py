"""graph: the records whose commenters may be a lower bound (commentersPartial true), by an index that holds only those: the record query's commenter probe
asks for the first one the asker can open"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0061"
down_revision = "graph_0060"
branch_labels = None
depends_on = None
older_code_compatible = "adds one index only; older code never writes or reads the field"

# Spelled as the probe's seed spells it (app/services/graph_db/postgres/record_query.py, _COMMENTERS_PARTIAL): the planner takes a partial index only for a condition that
# implies its predicate, and row-level security keeps every other condition on the document out of an index. In ucs_basic order, as the seed asks, which the primary key
# does not give: in plain id order a plan could read every record of the organisation by it. Holds the ids of the marked records; an entry goes when its commenters are
# written whole.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_commenters_partial", "cols": "org_id, (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND doc->'commentersPartial' = 'true'::jsonb"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_commenters_partial")
