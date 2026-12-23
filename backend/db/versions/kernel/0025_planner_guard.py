"""kernel: check 99 accepts a vetted function's planner guard (enable_seqscan off, enable_indexscan and enable_bitmapscan on, all three)
when its registry row opted in (function_registry.planner_guard, set by kernel.set_planner_guard)"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kernel_0025"
down_revision = "kernel_0024"
branch_labels = None
depends_on = None
older_code_compatible = ("check 99 accepts one more set of settings, only for an opted-in function; the new registry column defaults to "
                         "false and the new function is one no earlier code calls")

_HERE = Path(__file__).parent


def upgrade() -> None:
    run_sql(__file__)


def downgrade() -> None:
    # kernel_0024's view comes back: a function that still carries the planner guard is reported by check 99 again.
    k24 = (_HERE / "0024_bootstrap_admin.sql").read_text()
    view = k24[k24.index("CREATE OR REPLACE VIEW kernel.person_violations"):k24.index("CREATE OR REPLACE VIEW kernel.pin_violations")]
    cur = op.get_bind().connection.cursor()
    cur.execute(view)
    cur.execute("DROP FUNCTION kernel.set_planner_guard(regprocedure, boolean)")
    cur.execute("ALTER TABLE kernel.function_registry DROP COLUMN planner_guard")
