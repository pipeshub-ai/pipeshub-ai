"""conversation: when a session was deleted and when its sharing was revoked"""
from alembic import op
from db.lib.ddl import ensure_index
from db.lib.run_sql import run_sql

revision = "conversation_0007"
down_revision = "conversation_0006"
branch_labels = None
depends_on = None
older_code_compatible = "adds nullable columns without defaults and non-unique indexes; older code neither reads nor writes them"


def upgrade():
    run_sql(__file__)
    bind = op.get_bind()
    # The purge reads deleted sessions across organisations, oldest delete first.
    ensure_index(bind, "conversation.chat_sessions_purge",
                 "CREATE INDEX chat_sessions_purge ON conversation.chat_sessions (deleted_at, id) WHERE is_deleted")
    # An agent's live sessions in any member's history, for the clean-up of a deleted agent.
    ensure_index(bind, "conversation.chat_sessions_by_agent_key",
                 "CREATE INDEX chat_sessions_by_agent_key ON conversation.chat_sessions (org_id, agent_key) "
                 "WHERE agent_key IS NOT NULL AND NOT is_deleted")


def downgrade():
    op.execute("DROP INDEX conversation.chat_sessions_purge, conversation.chat_sessions_by_agent_key")
    op.execute("ALTER TABLE conversation.chat_sessions DROP COLUMN deleted_at, DROP COLUMN access_revoked_at")
