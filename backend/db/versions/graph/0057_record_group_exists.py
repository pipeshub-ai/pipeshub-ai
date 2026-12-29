"""graph: whether a record group has any record at some statuses, through a vetted function (graph.records_exist_by_group) that stops at the first entry of the
partial index graph.nodes_record_group_status (graph_0027); row-level security keeps a plain statement off that index"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0057"
down_revision = "graph_0056"
branch_labels = None
depends_on = None
older_code_compatible = "adds a function only; older code does not call it"

FUNCTIONS = {"records_exist_by_group": "text, text[], text"}


def upgrade():
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    for name, args in FUNCTIONS.items():
        op.execute(f"DROP FUNCTION IF EXISTS graph.{name}({args})")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
