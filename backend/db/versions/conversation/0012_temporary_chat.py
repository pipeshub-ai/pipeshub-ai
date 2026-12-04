"""conversation: temporary chats are hidden from history and expire"""
from alembic import op
from db.lib.ddl import ensure_index
from db.lib.run_sql import run_sql

revision = "conversation_0012"
down_revision = "conversation_0011"
branch_labels = None
depends_on = None
older_code_compatible = "adds is_temporary and expires_at with defaults; older code never names them"


def upgrade():
    run_sql(__file__)
    bind = op.get_bind()
    # The chat lifecycle step's indexes, for a database that took this step as 0007 and never ran that one (ensure_index leaves them if present).
    ensure_index(bind, "conversation.chat_sessions_purge",
                 "CREATE INDEX chat_sessions_purge ON conversation.chat_sessions (deleted_at, id) WHERE is_deleted")
    ensure_index(bind, "conversation.chat_sessions_by_agent_key",
                 "CREATE INDEX chat_sessions_by_agent_key ON conversation.chat_sessions (org_id, agent_key) "
                 "WHERE agent_key IS NOT NULL AND NOT is_deleted")
    ensure_index(
        bind,
        "conversation.chat_sessions_temporary_expiry",
        "CREATE INDEX chat_sessions_temporary_expiry ON conversation.chat_sessions (expires_at) "
        "WHERE is_temporary AND expires_at IS NOT NULL",
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS conversation.chat_sessions_temporary_expiry")
    op.execute(
        "ALTER TABLE conversation.chat_sessions DROP COLUMN IF EXISTS expires_at, DROP COLUMN IF EXISTS is_temporary"
    )
