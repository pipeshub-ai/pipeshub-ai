"""graph: a record's change history (graph.record_history), deleted with its record by a foreign key, and the sweep's list of the orgs that hold one"""
from alembic import op
from db.lib.run_sql import run_sql
from db.lib.vetted import run_vetted

revision = "graph_0044"
down_revision = "graph_0043"
branch_labels = None
depends_on = None
older_code_compatible = ("adds a table no older code reads or writes and a function it does not call; the foreign key only deletes the table's rows with "
                         "their record, so every delete of older code works as before")


def upgrade():
    run_sql(__file__)
    run_vetted(__file__, "system_record_history_orgs")


def downgrade():
    op.execute("DROP FUNCTION graph.system_record_history_orgs(text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'graph.record_history'::regclass")
    op.execute("DROP TABLE graph.record_history")
