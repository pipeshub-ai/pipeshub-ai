"""harness: the memory projector's change sequence per partition (MEM-V2 V1.3)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "harness_0018"
down_revision = "harness_0017"
branch_labels = None
depends_on = None
older_code_compatible = "adds a table that older code neither reads nor writes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'harness.memory_index_feed'::regclass")
    op.execute("DROP TABLE harness.memory_index_feed")
