"""conversation: the live agent chats still in a project, by id, for the start-up move-out"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "conversation_0015"
down_revision = "conversation_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# Every start pages the live agent chats in a project by id (`listAgentSessionsInProjects`), across organisations; none should
# be there once they are moved out, so the index is empty and a page reads nothing. Without it a page scans every agent chat.
ONLINE_INDEXES = [
    {"table": "conversation.chat_sessions", "name": "chat_sessions_agent_in_project", "cols": "id",
     "where": "session_type = 'agent' AND project_id IS NOT NULL AND NOT is_deleted"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS conversation.{ix['name']}")
