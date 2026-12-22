"""conversation: the tools a turn ran without (unavailable_tools)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0009"
down_revision = "conversation_0008"
branch_labels = None
depends_on = None
older_code_compatible = ("adds one column with a constant default; older code never names it, "
                         "and its inserts and updates use the default")


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE conversation.chat_messages DROP COLUMN unavailable_tools")
