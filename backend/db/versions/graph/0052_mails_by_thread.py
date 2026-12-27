"""graph: a mail's thread is looked up by its threadId, by a seek index and its vetted read, which row-level security cannot serve from the index of a
plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0052"
down_revision = "graph_0051"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a read function; older code does not call it"

# As graph_0018: a 4-byte hash of the key, then id, so an entry is never wider than the row's primary-key entry and a page from a cursor reads a page.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_mail_thread_seek", "cols": "org_id, hashtext(doc->>'threadId'), id", "where": "coll = 'mails'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, "mails_by_thread")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.mails_by_thread(text, text[], jsonb[], boolean, text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_mail_thread_seek")
