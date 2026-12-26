"""graph: the vetted reads of a connector's records written since a time, of their number by status and of those indexed since a time, which
row-level security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0051"
down_revision = "graph_0050"
branch_labels = None
depends_on = None
older_code_compatible = "adds three functions only; older code does not call them and reads the same rows"

FUNCTIONS = ("records_written_since", "records_count_by_status", "records_indexed_since")


def upgrade():
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.records_written_since(text, numeric, text, int)")
    op.execute("DROP FUNCTION IF EXISTS graph.records_count_by_status(text, text[], text[], boolean)")
    op.execute("DROP FUNCTION IF EXISTS graph.records_indexed_since(text, text[], bigint)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
