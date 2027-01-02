"""dashboards: when the readers changed, who stopped the sharing, and an index to find what is shared with somebody"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "dashboards_0004"
down_revision = "dashboards_0003"
branch_labels = None
depends_on = None
older_code_compatible = "adds four nullable columns with no default and an index, and lets dashboard_hand_overs.user_id be NULL; older code never names the columns, its inserts and updates leave them NULL, and it only compares user_id with a person's id"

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
    # A hand-over without a name has no place in the older shape. The owner's rows are behind the row policies otherwise.
    op.execute("ALTER TABLE dashboards.dashboard_hand_overs NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM dashboards.dashboard_hand_overs WHERE user_id IS NULL")
    op.execute("ALTER TABLE dashboards.dashboard_hand_overs FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE dashboards.dashboard_hand_overs ALTER COLUMN user_id SET NOT NULL")
    op.execute("ALTER TABLE dashboards.dashboards DROP COLUMN shares_changed_at, DROP COLUMN sharing_stopped_by, DROP COLUMN sharing_stopped_at")
    op.execute("ALTER TABLE dashboards.dashboard_shares DROP COLUMN share_id")
    op.execute("DROP INDEX IF EXISTS dashboards.dashboard_shares_by_principal")
