"""identity: the check on coming back from a hold is validated"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0015"
down_revision = "identity_0014"
branch_labels = None
depends_on = None
older_code_compatible = "marks a check valid that every row already meets; it refuses no write that it did not refuse before"


def upgrade():
    run_sql(__file__)


def downgrade():
    # as identity_0014 left it: the same check, not validated
    op.execute("ALTER TABLE identity.users DROP CONSTRAINT users_return_needs_closing")
    op.execute("ALTER TABLE identity.users ADD CONSTRAINT users_return_needs_closing "
               "CHECK (is_deleted OR is_disabled OR push_closed_life IS NOT DISTINCT FROM push_life) NOT VALID")
