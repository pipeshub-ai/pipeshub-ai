"""identity: removed members are found by time within one organisation"""
from alembic import op
from db.lib.ddl import ensure_index

revision = "identity_0013"
down_revision = "identity_0012"
branch_labels = None
depends_on = None
older_code_compatible = "adds a partial index; older code never relies on it and no result changes"


def upgrade():
    # Members removed since a time, per organisation (the start-up rewrite of session-end records reads them). Removed rows are
    # few, so the index is partial; the live rows have users_by_created.
    ensure_index(op.get_bind(), "identity.users_removed_by_time",
                 "CREATE INDEX users_removed_by_time ON identity.users (org_id, updated_at) WHERE is_deleted")


def downgrade():
    op.execute("DROP INDEX identity.users_removed_by_time")
