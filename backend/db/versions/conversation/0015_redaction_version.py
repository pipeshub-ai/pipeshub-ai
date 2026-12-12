"""conversation: the version a record's redaction finished at (redacted_records.version, done_at), and the request that reached it last (request)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0015"
down_revision = "conversation_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds three nullable columns no older code reads; older code's inserts leave them NULL, which reads as unfinished"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE conversation.redacted_records DROP COLUMN request, DROP COLUMN done_at, DROP COLUMN version")
