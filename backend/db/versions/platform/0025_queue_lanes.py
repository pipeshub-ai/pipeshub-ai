"""platform: a queue delivery records its lane (its org and connector), so the claim can take every lane in turn"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "platform_0025"
down_revision = "platform_0024"
branch_labels = None
depends_on = None
older_code_compatible = (
    "a nullable column earlier code neither reads nor writes, and an index it plans without; its deliveries have no lane and "
    "are claimed as one lane of their own"
)
# nullable, no default: db.migrate adds it before the upgrade's transaction, so the index below is built online too (the queue
# can hold a backlog while the upgrade runs, and a build in the transaction would hold publish, claim and ack until the commit)
ONLINE_COLUMNS = [{"table": "platform.queue_deliveries", "name": "lane_key", "type": "text"}]
# the claim's walk: the distinct lanes of a group's open deliveries (a skip scan of this index), then the oldest of each
ONLINE_INDEXES = [{"table": "platform.queue_deliveries", "name": "queue_deliveries_lane",
                   "cols": "group_id, topic, (coalesce(lane_key, '')), message_id", "where": "status IN ('ready', 'claimed')"}]


def upgrade():
    run_sql(__file__)
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS platform.queue_deliveries_lane")
    op.execute("ALTER TABLE platform.queue_deliveries DROP COLUMN IF EXISTS lane_key")
