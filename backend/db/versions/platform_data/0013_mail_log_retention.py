"""platform data: the node role may delete its organisation's mail log entries, for the janitor's retention task"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_data_0013"
down_revision = "platform_data_0012"
branch_labels = None
depends_on = None
older_code_compatible = "only adds DELETE for the node role on one table; older code never deletes from it and keeps every privilege it had"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE DELETE ON platform.mail_log FROM pipeshub_node")
