"""platform data: the import role's access to the memory tombstones the people's carrier writes (ADR-MEM-03 D4)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_data_0011"
down_revision = "platform_data_0010"
branch_labels = None
depends_on = ("harness_0012",)
older_code_compatible = "the import role's policy and privileges on one harness table; no application role changes and no existing column or function changes"

TABLE = "harness.memory_tombstones"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute(f"DROP POLICY IF EXISTS import_all ON {TABLE}")
    op.execute(f"UPDATE kernel.rls_registry SET import_access = false WHERE rel = '{TABLE}'::regclass")
    op.execute(f"REVOKE ALL ON {TABLE} FROM pipeshub_import")
