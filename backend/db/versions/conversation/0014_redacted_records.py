"""conversation: the records whose text a redaction removed (redacted_records)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0014"
down_revision = "conversation_0013"
branch_labels = None
depends_on = ("platform_data_0003",)
older_code_compatible = "adds a table no older code reads or writes, with its own import grants and change-log trigger; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)
    # After a move to PostgreSQL, the reverse follower writes a changed row back to MongoDB, so a rollback keeps it.
    op.execute("CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON conversation.redacted_records "
               "FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'conversation.redacted_records')")


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS docstore_change_log ON conversation.redacted_records")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'conversation.redacted_records'::regclass")
    op.execute("DROP TABLE conversation.redacted_records")
