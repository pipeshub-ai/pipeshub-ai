"""retrieval: the lexical search ranks equal scores by point id at every cut, so which of a tie it returns does not follow the write order"""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "retrieval_0012"
down_revision = "retrieval_0011"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of the lexical search with the same signature, grants, owner and settings; it returns the same "
                         "points and scores except which of a tie at the leg's cut it keeps, so older callers read the same columns")

SIG = "retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int)"


def upgrade():
    # The generated file creates the function and its registry row: the old ones go first, in this transaction.
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    run_vetted(__file__, "search_sparse")


def downgrade():
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    op.get_bind().connection.cursor().execute((Path(__file__).parent / "previous/search_sparse_retrieval_0011.sql").read_text(encoding="utf-8"))
