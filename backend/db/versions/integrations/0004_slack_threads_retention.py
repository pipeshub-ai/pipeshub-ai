"""integrations: Slack thread links lapse and go with their conversation"""
from alembic import op
from db.lib.ddl import ensure_index

revision = "integrations_0004"
down_revision = "integrations_0003"
branch_labels = None
depends_on = None
older_code_compatible = "adds non-unique indexes; older code is unaffected"


def upgrade():
    # the sweep runs in each organisation's unit as the node role, which integrations_0002 lets delete; the jobs role gets nothing
    bind = op.get_bind()
    ensure_index(bind, "integrations.slack_threads_updated",
                 "CREATE INDEX slack_threads_updated ON integrations.slack_threads (updated_at)")
    ensure_index(bind, "integrations.slack_threads_by_conversation",
                 "CREATE INDEX slack_threads_by_conversation ON integrations.slack_threads (org_id, conversation_id)")


def downgrade():
    op.execute("DROP INDEX integrations.slack_threads_updated, integrations.slack_threads_by_conversation")
