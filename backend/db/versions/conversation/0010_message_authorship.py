"""conversation: message authorship, removal and change stamps (rev, change_rev, removed_at/by, author, requester)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0010"
down_revision = "conversation_0009"
branch_labels = None
depends_on = None
# Older code reads every row: it would show a removed row as an empty message and ignore who asked an answer.
min_code_epoch = 10


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE conversation.chat_messages DROP COLUMN in_reply_to, DROP COLUMN requested_by, "
               "DROP COLUMN author_user_id, DROP COLUMN removed_by, DROP COLUMN removed_at, DROP COLUMN change_rev")
    op.execute("ALTER TABLE conversation.chat_sessions DROP COLUMN failed_run_by, DROP COLUMN rev")
