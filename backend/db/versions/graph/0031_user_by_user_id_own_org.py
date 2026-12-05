"""graph: the user lookup by userId finds only the user's own row in the org (its orgId names it), so another org's user gets nothing"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0031"
down_revision = "graph_0030"
branch_labels = None
depends_on = None
older_code_compatible = "replaces one function's body with one that finds fewer rows; older code calls the same arguments"

REPLACED = {"user_by_user_id": "text"}


def upgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.user_by_user_id(text)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    run_vetted(__file__, *REPLACED)


def downgrade():
    # the body this revision installs stays: graph_0004 owns the function and drops it on its own downgrade
    pass
