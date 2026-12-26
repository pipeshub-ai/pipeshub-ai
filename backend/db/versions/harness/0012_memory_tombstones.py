"""harness: what a person deleted from their memories, without its words (ADR-MEM-03 D4)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "harness_0012"
down_revision = "harness_0011"
branch_labels = None
depends_on = None


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'harness.memory_tombstones'::regclass")
    op.execute("DROP TABLE harness.memory_tombstones")
