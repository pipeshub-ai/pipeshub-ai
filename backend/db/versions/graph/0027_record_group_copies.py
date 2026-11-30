"""graph: the vetted read of every record group of a connector with one external id, for the callers that act on each copy of a group"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0027"
down_revision = "graph_0026"
branch_labels = None
depends_on = None
older_code_compatible = "adds a function only; older code does not call it and reads the same rows"

FUNCTIONS = {"record_groups_by_external": "text, text"}


def upgrade():
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    for name, args in FUNCTIONS.items():
        op.execute(f"DROP FUNCTION IF EXISTS graph.{name}({args})")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
