"""retrieval: the lexical search counts term rarity over only the points the caller may read -- the membership arms and (via the session-local idf stats the lexical leg sets) the scope-filter stamps -- so records a caller cannot read never shift the caller's own scores (GHSA-5m8p)"""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "retrieval_0017"
down_revision = "retrieval_0016"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of the lexical search with the same signature, grants, owner and settings; an unfiltered search "
                         "is unchanged and a filtered one scores term rarity over the admitted points, so older callers read the same columns")

SIG = "retrieval.search_sparse(smallint, bigint[], real[], text[], text[], text[], text[], text[], int)"


def upgrade():
    # The generated file creates the function and its registry row: the old ones go first, in this transaction.
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    run_vetted(__file__, "search_sparse")


def downgrade():
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    op.get_bind().connection.cursor().execute((Path(__file__).parent / "previous/search_sparse_retrieval_0012.sql").read_text(encoding="utf-8"))
