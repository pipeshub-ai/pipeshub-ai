"""graph: a connector's records that search cannot find, by connector, status and id, with its partial index; a vetted read, which row-level
security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0056"
down_revision = "graph_0055"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a function only; older code does not call it and reads the same rows"

FUNCTIONS = {"records_by_status_page": "text, text, text[], jsonb[], boolean, text, int"}
# The application's UNSEARCHABLE_STATUSES (a test holds them equal). db.migrate builds the index before the upgrade's transaction without
# blocking writers; here it is found valid.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_unsearchable",
     "cols": "org_id, (doc->>'connectorId'), (doc->>'indexingStatus'), (id COLLATE ucs_basic)",
     "where": "coll = 'records' AND doc->>'indexingStatus' IN ('FAILED', 'FILE_TYPE_NOT_SUPPORTED', 'EMPTY', 'ENABLE_MULTIMODAL_MODELS', "
              "'PASSWORD_PROTECTED')"},
]


def upgrade():
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.records_by_status_page(text, text, text[], jsonb[], boolean, text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_unsearchable")
