"""retrieval: the rows of a collection marked deleting are deleted after a grace, and then its catalog row"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql
from db.lib.vetted import run_vetted

revision = "retrieval_0009"
down_revision = "retrieval_0008"
branch_labels = None
depends_on = None
older_code_compatible = ("adds nullable columns and jobs functions, and replaces the body of collection_mark_deleting with the same "
                         "signature and answer; older code only reads status and never reads deleting_since or purged_at")

MARK = "retrieval.collection_mark_deleting(text)"
NEW = ("retrieval.collection_purge_due(int)", "retrieval.collection_purge_mark(smallint, int)", "retrieval.sweep_purged_collections()")


def upgrade():
    run_sql(__file__)
    # The generated file creates the function and its registry row: the old ones go first, in this transaction.
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{MARK}'::regprocedure")
    op.execute(f"DROP FUNCTION {MARK}")
    run_vetted(__file__, "collection_mark_deleting", "collection_purge_due", "collection_purge_mark", "sweep_purged_collections")


def downgrade():
    for sig in (*NEW, MARK):
        op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{sig}'::regprocedure")
        op.execute(f"DROP FUNCTION {sig}")
    op.get_bind().connection.cursor().execute(
        (Path(__file__).parent / "previous/collection_mark_deleting_retrieval_0008.sql").read_text(encoding="utf-8"))
    op.execute("REVOKE DELETE ON retrieval.collections FROM pipeshub_vetted_retrieval")
    op.execute("UPDATE kernel.rls_registry SET vetted_delete = false WHERE rel = 'retrieval.collections'::regclass")
    op.execute("DELETE FROM kernel.lock_keys WHERE class_id = 7367")
    op.execute("ALTER TABLE retrieval.collections DROP COLUMN purged_at, DROP COLUMN deleting_since")
