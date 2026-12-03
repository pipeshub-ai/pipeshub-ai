"""identity: removed members are found by time within one organisation"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0013"
down_revision = "identity_0012"
branch_labels = None
depends_on = None
older_code_compatible = "adds a partial index; older code never relies on it and no result changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP INDEX identity.users_removed_by_time")
