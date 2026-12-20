"""conversation: a person's own chats in one project, and a project's chats others may read, newest first, for the two sections of a project's list"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "conversation_0016"
down_revision = "conversation_0015"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# "Your chats" reads its page and count through the first: only the caller's chats in the project. The owner index
# reads every chat of theirs newer than the page, in any project, and the project index every chat in the project. The
# shared section reads the caller's own shared or project-readable chats through the second, not every private one,
# and a project's shared or project-readable chats through the third, which holds no private chat.
ONLINE_INDEXES = [
    {"table": "conversation.chat_sessions", "name": "chat_sessions_owner_project",
     "cols": "org_id, user_id, project_id, last_activity_at DESC NULLS LAST, id DESC",
     "where": "project_id IS NOT NULL AND NOT is_deleted"},
    {"table": "conversation.chat_sessions", "name": "chat_sessions_owner_project_shared",
     "cols": "org_id, user_id, project_id, last_activity_at DESC NULLS LAST, id DESC",
     "where": "project_id IS NOT NULL AND NOT is_deleted AND (is_shared OR project_visibility = 'project')"},
    {"table": "conversation.chat_sessions", "name": "chat_sessions_project_shared",
     "cols": "org_id, project_id, last_activity_at DESC NULLS LAST, id DESC",
     "where": "project_id IS NOT NULL AND NOT is_deleted AND (is_shared OR project_visibility = 'project')"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS conversation.{ix['name']}")
