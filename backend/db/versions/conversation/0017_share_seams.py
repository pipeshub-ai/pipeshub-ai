"""conversation: a chat's share rows and members as reads see them (share_rows, session_members), defaults over its members"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0017"
down_revision = "conversation_0016"
branch_labels = None
depends_on = None
older_code_compatible = "adds a function and a view that older code never reads; no table, column or privilege it uses changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP VIEW conversation.session_members")
    op.execute("DROP FUNCTION conversation.share_rows(text, text)")
