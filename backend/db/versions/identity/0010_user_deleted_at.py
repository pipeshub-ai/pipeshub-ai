"""identity: when an account was removed, and its erasure's progress, so removed accounts are erased after the grace window"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0010"
down_revision = "identity_0009"
branch_labels = None
depends_on = None
older_code_compatible = "only adds nullable columns; older code never reads them and never erases a removed account"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE identity.users DROP COLUMN IF EXISTS purge, DROP COLUMN IF EXISTS deleted_at")
