"""migration: who may write the graph write capture, and when: a heartbeat row the database numbers and no service deletes, the copy's
cursor per epoch written by the migrate role alone, intents and markers recorded only while capture is armed at their epoch, and no
capture or rollback log row from the restore role"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "migration_0003"
down_revision = "migration_0002"
branch_labels = None
depends_on = None
older_code_compatible = ("no build writes, arms or acks the capture tables outside tests; capture is off on every install and this revision "
                         "refuses to run otherwise; the restore role and the graph writers lose only writes no build makes")

_DIR = Path(__file__).parent


def _earlier_bodies() -> tuple[str, str, str]:
    """0001's stamp, 0002's guard and its exemption (its body hash), read only by a downgrade: an edit that breaks a pattern then
    fails the downgrade, not every migrate run."""
    _0001 = (_DIR / "0001_graph_capture.sql").read_text(encoding="utf-8")
    _0002 = (_DIR / "0002_graph_rollback_log.sql").read_text(encoding="utf-8")
    return (re.search(r"^CREATE FUNCTION migration\.capture_stamp\(\).*?^END \$fn\$;", _0001, re.S | re.M).group(0),
            re.search(r"^CREATE FUNCTION migration\.rollback_log_guard\(\).*?^END \$fn\$;", _0002, re.S | re.M).group(0),
            re.search(r"^SELECT kernel\.exempt_trigger\('migration\.rollback_log_guard\(\)'.*?'security-review'\);", _0002, re.S | re.M).group(0))


def _raw(sql: str) -> None:
    # unparsed: a function body holds text like '::text', which op.execute reads as a bind parameter
    op.get_bind().exec_driver_sql(sql)


def upgrade():
    run_sql(__file__)


def downgrade():
    stamp_0001, guard_0002, guard_exemption = _earlier_bodies()
    _raw(stamp_0001.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    _raw(guard_0002.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    _raw(guard_exemption)
    op.execute("GRANT DELETE ON migration.capture_heartbeat TO pipeshub_connectors, pipeshub_indexing, pipeshub_query")
    op.execute("GRANT INSERT, UPDATE ON migration.capture_cursor TO pipeshub_import")
    op.execute("ALTER TABLE migration.capture_heartbeat DROP CONSTRAINT capture_heartbeat_pkey, DROP COLUMN instance, ADD PRIMARY KEY (owner_role, pod)")
    op.execute("ALTER TABLE migration.capture_cursor DROP CONSTRAINT capture_cursor_pkey, DROP COLUMN epoch, ADD PRIMARY KEY (consumer)")
