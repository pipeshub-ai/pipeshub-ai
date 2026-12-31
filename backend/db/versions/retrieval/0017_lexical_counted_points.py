"""retrieval: a lexical search that weighs a term over the points it is given (search_sparse_counted), so its order depends only on what the search may read"""
from alembic import op
from db.lib.vetted import run_vetted

revision = "retrieval_0017"
down_revision = "retrieval_0016"
branch_labels = None
depends_on = None


def upgrade():
    # search_sparse stays: a build from before this revision calls it
    run_vetted(__file__, "search_sparse_counted")


def downgrade():
    op.execute("DELETE FROM kernel.function_registry WHERE proc = "
               "'retrieval.search_sparse_counted(smallint, bigint[], real[], text[], text[], text[], text[], text[], int, bigint[])'::regprocedure")
    op.execute("DROP FUNCTION retrieval.search_sparse_counted(smallint, bigint[], real[], text[], text[], text[], text[], text[], int, bigint[])")
