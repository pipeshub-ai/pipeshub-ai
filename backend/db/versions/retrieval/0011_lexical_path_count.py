"""retrieval: the lexical search counts the reader's points arm by arm, so choosing how to score stops after the points it needs"""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "retrieval_0011"
down_revision = "retrieval_0010"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of the lexical search with the same signature, grants, owner and settings; the count that picks "
                         "the scoring path gives the same choice, so it returns the same points and scores to older callers")

SIG = "retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int)"


def upgrade():
    # The generated file creates the function and its registry row: the old ones go first, in this transaction.
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    run_vetted(__file__, "search_sparse")


def downgrade():
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    op.get_bind().connection.cursor().execute((Path(__file__).parent / "previous/search_sparse_retrieval_0010.sql").read_text(encoding="utf-8"))
