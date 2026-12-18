"""platform: a queue delivery records its lane (its org and connector), so the claim can take every lane in turn"""
from alembic import op
from db.lib.ddl import ensure_index
from db.lib.run_sql import run_sql

revision = "platform_0024"
down_revision = "platform_0023"
branch_labels = None
depends_on = None
older_code_compatible = (
    "a nullable column earlier code neither reads nor writes, and an index it plans without; its deliveries have no lane and "
    "are claimed as one lane of their own"
)


def upgrade():
    run_sql(__file__)
    # in the upgrade's transaction: the table holds only what is waiting to run
    # the claim's walk: the distinct lanes of a group's open deliveries (a skip scan of this index), then the oldest of each
    ensure_index(op.get_bind(), "platform.queue_deliveries_lane",
                 "CREATE INDEX queue_deliveries_lane ON platform.queue_deliveries "
                 "(group_id, topic, (coalesce(lane_key, '')), message_id) WHERE status IN ('ready', 'claimed')")


def downgrade():
    op.execute("DROP INDEX IF EXISTS platform.queue_deliveries_lane")
    op.execute("ALTER TABLE platform.queue_deliveries DROP COLUMN lane_key")
