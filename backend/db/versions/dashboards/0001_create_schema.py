"""dashboards: schema only (the tables follow)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "dashboards_0001"
down_revision = None
branch_labels = ("dashboards",)
depends_on = "kernel_0027"     # apply_rls gives the tables of this schema the write hold policies as well


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DROP SCHEMA dashboards")
