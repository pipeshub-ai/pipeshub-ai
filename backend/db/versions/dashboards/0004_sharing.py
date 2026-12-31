"""dashboards: when the readers changed, who stopped the sharing, and an index to find what is shared with somebody"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "dashboards_0004"
down_revision = "dashboards_0003"
branch_labels = None
depends_on = None
older_code_compatible = "adds three nullable columns with no default and an index; older code never names the columns, and its inserts and updates leave them NULL"

# Somebody's list of dashboards holds those shared with them: they are found by their id, not by reading every share of the org.
ONLINE_INDEXES = [
    {"table": "dashboards.dashboard_shares", "name": "dashboard_shares_by_principal", "cols": "org_id, principal_type, principal_id"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE dashboards.dashboards DROP COLUMN shares_changed_at, DROP COLUMN sharing_stopped_by, DROP COLUMN sharing_stopped_at")
    op.execute("DROP INDEX IF EXISTS dashboards.dashboard_shares_by_principal")
