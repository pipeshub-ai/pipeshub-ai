"""integrations: Slack thread links lapse and go with their conversation"""
from alembic import op
from db.lib.ddl import ensure_index
from db.lib.run_sql import run_sql

revision = "integrations_0004"
down_revision = "integrations_0003"
branch_labels = None
depends_on = None
older_code_compatible = "grants the jobs role access and adds non-unique indexes; older code is unaffected"


def upgrade():
    run_sql(__file__)
    bind = op.get_bind()
    ensure_index(bind, "integrations.slack_threads_updated",
                 "CREATE INDEX slack_threads_updated ON integrations.slack_threads (updated_at)")
    ensure_index(bind, "integrations.slack_threads_by_conversation",
                 "CREATE INDEX slack_threads_by_conversation ON integrations.slack_threads (org_id, conversation_id)")


def downgrade():
    op.execute("DROP INDEX integrations.slack_threads_updated, integrations.slack_threads_by_conversation")
    op.execute("REVOKE ALL ON integrations.slack_threads FROM pipeshub_jobs")
    op.execute("SELECT kernel.apply_rls('integrations.slack_threads', 'org')")
