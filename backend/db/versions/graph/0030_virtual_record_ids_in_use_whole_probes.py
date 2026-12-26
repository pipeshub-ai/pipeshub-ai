"""graph: the read of which virtual record ids are in use prices each id's index probe whole, so the planner never trades it for a scan of the leaf"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0030"
down_revision = "graph_0029"
branch_labels = None
depends_on = None
older_code_compatible = "replaces one function's body with one that answers alike; older code calls the same arguments"

REPLACED = {"virtual_record_ids_in_use": "text[], int"}


def upgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.virtual_record_ids_in_use(text[], int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    run_vetted(__file__, *REPLACED)


def downgrade():
    # the body this revision installs stays: the earlier one answers alike, and graph_0029 owns the function and drops it on its own downgrade
    pass
