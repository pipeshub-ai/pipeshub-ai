"""retrieval: when a memory point's part was said (epoch ms) as a column of its row, so a memory search filters on a time range by it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "retrieval_0014"
down_revision = "retrieval_0013"
branch_labels = None
depends_on = None
older_code_compatible = ("adds a nullable column and a partial index on it; older writers never name the column, which stays NULL on their rows, "
                         "and older reads never select it, so every statement of an older build plans and answers as before")

# nullable, no default: db.migrate adds it before the upgrade's transaction, so that the index below is built online too
ONLINE_COLUMNS = [{"table": "retrieval.points", "name": "said_at", "type": "bigint"}]
# One partition's points by when they were said: a memory search's time filter, and a scroll of a period. Rows without the value are in it
# too: a search finds a partition's rows written before the column (or by an older build) by "said_at IS NULL", then reads their payload.
ONLINE_INDEXES = [{"table": "retrieval.points", "name": "points_memory_said_at", "cols": "org_id, collection_id, partition_key, said_at",
                   "where": "partition_key IS NOT NULL"}]


def upgrade():
    run_sql(__file__)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS retrieval.points_memory_said_at")
    op.execute("ALTER TABLE retrieval.points DROP COLUMN said_at")
