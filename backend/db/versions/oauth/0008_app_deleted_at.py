"""oauth: when an app was deleted, the clock its purge selects on"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "oauth_0008"
down_revision = "oauth_0007"
branch_labels = None
depends_on = None
older_code_compatible = "only adds a nullable column; older code never reads it, and the purge falls back to the last write where it is unset"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE oauth.apps DROP COLUMN IF EXISTS deleted_at")
