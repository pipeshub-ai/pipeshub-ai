"""graph: each record's indexing status, with its connector and when it last changed, in a narrow table of its own that the writes of graph.nodes keep (graph.record_status), from which the knowledge hub
lists and counts the records of a status"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "graph_0053"
down_revision = "graph_0052"
branch_labels = None
depends_on = None
older_code_compatible = "adds two tables and triggers on graph.nodes that only write one of them, as the writer of graph.nodes, which holds the grants; older code never reads them and writes the graph as before"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP TRIGGER record_status_insert ON graph.nodes")
    op.execute("DROP TRIGGER record_status_update ON graph.nodes")
    op.execute("DROP TRIGGER record_status_delete ON graph.nodes")
    op.execute("DROP TRIGGER graph_record_status_sweeps_restore ON graph.record_status_sweeps")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'graph.record_status_keep()'::regprocedure")
    op.execute("DROP FUNCTION graph.record_status_keep()")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel IN ('graph.record_status'::regclass, 'graph.record_status_sweeps'::regclass)")
    op.execute("DROP TABLE graph.record_status, graph.record_status_sweeps")
