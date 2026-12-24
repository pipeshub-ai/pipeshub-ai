"""conversation: whether each citation's source still says what it quotes (citation_verifications)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "conversation_0021"
down_revision = "conversation_0020"
branch_labels = None
depends_on = ("platform_data_0003",)
older_code_compatible = "adds a table no older code reads or writes, with its own import grants and change-log trigger; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)
    # After a move to PostgreSQL, the reverse follower writes a changed row back to MongoDB, so a rollback keeps it.
    op.execute("CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON conversation.citation_verifications "
               "FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'conversation.citation_verifications')")


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS docstore_change_log ON conversation.citation_verifications")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'conversation.citation_verifications'::regclass")
    op.execute("DROP TABLE conversation.citation_verifications")
