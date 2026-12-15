"""retrieval: a memory point's partition, owner, item id and status as columns of its row, so the memory index searches, filters and deletes by them"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "retrieval_0012"
down_revision = "retrieval_0011"
branch_labels = None
depends_on = None
older_code_compatible = ("adds four nullable columns and a partial index on them; older writers never name the columns, which stay NULL on their "
                         "rows, and older reads never select them, so every statement of an older build plans and answers as before")

# nullable, no default: db.migrate adds them before the upgrade's transaction, so that the index below is built online too
ONLINE_COLUMNS = [{"table": "retrieval.points", "name": name, "type": "text"}
                  for name in ("partition_key", "owner_id", "item_id", "item_status")]
# The memory collection's points of one owner, then by item: per-owner reconciliation, the owner sweep and deletes by item filter on them.
ONLINE_INDEXES = [{"table": "retrieval.points", "name": "points_memory", "cols": "org_id, collection_id, owner_id, item_id",
                   "where": "owner_id IS NOT NULL"}]


def upgrade():
    run_sql(__file__)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS retrieval.{ix['name']}")
    for name in ("item_status", "item_id", "owner_id", "partition_key"):
        op.execute(f"ALTER TABLE retrieval.points DROP COLUMN {name}")
