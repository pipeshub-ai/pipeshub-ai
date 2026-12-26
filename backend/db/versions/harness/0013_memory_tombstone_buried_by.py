"""harness: the memories whose deletion buried a tombstone (ADR-MEM-04)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "harness_0013"
down_revision = "harness_0012"
branch_labels = None
depends_on = None
older_code_compatible = "adds a column with a default that older code neither reads nor writes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE harness.memory_tombstones DROP COLUMN memory_ids")
