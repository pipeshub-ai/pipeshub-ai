"""conversation: a conversation's own memory switch (memory_on)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0016"
down_revision = "conversation_0015"
branch_labels = None
depends_on = None
older_code_compatible = "adds one nullable column with no default; older code never names it, and its inserts and updates leave it NULL"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE conversation.chat_sessions DROP COLUMN memory_on")
