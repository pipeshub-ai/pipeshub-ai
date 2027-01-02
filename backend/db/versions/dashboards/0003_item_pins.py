"""dashboards: what a person has pinned, one row for each person and item"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "dashboards_0003"
down_revision = "dashboards_0002"
branch_labels = None
depends_on = ("kernel_0027", "platform_data_0003")     # the row policies with the write hold; the change log of the document store
older_code_compatible = "adds a table no older code reads or writes, with its own import grants and change-log trigger; no existing table, column, privilege or function changes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel::text = 'dashboards.item_pins'")
    op.execute("DROP TABLE dashboards.item_pins")
