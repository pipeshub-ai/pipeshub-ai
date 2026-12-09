"""identity: when a group was deleted, the clock its purge selects on"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0012"
down_revision = "identity_0011"
branch_labels = None
depends_on = None
older_code_compatible = "only adds a nullable column; older code never reads it, and the purge falls back to the last write where it is unset"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE identity.user_groups DROP COLUMN IF EXISTS deleted_at")
