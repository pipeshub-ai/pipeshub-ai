"""kernel: check 99 accepts a vetted function's planner guard (enable_seqscan off, enable_indexscan and enable_bitmapscan on, all three)"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kernel_0025"
down_revision = "kernel_0024"
branch_labels = None
depends_on = None
older_code_compatible = "check 99 accepts one more set of settings; no function, table or privilege changes"

_HERE = Path(__file__).parent


def upgrade() -> None:
    run_sql(__file__)


def downgrade() -> None:
    # kernel_0024's view comes back: a function that still carries the planner guard is reported by check 99 again.
    k24 = (_HERE / "0024_bootstrap_admin.sql").read_text()
    view = k24[k24.index("CREATE OR REPLACE VIEW kernel.person_violations"):k24.index("CREATE OR REPLACE VIEW kernel.pin_violations")]
    op.get_bind().connection.cursor().execute(view)
