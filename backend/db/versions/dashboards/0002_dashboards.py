"""dashboards: the dashboards people save, their earlier versions, who reads them and who had them before"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "dashboards_0002"
down_revision = "dashboards_0001"
branch_labels = None
depends_on = ("platform_data_0003",)
older_code_compatible = "adds tables no older code reads or writes, with their own import grants and change-log triggers; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel::text LIKE 'dashboards.%'")
    op.execute("DROP TABLE dashboards.dashboard_hand_overs, dashboards.dashboard_shares, dashboards.dashboard_versions, dashboards.dashboards")
    op.execute("DROP DOMAIN dashboards.oid24")
