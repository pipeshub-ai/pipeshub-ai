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


# migration_0002's keys are (owner_role, pod) and (consumer): two processes under one pod name, or one consumer's cursor in two epochs,
# do not fit them. The downgrade refuses rather than merge or delete a row, and names the rows.
_OLD_KEYS_FIT = """DO $do$
DECLARE clash text;
BEGIN
  SELECT string_agg(x, '; ') INTO clash FROM (
    SELECT 'migration.capture_heartbeat (owner_role, pod) ' || string_agg(format('(%s, %s)', owner_role, pod), ', ') AS x
      FROM (SELECT owner_role, pod FROM migration.capture_heartbeat GROUP BY 1, 2 HAVING count(*) > 1) h HAVING count(*) > 0
    UNION ALL
    SELECT 'migration.capture_cursor (consumer) ' || string_agg(format('%s', consumer), ', ')
      FROM (SELECT consumer FROM migration.capture_cursor GROUP BY 1 HAVING count(*) > 1) c HAVING count(*) > 0) d;
  IF clash IS NOT NULL THEN
    RAISE EXCEPTION 'migration_0002 holds one heartbeat row per (owner_role, pod) and one cursor row per consumer; these rows share one: %. '
      'To downgrade, stop graph write capture, then as the migrate login empty migration.capture_heartbeat and migration.capture_cursor, '
      'and downgrade again', clash USING ERRCODE = '55000';
  END IF;
END $do$"""


def _raw(sql: str) -> None:
    # unparsed, as run_sql: op.execute reads '::text' in a body as a bind parameter, and psycopg reads '%' as a placeholder once given one
    op.get_bind().connection.cursor().execute(sql)


def upgrade():
    run_sql(__file__)


def downgrade():
    _raw(_OLD_KEYS_FIT)
    stamp_0001, guard_0002, guard_exemption = _earlier_bodies()
    op.execute("DROP TRIGGER rollback_log_guard_statement ON migration.graph_rollback_log")
    op.execute("DELETE FROM kernel.internal_policies WHERE rel = 'migration.capture_heartbeat'::regclass AND polname = 'heartbeat_instance'")
    op.execute("DROP POLICY heartbeat_instance ON migration.capture_heartbeat")
    _raw(stamp_0001.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    _raw(guard_0002.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    _raw(guard_exemption)
    op.execute("GRANT DELETE ON migration.capture_heartbeat TO pipeshub_connectors, pipeshub_indexing, pipeshub_query")
    op.execute("GRANT INSERT, UPDATE ON migration.capture_cursor TO pipeshub_import")
    op.execute("ALTER TABLE migration.capture_heartbeat DROP CONSTRAINT capture_heartbeat_pkey, DROP COLUMN instance, ADD PRIMARY KEY (owner_role, pod)")
    op.execute("ALTER TABLE migration.capture_cursor DROP CONSTRAINT capture_cursor_pkey, DROP COLUMN epoch, ADD PRIMARY KEY (consumer)")
