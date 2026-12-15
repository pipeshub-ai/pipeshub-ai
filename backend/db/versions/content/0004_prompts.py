"""content: the prompt library (prompts people save, and the ones published to their organisation)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "content_0004"
down_revision = "content_0003"
branch_labels = None
depends_on = ("platform_data_0003",)
older_code_compatible = "adds a table no older code reads or writes, with its own import grants and change-log trigger; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)
    op.execute("CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON content.prompts "
               "FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'content.prompts')")


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS docstore_change_log ON content.prompts")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'content.prompts'::regclass")
    op.execute("DROP TABLE content.prompts")
