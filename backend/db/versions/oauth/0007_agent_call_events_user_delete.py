"""oauth: the node role may delete a purged person's calls"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "oauth_0007"
down_revision = "oauth_0006"
branch_labels = None
depends_on = None
older_code_compatible = "only the node role gains one privilege on one table; older code never deletes there and keeps every privilege it had"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE DELETE ON oauth.agent_call_events FROM pipeshub_node")
