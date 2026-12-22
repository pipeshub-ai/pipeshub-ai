"""graph: the vetted reads, with their partial indexes, of a connector's waiting records (QUEUED, NOT_STARTED) and of the indexed records whose enrichment hand-off may have been lost, for the recovery pass's stranded-record sweep"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0034"
down_revision = "graph_0033"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a function only; older code does not call it and reads the same rows"

FUNCTIONS = {"records_waiting_page": "text, text, text, int"}


# It holds only the waiting records: the partial predicate keeps it to that set.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_waiting", "cols": "org_id, (doc->>'indexingStatus'), (doc->>'connectorId'), (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND doc->>'indexingStatus' IN ('QUEUED', 'NOT_STARTED')"},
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
