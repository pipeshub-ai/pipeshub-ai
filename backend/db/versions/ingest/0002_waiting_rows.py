"""ingest: the addresses of an entry that wait for their person (accounts on hold, addresses used before)"""
from alembic import op
from db.lib.keep_rows import refuse_while_rows
from db.lib.run_sql import run_sql

revision = "ingest_0002"
down_revision = "ingest_0001"
branch_labels = None
depends_on = None
older_code_compatible = "adds a table that no older code reads or writes; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    refuse_while_rows(revision, "ingest.ingest_waiting", "who still waits for access to an entry")
    # Each revision of a downgrade commits on its own: without this look `ingest@base` would drop this table and then stop at
    # ingest_0001, half way down.
    for table in ("ingest_ledger", "ingest_details", "ingest_sessions", "ingest_uploads"):
        refuse_while_rows(revision, f"ingest.{table}", "what the custom sources were sent, in the revision below")
    op.execute("DROP TABLE ingest.ingest_waiting")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)")
