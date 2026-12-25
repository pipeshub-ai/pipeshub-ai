"""graph: a record's resolved values, a nullable column of graph.nodes outside doc (not covered by the attrRev trigger)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "graph_0048"
down_revision = "graph_0047"
branch_labels = None
depends_on = None
older_code_compatible = "only adds a nullable column with no default; older code names its columns, never reads it and writes doc alone, which keeps it"
# graph.nodes is read and written by every service: db.migrate adds the column before the upgrade's transaction (a catalog change under a short lock
# timeout, committed at once), so the transaction does not hold the table's exclusive lock until it commits. Readers still queue behind each attempt (up to
# 2 s), and a reader holding the table past the retries (about 7.5 s) fails the upgrade; a later run completes it
ONLINE_COLUMNS = [{"table": "graph.nodes", "name": "rv", "type": "jsonb"}]


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE graph.nodes DROP COLUMN IF EXISTS rv")
