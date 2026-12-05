"""conversation: the reader check's closures of answer versions (answer_closures), and the index of shared rows"""
from alembic import op
from db.lib.ddl import ensure_index
from db.lib.run_sql import run_sql

revision = "conversation_0011"
down_revision = "conversation_0010"
branch_labels = None
depends_on = None
# Older code neither archives a share when it replaces an answer nor clears the asks of the version it replaced: a share made
# on PostgreSQL by this build would be lost, and old asks left open, by a regeneration that older code runs.
min_code_epoch = 11


def upgrade():
    run_sql(__file__)
    ensure_index(op.get_bind(), "conversation.chat_messages_share_marks",
                 "CREATE INDEX chat_messages_share_marks ON conversation.chat_messages (org_id, session_id) "
                 "WHERE jsonb_typeof(consent) = 'object' OR label_history @? '$[*].consent ? (@.type() == \"object\")'")


def downgrade():
    op.execute("DROP INDEX conversation.chat_messages_share_marks")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'conversation.answer_closures'::regclass")
    op.execute("DROP TABLE conversation.answer_closures")
