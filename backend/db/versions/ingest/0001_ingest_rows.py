"""ingest: the rows a custom source keeps beside the graph (versions, deletes, access state, sync sessions, uploads)"""
from alembic import op
from db.lib.keep_rows import refuse_while_rows
from db.lib.run_sql import run_sql

revision = "ingest_0001"
down_revision = None
branch_labels = ("ingest",)
depends_on = "kernel_0026"
older_code_compatible = "creates a new schema that no older code reads or writes; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    for table in ("ingest_ledger", "ingest_details", "ingest_sessions", "ingest_uploads"):
        refuse_while_rows(revision, f"ingest.{table}", "what the custom sources were sent (versions, access lists, sessions, uploads)")
    op.execute("DROP TABLE ingest.ingest_ledger, ingest.ingest_details, ingest.ingest_sessions, ingest.ingest_uploads")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)")
    op.execute("DROP SCHEMA ingest")
