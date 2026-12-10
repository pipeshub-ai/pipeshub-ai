"""Month partitions of platform.notifications and platform.mail_log (``python -m db.maintain monthly``, and once a day in the placement worker).

The migration creates the previous month and the next three (platform_data_0001); this job keeps that window moving and drops months past retention. A row
whose month has no partition lands in the DEFAULT partition, and PostgreSQL then refuses to attach that month ("updated partition constraint for default
partition would be violated by some row"): such a month is reported as blocked, and only ``split_default`` (an explicit operator step: it moves rows under an
ACCESS EXCLUSIVE lock on the table) gives it a partition.

Row security is forced on every partition, so the owner sees no rows through a plain SELECT. Each step that must know whether a partition holds rows turns
FORCE off inside its own transaction and either commits a DROP of that partition or rolls back, as ``placement._place`` does for an orphan leaf.
"""
import os
import re
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

TABLES = ("notifications", "mail_log")
# notifications: the Node TTL sweeper deletes rows after 30 days (NOTIFICATION_RETENTION_DAYS); the mail log is kept for 90
KEEP_DAYS = {"notifications": 30, "mail_log": 90}
KEEP_ENV = {"notifications": "MAINTAIN_NOTIFICATIONS_DAYS", "mail_log": "MAINTAIN_MAIL_LOG_DAYS"}
SPLIT_MAX_ROWS = 1_000_000
_CHECK_VIOLATION = "23514"
_LEAF = re.compile(r"_y(\d{4})m(\d{2})$")


def _root(table: str) -> str:
    if table not in TABLES:
        raise ValueError(f"{table} is not a month-partitioned platform table")
    return f"platform.{table}"


def _month(first: date, n: int) -> date:
    y, m = divmod(first.year * 12 + first.month - 1 + n, 12)
    return date(y, m + 1, 1)


def leaf_name(table: str, month: date) -> str:
    return f"platform.{table}_y{month:%Y}m{month:%m}"


def _bounds(lo: date) -> str:
    return f"FROM ('{lo:%Y-%m-%d} 00:00:00+00') TO ('{_month(lo, 1):%Y-%m-%d} 00:00:00+00')"


def _this_month(now: datetime | None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().replace(day=1)


def keep_days_from_env() -> dict[str, int]:
    """The retention of each table for the automatic pass (``MAINTAIN_NOTIFICATIONS_DAYS``, ``MAINTAIN_MAIL_LOG_DAYS``)."""
    out = {}
    for table, var in KEEP_ENV.items():
        raw = os.environ.get(var, "")
        if raw and not (raw.isdigit() and int(raw) >= 1):
            raise ValueError(f"{var} must be a whole number of days (1 or more), got {raw!r}")
        out[table] = int(raw) if raw else KEEP_DAYS[table]
    return out


def split_max_rows() -> int:
    raw = os.environ.get("MAINTAIN_SPLIT_DEFAULT_MAX_ROWS", "")
    if raw and not raw.isdigit():
        raise ValueError(f"MAINTAIN_SPLIT_DEFAULT_MAX_ROWS must be a whole number of rows, got {raw!r}")
    return int(raw) if raw else SPLIT_MAX_ROWS


def exists(owner: Connection, table: str) -> bool:
    return bool(owner.exec_driver_sql("SELECT to_regclass(%s) IS NOT NULL", (_root(table),)).scalar())


def month_leaves(owner: Connection, table: str) -> list[tuple[str, date]]:
    """The attached month partitions of ``table`` with their first day, oldest first. The DEFAULT partition is not one."""
    rows = owner.exec_driver_sql(
        "SELECT n.nspname || '.' || c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE i.inhparent = %s::regclass",
        (_root(table),)).all()
    out = []
    for (leaf,) in rows:
        if ym := _LEAF.search(leaf):
            out.append((leaf, date(int(ym[1]), int(ym[2]), 1)))
    return sorted(out, key=lambda x: x[1])


def _attached(owner: Connection, leaf: str) -> bool:
    return bool(owner.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = to_regclass(%s))", (leaf,)).scalar())


def _new_leaf(owner: Connection, root: str, leaf: str) -> None:
    owner.exec_driver_sql(f"CREATE TABLE {leaf} (LIKE {root} INCLUDING ALL EXCLUDING IDENTITY)")


def ensure_months(owner: Connection, table: str, ahead: int = 3, now: datetime | None = None) -> tuple[list[str], list[str]]:
    """Give ``table`` a partition for the previous month through ``ahead`` months from now. Each month is one transaction (create, secure, attach), so a
    failure leaves no table behind. Returns (created, blocked): a blocked month has rows in the DEFAULT partition, or an unattached table of its name exists."""
    root, first = _root(table), _this_month(now)
    created, blocked = [], []
    for n in range(-1, ahead + 1):
        lo = _month(first, n)
        leaf = leaf_name(table, lo)
        if _attached(owner, leaf):
            continue
        owner.exec_driver_sql("BEGIN")
        try:
            owner.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            if owner.exec_driver_sql("SELECT to_regclass(%s) IS NOT NULL", (leaf,)).scalar():
                owner.exec_driver_sql("ROLLBACK")
                blocked.append(leaf)
                continue
            _new_leaf(owner, root, leaf)
            owner.exec_driver_sql("SELECT kernel.apply_rls_partition(%s::regclass, %s::regclass)", (leaf, root))
            owner.exec_driver_sql(f"ALTER TABLE {root} ATTACH PARTITION {leaf} FOR VALUES {_bounds(lo)}")
            owner.exec_driver_sql("COMMIT")
            created.append(leaf)
        except DBAPIError as exc:
            owner.exec_driver_sql("ROLLBACK")
            if getattr(exc.orig, "sqlstate", None) != _CHECK_VIOLATION:
                raise
            blocked.append(leaf)
        except BaseException:
            owner.exec_driver_sql("ROLLBACK")
            raise
    return created, blocked


def split_default(owner: Connection, table: str, *, max_rows: int) -> tuple[list[str], int]:
    """Move the rows of the DEFAULT partition into month partitions, in one transaction that holds an ACCESS EXCLUSIVE lock on ``table`` (its readers and
    writers wait). Returns (partitions created, rows moved); refuses, changing nothing, when the DEFAULT partition holds more than ``max_rows`` rows: then
    it returns ([], rows)."""
    root = _root(table)
    default, old = f"{root}_def", f"{table}_def_split"
    owner.exec_driver_sql("BEGIN")
    try:
        owner.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        owner.exec_driver_sql(f"LOCK TABLE {root} IN ACCESS EXCLUSIVE MODE")
        owner.exec_driver_sql(f"ALTER TABLE {default} NO FORCE ROW LEVEL SECURITY")
        rows = owner.exec_driver_sql(f"SELECT count(*) FROM {default}").scalar()
        if rows == 0 or rows > max_rows:
            owner.exec_driver_sql("ROLLBACK")
            return [], rows
        months = [m for (m,) in owner.exec_driver_sql(
            f"SELECT DISTINCT date_trunc('month', created_at AT TIME ZONE 'UTC')::date FROM {default} ORDER BY 1").all()]
        leaves = [leaf_name(table, m) for m in months]
        for leaf in leaves:
            if owner.exec_driver_sql("SELECT to_regclass(%s) IS NOT NULL", (leaf,)).scalar():
                raise RuntimeError(f"{leaf} already exists and the DEFAULT partition holds rows of its month: inspect it first")
        cols = owner.exec_driver_sql(
            "SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
            (root,)).scalar()
        owner.exec_driver_sql(f"ALTER TABLE {root} DETACH PARTITION {default}")
        owner.exec_driver_sql(f"ALTER TABLE {default} RENAME TO {old}")
        for m, leaf in zip(months, leaves):
            _new_leaf(owner, root, leaf)
            owner.exec_driver_sql(f"INSERT INTO {leaf} ({cols}) SELECT {cols} FROM platform.{old} "
                                  f"WHERE created_at >= '{m:%Y-%m-%d} 00:00:00+00' AND created_at < '{_month(m, 1):%Y-%m-%d} 00:00:00+00'")
            owner.exec_driver_sql("SELECT kernel.apply_rls_partition(%s::regclass, %s::regclass)", (leaf, root))
            owner.exec_driver_sql(f"ALTER TABLE {root} ATTACH PARTITION {leaf} FOR VALUES {_bounds(m)}")
        owner.exec_driver_sql(f"DROP TABLE platform.{old}")
        _new_leaf(owner, root, default)
        owner.exec_driver_sql("SELECT kernel.apply_rls_partition(%s::regclass, %s::regclass)", (default, root))
        owner.exec_driver_sql(f"ALTER TABLE {root} ATTACH PARTITION {default} DEFAULT")
        owner.exec_driver_sql("COMMIT")
    except BaseException:
        owner.exec_driver_sql("ROLLBACK")
        raise
    return leaves, rows


def past_retention(owner: Connection, table: str, keep_days: int, now: datetime | None = None) -> list[str]:
    """The month partitions whose month ended at least ``keep_days`` ago. The previous month is never one: ``ensure_months`` would create it again."""
    now = now or datetime.now(timezone.utc)
    cutoff, floor = now - timedelta(days=keep_days), _month(_this_month(now), -1)
    return [leaf for leaf, lo in month_leaves(owner, table)
            if lo < floor and datetime.combine(_month(lo, 1), time(), timezone.utc) <= cutoff]


def drop_months(owner: Connection, leaves: list[str], *, with_rows: bool = False) -> tuple[list[str], list[str]]:
    """Drop month partitions, each in its own transaction. Without ``with_rows`` a partition that holds a row is kept. Returns (dropped, kept)."""
    dropped, kept = [], []
    for leaf in leaves:
        if not _LEAF.search(leaf) or not leaf.startswith("platform."):
            raise ValueError(f"{leaf} is not a month partition")
        owner.exec_driver_sql("BEGIN")
        try:
            owner.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
            owner.exec_driver_sql(f"ALTER TABLE {leaf} NO FORCE ROW LEVEL SECURITY")
            if not with_rows and owner.exec_driver_sql(f"SELECT EXISTS (SELECT 1 FROM {leaf})").scalar():
                owner.exec_driver_sql("ROLLBACK")
                kept.append(leaf)
                continue
            owner.exec_driver_sql(f"DROP TABLE {leaf}")
            owner.exec_driver_sql("COMMIT")
            dropped.append(leaf)
        except BaseException:
            owner.exec_driver_sql("ROLLBACK")
            raise
    return dropped, kept
