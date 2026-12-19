"""graph: the deletion log (graph.deletion_log) and the trigger on graph.nodes that writes a row per deleted record, record group or app"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "graph_0043"
down_revision = "graph_0042"
branch_labels = None
depends_on = None
older_code_compatible = ("adds a table and a trigger on graph.nodes that only inserts into it, as the writer of graph.*, which holds the insert, and only "
                         "in a session with pipeshub.attr_rev_write on, which older code never sets: it deletes as before and writes no row")


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP TRIGGER deletion_log_nodes ON graph.nodes")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'graph.deletion_log_nodes()'::regprocedure")
    op.execute("DROP FUNCTION graph.deletion_log_nodes()")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'graph.deletion_log'::regclass")
    op.execute("DROP TABLE graph.deletion_log")
