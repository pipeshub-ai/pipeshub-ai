"""migration: write capture for an online move of the graph store to PostgreSQL (switch, heartbeats, intents, markers, cursor)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "migration_0001"
down_revision = None
branch_labels = ("migration",)
depends_on = ("kernel_0018",)
older_code_compatible = "a new schema of new tables and one new function; no earlier build reads or writes any of them"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.internal_policies WHERE rel = 'migration.capture_heartbeat'::regclass")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel IN ('migration.graph_capture'::regclass, 'migration.capture_control'::regclass, "
               "'migration.capture_heartbeat'::regclass, 'migration.capture_marker'::regclass, 'migration.capture_cursor'::regclass)")
    op.execute("DROP SCHEMA migration CASCADE")
