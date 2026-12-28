"""identity: a person's own instructions for the assistant"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0014"
down_revision = "identity_0013"
branch_labels = None
depends_on = None
older_code_compatible = "only adds a nullable column; older code never reads or writes it"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE identity.users DROP COLUMN IF EXISTS personal_instructions")
