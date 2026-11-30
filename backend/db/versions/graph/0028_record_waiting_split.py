"""graph: the partial indexes of the three kinds of waiting record the recovery pass's stranded-record sweep reads apart (due by age, waiting out a rate limit, uploads it may re-send)."""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0028"
down_revision = "graph_0027"
branch_labels = None
depends_on = None
older_code_compatible = "adds indexes only; older code does not read them and writes the same rows"

# Each holds only the waiting records of its kind, in the order its seek reads them. A row whose clock is not a number is not in the first one (the
# predicate), so a legacy row with a text clock cannot fail the build, and is found by the sweep's walk of the waiting set until it is backfilled.
_WAITING = "doc->>'indexingStatus' IN ('QUEUED', 'NOT_STARTED')"
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_waiting_due",
     "cols": "org_id, (doc->>'connectorId'), (doc->>'indexingStatus'), ((doc->>'queuedAtTimestamp')::numeric), (id COLLATE ucs_basic)",
     "where": f"coll = 'records' AND {_WAITING} AND jsonb_typeof(doc->'queuedAtTimestamp') = 'number'"},
    {"table": "graph.nodes", "name": "nodes_record_waiting_deferral",
     "cols": "org_id, (doc->>'indexingStatus'), ((doc->>'retryNotBefore')::numeric), (id COLLATE ucs_basic)",
     "where": f"coll = 'records' AND {_WAITING} AND doc->>'deferralPending' = 'true' AND jsonb_typeof(doc->'retryNotBefore') = 'number'"},
    {"table": "graph.nodes", "name": "nodes_record_waiting_upload",
     "cols": "org_id, (doc->>'connectorId'), (doc->>'indexingStatus'), (id COLLATE ucs_basic)",
     "where": f"coll = 'records' AND {_WAITING} AND doc->>'strandRepublish' = 'true'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
