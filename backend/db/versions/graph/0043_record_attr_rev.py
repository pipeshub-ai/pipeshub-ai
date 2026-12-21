"""graph: a record's attrRev and changedAt, set by the store on every write of the record or of its type row"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "graph_0043"
down_revision = "graph_0042"
branch_labels = None
depends_on = None
older_code_compatible = "adds triggers that set two fields older code neither reads nor writes; its writes are counted as newer code's are"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP TRIGGER record_type_rows_bump_records_ins ON graph.nodes")
    op.execute("DROP TRIGGER record_type_rows_bump_records_upd ON graph.nodes")
    op.execute("DROP TRIGGER record_attr_rev ON graph.nodes")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'graph.record_type_rows_bump_records()'::regprocedure")
    op.execute("DROP FUNCTION graph.record_type_rows_bump_records()")
    op.execute("DROP FUNCTION graph.record_attr_rev()")
