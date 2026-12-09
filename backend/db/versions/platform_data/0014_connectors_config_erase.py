"""platform data: the node role may delete connector settings rows, so the org purge erases a removed organisation's"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_data_0014"
down_revision = "platform_data_0013"
branch_labels = None
depends_on = None
older_code_compatible = "only the node role gains DELETE on one table, under its row policy; older code never deletes from it"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE DELETE ON platform.connectors_config FROM pipeshub_node")
