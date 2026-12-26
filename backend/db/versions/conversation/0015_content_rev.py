"""conversation: a message's content revision (content_rev)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0015"
down_revision = "conversation_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds one nullable column with no default; older code never names it, and its inserts and updates leave it NULL"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE conversation.chat_messages DROP COLUMN content_rev")
