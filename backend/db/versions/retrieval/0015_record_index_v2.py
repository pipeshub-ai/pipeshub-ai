"""retrieval: the record index, one row per record of an org with its resolved attributes and its scope, written under a fence"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "retrieval_0015"
down_revision = "retrieval_0014"
branch_labels = None
depends_on = None
older_code_compatible = ("adds a new table that older code never names; nothing that exists is changed, so older writers and readers "
                         "of the other retrieval tables run as before")


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'retrieval.record_index_v2'::regclass")
    op.execute("DROP TABLE IF EXISTS retrieval.record_index_v2")
