"""retrieval: a lexical search with a scope takes its term rarity from the points of that scope (the arms and the narrowing list among its
arguments, the stamps, owner and partition its caller sets for the transaction), and without one from the collection, as before

A scope of up to 200 to 5,000 points (the more terms in the query, the fewer) is counted whole; of a larger one the first points in group key
order stand for it, so the points counted do not grow with the scope. The body reads what the tables already hold: no table, index or stored row changes."""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "retrieval_0017"
down_revision = "retrieval_0016"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of the lexical search with the same signature, grants, owner and settings, so older callers read the same "
                         "columns; a caller that makes no settings gets the scoped count for its arms and narrowing list alone")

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
