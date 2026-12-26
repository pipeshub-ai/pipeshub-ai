"""migration: the rollback log of a graph store switch (log, control, and the log triggers on graph.nodes and graph.edges)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "migration_0002"
down_revision = "migration_0001"
branch_labels = None
depends_on = ("graph_0001",)
older_code_compatible = ("new tables and statement triggers on graph.nodes and graph.edges that log nothing while the control is off, which "
                         "only a later rollback command changes, and refuse only a graph write that is not READ COMMITTED, which no released "
                         "writer makes")


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP TRIGGER restore_window_needs_rollback_off ON kernel.restore_window")
    op.execute("DROP TRIGGER rollback_log_insert ON graph.nodes")
    op.execute("DROP TRIGGER rollback_log_update ON graph.nodes")
    op.execute("DROP TRIGGER rollback_log_delete ON graph.nodes")
    op.execute("DROP TRIGGER rollback_truncate ON graph.nodes")
    op.execute("DROP TRIGGER rollback_log_insert ON graph.edges")
    op.execute("DROP TRIGGER rollback_log_update ON graph.edges")
    op.execute("DROP TRIGGER rollback_log_delete ON graph.edges")
    op.execute("DROP TRIGGER rollback_truncate ON graph.edges")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc IN ('migration.log_graph_rollback()'::regprocedure, "
               "'migration.rollback_log_guard()'::regprocedure)")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel IN ('migration.graph_rollback_log'::regclass, 'migration.rollback_control'::regclass)")
    op.execute("DROP TABLE migration.graph_rollback_log, migration.rollback_control")
    op.execute("DROP FUNCTION migration.log_graph_rollback(), migration.refuse_graph_truncate(), "
               "migration.rollback_control_change(), migration.rollback_log_guard(), migration.restore_window_needs_rollback_off(), "
               "kernel.a_restore_window_is_open()")
