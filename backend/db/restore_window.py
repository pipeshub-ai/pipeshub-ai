"""Restore windows: ``python -m db.restore_window open --org <id> [--hours N] | sequences | close [--abandon]``.

A logical restore inserts as ``pipeshub_restore``, a NOLOGIN role that holds INSERT only, and only for rows of the one org
whose window is open (``kernel.restore_window``; the INSERT policy calls ``kernel.restore_allows``). The window is
maintenance mode: opening it switches the application logins off and disconnects them, refuses unless that org
has no rows yet, and gives the restore role a login that expires by itself (VALID UNTIL). Global tables are not
restorable by this role; they load through the vetted import functions. Sequences are set afterwards by the
migrator from the restored data (the restore role cannot call setval), and ``close`` refuses until that happened.

Credentials (environment): ``PG_ADMIN_URL`` (CREATEROLE: switches logins), ``PG_MIGRATE_URL`` (owns the window row),
``PG_BACKUP_URL`` (reads the rows ``kernel.backup_allows`` admits, all of them here, to prove emptiness and to find the org tables'
sequence maxima, which the migrator reads for global tables;
an org it may not read is refused, not taken as empty), ``PG_RESTORE_PASSWORD``
(the restore login's password for this window). ``export [--org <id>] --dir <d>`` (migrate and backup credentials) writes, into a new or
empty directory, one CSV per table that holds that org's rows, with ONLY those rows; ``load [--org <id>] --dir <d>`` (``PG_RESTORE_URL``) inserts them in key order and refuses,
loudly and before inserting, a file holding another org's rows: a multi-row INSERT with one foreign row is rejected whole by the database.
A listed table this database does not have is skipped while its file is empty and refused once it holds rows. The graph store move's
bookkeeping (schema ``migration``) is never exported, loaded or checked for emptiness (an older export's is skipped unread); ``sequences``
still moves its sequences past every row present, as for every column-owned sequence.
An install has one org, so ``export`` and ``load`` default to it: the only org with rows (``export``) or the only org in the
files (``load``); with none or several, they refuse and ask for ``--org``. ``open`` always needs ``--org``: its target is empty.
"""
import csv
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import psycopg
from psycopg import sql

EXIT_REFUSED = 4


class Refused(Exception):
    """The window rules refuse this operation."""


def _connect(var: str) -> psycopg.Connection:
    url = os.environ.get(var, "").replace("postgresql+psycopg://", "postgresql://")
    if not url:
        raise Refused(f"{var} is not set")
    return psycopg.connect(url, autocommit=True)


def _settings(migrate: psycopg.Connection) -> dict:
    cols = ["backup", "restore", "migrate", "owner", "app_group", "role_prefix", "vetted_prefix", "services", "org_id_pattern", "importer"]
    row = migrate.execute(sql.SQL("SELECT {} FROM kernel.settings").format(sql.SQL(", ").join(map(sql.Identifier, cols)))).fetchone()
    return dict(zip(cols, row, strict=True))


def _app_logins(admin: psycopg.Connection, s: dict, *, include_disabled: bool = False) -> list[str]:
    """Roles of ours that are logins by design: everything with our prefix except the roles that never log in."""
    never = [s["owner"], s["app_group"], s["migrate"], s["backup"], s["restore"], s["importer"], *s["services"]]
    return [r[0] for r in admin.execute(
        "SELECT rolname FROM pg_roles WHERE (rolcanlogin OR %s) AND rolname LIKE %s AND NOT rolname = ANY(%s) AND rolname NOT LIKE %s ORDER BY 1",
        (include_disabled, s["role_prefix"] + "%", never, s["vetted_prefix"] + "%"))]


def _set_login(admin: psycopg.Connection, roles: list[str], *, login: bool) -> None:
    for r in roles:
        admin.execute(sql.SQL("ALTER ROLE {} {}").format(sql.Identifier(r), sql.SQL("LOGIN" if login else "NOLOGIN")))


def _disconnect(admin: psycopg.Connection, roles: list[str]) -> int:
    return admin.execute("SELECT count(*) FROM (SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                         "WHERE usename = ANY(%s) AND pid <> pg_backend_pid()) t", (roles,)).fetchone()[0]


def _backup_may_read(backup: psycopg.Connection, org: str) -> None:
    """The emptiness check and the export read as the backup login: an org it may not read would look empty, so refuse instead."""
    if not backup.execute("SELECT kernel.backup_allows(%s)", (org,)).fetchone()[0]:
        raise Refused(f"the backup login may not read {org} (kernel.backup_allows): its rows cannot be checked or exported")


_RULE_ROW = "SELECT oid::int, xmin::text, prosrc, provolatile::text FROM pg_proc WHERE oid = 'kernel.backup_allows(text)'::regprocedure"
_RULE_REPLACED = "the backup read rule (kernel.backup_allows) was replaced while the backup login read; run it again"


def _outside_transaction(conn: psycopg.Connection) -> bool:
    """Autocommit and idle: each statement commits on its own and reads a fresh snapshot."""
    return conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def _rule_row(migrate: psycopg.Connection) -> tuple:
    """The rule's pg_proc row on a fresh snapshot: only an autocommit connection outside a transaction gets one per statement."""
    if not _outside_transaction(migrate):
        raise Refused("the backup read rule is checked on the migrate connection outside a transaction (autocommit and idle); "
                      "this one is in a transaction, where it would read a stale row")
    return migrate.execute(_RULE_ROW).fetchone()


@contextmanager
def _rule_unchanged(migrate: psycopg.Connection) -> Iterator[tuple]:
    """The backup read rule's pg_proc row, read before and after the reads made inside; a replacement in between is refused, also
    when those reads refused for a reason of their own (it may be the replacement's). Every query finds the function through the
    catalog as last committed, whatever its transaction's snapshot, while a SELECT on pg_proc inside a REPEATABLE READ transaction
    sees that snapshot's row: so the row is read on the migrate connection, autocommit, a fresh snapshot each time."""
    rule = _rule_row(migrate)
    if rule[3] == "v":      # the reads trust one answer per snapshot; a VOLATILE body may give each statement another
        raise Refused("the backup read rule (kernel.backup_allows) is VOLATILE; its answer must hold for a whole snapshot (STABLE)")
    try:
        yield rule
    except Refused as exc:
        if _rule_row(migrate) != rule:
            raise Refused(_RULE_REPLACED) from exc
        raise
    if _rule_row(migrate) != rule:
        raise Refused(_RULE_REPLACED)


@contextmanager
def _backup_snapshot(migrate: psycopg.Connection, backup: psycopg.Connection, org: str) -> Iterator[None]:
    """One REPEATABLE READ, READ ONLY snapshot of the backup login in which it may read ``org``: the check and the reads made inside
    see the same rows, so a body that reads a table cannot deny the org between them and make its rows look absent, and the rule
    they ran under is the one checked (a replacement during them is refused)."""
    with _rule_unchanged(migrate), backup.transaction():
        backup.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _backup_may_read(backup, org)
        yield


# store-move bookkeeping is install state, not org data: its rows name keys in this install's source store
_INSTALL_STATE_SCHEMA = "migration"
_ORG_TABLES = ("SELECT g.rel::text, n.nspname, c.relname FROM kernel.rls_registry g JOIN pg_class c ON c.oid = g.rel "
               "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE g.class NOT IN ('global', 'internal') AND n.nspname <> %s ORDER BY 1")
_PLAIN_TABLE = re.compile(r"[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*")


def _org_tables(migrate: psycopg.Connection) -> list[tuple[str, str, str]]:
    """The registered org-scoped tables (registry spelling, schema, name), the store-move bookkeeping left out."""
    return migrate.execute(_ORG_TABLES, (_INSTALL_STATE_SCHEMA,)).fetchall()


WINDOW_LOCK = "pipeshub:restore_window"
_WINDOW_BUSY = "another load, sequences or close is running on this window; run it again when it has finished"


@contextmanager
def _window_step(migrate: psycopg.Connection) -> Iterator[None]:
    """load, sequences and close run one at a time: a `sequences` run that overlaps a load would set its mark from data without
    the load's rows. A session lock on the migrate login's connection, which must be direct (a pooler hands it another server
    session); another step holding the lock is refused, not waited for. Taken again by the same session, it nests."""
    if migrate.execute("SELECT pg_backend_pid()").fetchone()[0] != migrate.info.backend_pid:
        raise Refused("PG_MIGRATE_URL points at a connection pooler; use the direct address")
    if not migrate.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (WINDOW_LOCK,)).fetchone()[0]:
        raise Refused(_WINDOW_BUSY)
    unlock = ("SELECT pg_advisory_unlock(hashtext(%s))", (WINDOW_LOCK,))
    try:
        yield
    except BaseException:
        with suppress(psycopg.Error):                   # a lost session releases the lock as it ends; the step's error is the one to see
            migrate.execute(*unlock)
        raise
    migrate.execute(*unlock)


def open_window(admin: psycopg.Connection, migrate: psycopg.Connection, backup: psycopg.Connection,
                org: str, password: str, hours: float = 4) -> None:
    s = _settings(migrate)
    if not re.match(s["org_id_pattern"], org):
        raise Refused(f"{org!r} is not an org id")
    if not 0 < hours <= 24:
        raise Refused("hours must be in (0, 24]")
    if migrate.execute("SELECT count(*) FROM kernel.restore_window").fetchone()[0]:
        raise Refused("a restore window is already open; close it first")
    logins = _app_logins(admin, s)
    # The row goes in BEFORE any login is switched off, so an interrupted run can always be closed.
    migrate.execute("INSERT INTO kernel.restore_window (org, until, disabled_logins) VALUES (%s, now() + make_interval(secs => %s), %s)",
                    (org, hours * 3600, logins))
    try:
        _backup_may_read(backup, org)                       # before any session is thrown off; the window row is already visible
        _set_login(admin, logins, login=False)              # maintenance mode: nothing application-side can connect
        for _ in range(50):                                 # a terminated backend takes a moment to exit
            _disconnect(admin, logins)
            left = admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = ANY(%s)", (logins,)).fetchone()[0]
            if not left:
                break
            time.sleep(0.1)
        else:
            raise Refused(f"{left} application session(s) could not be disconnected")
        rels = _org_tables(migrate)
        with _backup_snapshot(migrate, backup, org):        # the check again, with every emptiness probe
            for rel, schema, name in rels:
                # identifiers composed with psycopg.sql.Identifier; values are parameters
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                if backup.execute(sql.SQL("SELECT 1 FROM {} WHERE org_id = %s LIMIT 1").format(sql.Identifier(schema, name)), (org,)).fetchone():
                    raise Refused(f"{rel} already has rows for {org}: a restore needs an empty org")
        # the server sees (and may log) a SCRAM verifier, never the password
        verifier = admin.pgconn.encrypt_password(password.encode(), s["restore"].encode(), b"scram-sha-256").decode()
        admin.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {} VALID UNTIL {}").format(
            sql.Identifier(s["restore"]), sql.Literal(verifier),
            sql.Literal(migrate.execute("SELECT until::text FROM kernel.restore_window").fetchone()[0])))
    except BaseException:
        migrate.execute("DELETE FROM kernel.restore_window")
        _set_login(admin, logins, login=True)
        raise


def restore_sequences(migrate: psycopg.Connection, backup: psycopg.Connection) -> list[str]:
    """setval every column-owned sequence to the restored maximum (never backwards). Returns the sequences set."""
    with _window_step(migrate):
        owned = migrate.execute(
            "SELECT s.oid::regclass::text, n.nspname, s.relname, tn.nspname, t.relname, a.attname, "
            "EXISTS (SELECT 1 FROM kernel.rls_registry g WHERE g.rel = d.refobjid AND g.class = 'global') FROM pg_class s "
            "JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass "
            "AND d.deptype IN ('a', 'i') JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid "
            "JOIN pg_class t ON t.oid = d.refobjid JOIN pg_namespace tn ON tn.oid = t.relnamespace "
            "JOIN pg_namespace n ON n.oid = s.relnamespace WHERE s.relkind = 'S' AND n.nspname NOT IN ('kernel', 'pg_catalog') "
            "AND NOT EXISTS (SELECT 1 FROM kernel.rls_registry g WHERE g.rel = d.refobjid AND g.class = 'internal') ORDER BY 1").fetchall()
        window = migrate.execute("SELECT org FROM kernel.restore_window").fetchone()
        if window is None:
            raise Refused("no restore window is open")
        done = []
        with _backup_snapshot(migrate, backup, window[0]):     # the restored org's rows are all read, or nothing is set
            for seq, seq_schema, seq_name, rel_schema, rel_name, col, is_global in owned:
                # a global table has no row security, so the migrator reads all of it; the backup login may be denied it
                # identifiers composed with psycopg.sql.Identifier; values are parameters
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                top = (migrate if is_global else backup).execute(sql.SQL("SELECT max({}) FROM {}").format(
                    sql.Identifier(col), sql.Identifier(rel_schema, rel_name))).fetchone()[0]
                if top is None:
                    continue
                # identifiers composed with psycopg.sql.Identifier; values are parameters
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                last, called = migrate.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(sql.Identifier(seq_schema, seq_name))).fetchone()
                if top > last or (not called and top >= last):     # never lower it: an uncalled sequence hands out last_value next
                    migrate.execute("SELECT setval(%s::regclass, %s)", (seq, top))
                    done.append(seq)
        migrate.execute("UPDATE kernel.restore_window SET sequences_restored = true")
    return done


def close_window(admin: psycopg.Connection, migrate: psycopg.Connection, *, abandon: bool = False) -> None:
    with _window_step(migrate):
        s = _settings(migrate)
        row = migrate.execute("SELECT disabled_logins, sequences_restored FROM kernel.restore_window").fetchone()
        if row and not row[1] and not abandon:
            raise Refused("sequences have not been restored (run `sequences`, or close with --abandon if nothing was loaded)")
        admin.execute(sql.SQL("ALTER ROLE {} NOLOGIN PASSWORD NULL VALID UNTIL 'infinity'").format(sql.Identifier(s["restore"])))
        _disconnect(admin, [s["restore"]])
        if row:
            migrate.execute("DELETE FROM kernel.restore_window")
            _set_login(admin, list(row[0]), login=True)
        elif abandon:                                           # no row: recover from an interrupted open
            _set_login(admin, _app_logins(admin, s, include_disabled=True), login=True)


def export_org(migrate: psycopg.Connection, backup: psycopg.Connection, org: str, directory: Path) -> list[str]:
    """Write one CSV per registered org-scoped table that holds ``org``'s rows, with ONLY those rows, parents before children, plus
    ``order.txt``, all read in one REPEATABLE READ snapshot. A table without the org's rows is left out, so a destination that lacks it
    still loads the export. ``directory`` must be new or empty: a file of an earlier export left beside this one would pass for it."""
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise Refused(f"{directory} is not an empty directory; export into a new or empty one")
    names = {rel: sql.Identifier(schema, name) for rel, schema, name in _org_tables(migrate)}
    deps = {t: set() for t in names}
    for child, parent in migrate.execute(
            "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint WHERE contype = 'f' AND conparentid = 0"):
        if child in deps and parent in deps and child != parent:
            deps[child].add(parent)
    ordered = []
    while deps:
        ready = sorted(t for t, d in deps.items() if d <= set(ordered))
        if not ready:
            raise Refused("foreign keys between registered tables form a cycle")
        ordered += ready
        for t in ready:
            del deps[t]
    # one snapshot for every table: derived rows (counters, term frequencies) must agree with the rows they are derived from
    with _backup_snapshot(migrate, backup, org):
        ordered = [t for t in ordered if backup.execute(sql.SQL("SELECT 1 FROM {} WHERE org_id = %s LIMIT 1").format(names[t]), (org,)).fetchone()]
        if not ordered:
            raise Refused(f"{org} has no rows in any table; nothing to export")
        directory.mkdir(parents=True, exist_ok=True)
        for t in ordered:
            # generated columns are left out: an INSERT cannot set them, and the load computes them again
            cols = [r[0] for r in backup.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped "
                                                 "AND attgenerated = '' ORDER BY attnum", (t,))]
            with (directory / f"{t}.csv").open("wb") as f, backup.cursor().copy(
                    sql.SQL("COPY (SELECT {} FROM {} WHERE org_id = {}) TO STDOUT (FORMAT csv, HEADER, NULL '\\N')").format(
                        sql.SQL(", ").join(map(sql.Identifier, cols)), names[t], sql.Literal(org))) as cp:
                for chunk in cp:
                    f.write(bytes(chunk))
    (directory / "order.txt").write_text("\n".join(ordered) + "\n", encoding="utf-8")
    return ordered


def sole_org(migrate: psycopg.Connection, backup: psycopg.Connection) -> str:
    """The one org that has rows in any registered org-scoped table. Refuses when there is none or more than one, and while the
    backup read rule is not its default (kernel_0026's body, which admits every org): an org a narrowed rule hides would look
    absent, so what the backup login sees is not every org that has rows."""
    found: set[str] = set()
    with _rule_unchanged(migrate) as rule:
        if rule[2].strip() != "SELECT true":
            raise Refused("the backup read rule (kernel.backup_allows) is not the default, so an org it hides would look absent; pass --org")
        for _, schema, name in _org_tables(migrate):
            found |= {r[0] for r in backup.execute(sql.SQL("SELECT DISTINCT org_id FROM {} LIMIT 2").format(sql.Identifier(schema, name))).fetchall()}
            if len(found) > 1:
                raise Refused(f"more than one org has rows ({', '.join(sorted(found))}); pass --org")
    if not found:
        raise Refused("no org has rows; pass --org")
    return next(iter(found))


def _check_org(migrate: psycopg.Connection, org: str) -> None:
    if not re.match(_settings(migrate)["org_id_pattern"], org):
        raise Refused(f"{org!r} is not an org id")


def _listed(directory: Path) -> list[str]:
    """The table names ``order.txt`` lists, in its order."""
    path = directory / "order.txt"
    if not path.is_file():
        raise Refused(f"order.txt is missing in {directory}; nothing was inserted")
    return path.read_text(encoding="utf-8").split()


def _install_state(table: str) -> bool:
    """Older exports list the store-move bookkeeping: rows that name keys in the exporting install's source store, never loaded."""
    return table.startswith(_INSTALL_STATE_SCHEMA + ".")


def _table_file(directory: Path, table: str) -> tuple[list[str], list[list[str | None]]]:
    """A listed table's header and rows; a missing file, or one without a header naming org_id, is refused."""
    path = directory / f"{table}.csv"
    if not path.is_file():
        raise Refused(f"{table}: {path.name} is missing; nothing was inserted")
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        columns = next(reader, [])
        if "org_id" not in columns:
            raise Refused(f"{table}: {path.name} has no header naming org_id; nothing was inserted")
        return columns, [[None if v == "\\N" else v for v in r] for r in reader]


def org_in_files(directory: Path) -> str:
    """The one org named by the exported files. Refuses when the files hold no rows or rows of several orgs."""
    orgs: set[str] = set()
    for table in _listed(directory):
        if not _install_state(table):
            columns, rows = _table_file(directory, table)
            at = columns.index("org_id")
            orgs |= {r[at] or "" for r in rows}
    if len(orgs) != 1:
        raise Refused(f"the files hold rows of {len(orgs)} orgs; pass --org" if orgs else "the files hold no rows; pass --org")
    return next(iter(orgs))


@contextmanager
def _loading(restore: psycopg.Connection, migrate: psycopg.Connection, org: str) -> Iterator[None]:
    """A load step: one restore transaction holding the window's lock as a transaction lock, so the lock lasts until the rows
    commit or roll back, whatever happens to the migrate session (it conflicts with the session lock of `sequences` and `close`).
    Rows loaded after `sequences` may hold ids above what it set: its mark is cleared once the lock is held and before any row is
    written, so `close` refuses until it runs again. The clear commits on its own before the rows do (an autocommit migrate
    connection outside a transaction), and only on the window of ``org``: a load of another org's rows leaves it as it is."""
    if not _outside_transaction(migrate):
        raise Refused("a load clears the window's mark on the migrate connection outside a transaction (autocommit and idle); "
                      "this one is in a transaction, which could roll the clear back after the rows commit")
    with restore.transaction():
        if not restore.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (WINDOW_LOCK,)).fetchone()[0]:
            raise Refused(_WINDOW_BUSY)
        if migrate.execute("UPDATE kernel.restore_window SET sequences_restored = false WHERE org = %s RETURNING org", (org,)).fetchone() is None:
            raise Refused(f"no restore window is open for {org}")
        yield


def restore_rows(restore: psycopg.Connection, migrate: psycopg.Connection, org: str, table: str, columns: list[str],
                 rows: list[list[str | None]]) -> int:
    """Insert ``rows`` for the open window's org, one transaction per call. Rows of any other org are never sent (one such
    row would make the database reject its whole batch): they are refused up front with a count per org, and nothing is inserted."""
    at = columns.index("org_id")
    foreign: dict[str, int] = {}
    for r in rows:
        if r[at] != org:
            foreign[r[at] or ""] = foreign.get(r[at] or "", 0) + 1
    if foreign:
        raise Refused(f"{table}: {sum(foreign.values())} row(s) belong to other orgs ({foreign}); nothing was inserted")
    cols = sql.SQL(", ").join(map(sql.Identifier, columns))
    stmt = sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
        sql.SQL(table), cols, sql.SQL(", ").join(sql.Placeholder() * len(columns)))
    with _loading(restore, migrate, org), restore.cursor() as cur:
        if rows:
            cur.executemany(stmt, rows)
    return len(rows)


def load_org(restore: psycopg.Connection, migrate: psycopg.Connection, org: str, directory: Path, registered: set[str]) -> dict[str, int]:
    """Load what ``export_org`` wrote, in order, in ONE transaction: either every table is loaded or none is. Every file is
    checked first: a missing file, a table name that is not in ``registered`` (the registry's own spelling) and whose file holds
    rows, or a file holding another org's rows fails the whole load before anything is inserted. A name not in ``registered`` opens
    a file only when it is a plain ``schema.table``, and its empty file is skipped (older exports list every org table, empty or not).
    The store-move bookkeeping an older export lists is skipped unread, with a notice. File contents never reach SQL as identifiers."""
    files, skipped = {}, []
    for table in _listed(directory):
        if _install_state(table):
            skipped.append(table)
            continue
        if table not in registered and not _PLAIN_TABLE.fullmatch(table):
            raise Refused(f"{table!r} is not a registered table; nothing was inserted")
        columns, rows = _table_file(directory, table)
        if table not in registered:
            if rows:
                raise Refused(f"{table!r} is not a registered table and its file holds rows (migrate this database first); nothing was inserted")
            continue
        files[table] = (columns, rows)
        at = columns.index("org_id")
        if foreign := sorted({r[at] or "" for r in rows if r[at] != org}):
            raise Refused(f"{table}: rows belong to other orgs ({foreign}); nothing was inserted")
    if skipped:
        print(f"restore_window: skipped {', '.join(skipped)}: the graph store move's bookkeeping of the exporting install, not org data",
              file=sys.stderr)
    with _loading(restore, migrate, org):
        return {table: restore_rows(restore, migrate, org, table, columns, rows) for table, (columns, rows) in files.items()}


def _options(args: list[str], allowed: set[str]) -> dict[str, str] | None:
    """``--name value`` pairs only, each at most once, with a real value (not empty, not another option); None otherwise."""
    out: dict[str, str] = {}
    if len(args) % 2:
        return None
    for name, value in zip(args[::2], args[1::2], strict=True):
        if name not in allowed or name in out or not value or value.startswith("--"):
            return None
        out[name] = value
    return out


def _usage() -> int:
    print(__doc__, file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    cmd, args = (argv[0] if argv else ""), argv[1:]
    # the shape of the command line is settled before any connection is opened
    opts = _options(args, {"--org", "--dir"} if cmd in ("export", "load") else {"--org", "--hours"} if cmd == "open" else set())
    if cmd in ("export", "load") and not (opts and "--dir" in opts):
        return _usage()
    if cmd == "open":
        try:
            hours = float((opts or {}).get("--hours", 4))
        except ValueError:
            return _usage()
        if not (opts and "--org" in opts):
            return _usage()
    elif cmd in ("sequences", "close"):
        if args not in ([], ["--abandon"] if cmd == "close" else []):
            return _usage()
    elif cmd not in ("export", "load"):
        return _usage()
    try:
        if cmd in ("export", "load"):
            assert opts is not None
            directory = Path(opts["--dir"])
            if cmd == "export":
                with _connect("PG_MIGRATE_URL") as migrate, _connect("PG_BACKUP_URL") as backup:
                    org = opts.get("--org") or sole_org(migrate, backup)
                    _check_org(migrate, org)
                    print(f"exported {len(export_org(migrate, backup, org, directory))} table(s) of {org}")
            else:
                org = opts.get("--org") or org_in_files(directory)
                with _connect("PG_MIGRATE_URL") as migrate:
                    _check_org(migrate, org)
                    registered = {r[0] for r in _org_tables(migrate)}
                    with _connect("PG_RESTORE_URL") as restore:
                        counts = load_org(restore, migrate, org, directory, registered)
                print("loaded " + ", ".join(f"{t}={n}" for t, n in counts.items()))
            return 0
        with _connect("PG_ADMIN_URL") as admin, _connect("PG_MIGRATE_URL") as migrate:
            if cmd == "open":
                assert opts is not None
                if not os.environ.get("PG_RESTORE_PASSWORD"):
                    raise Refused("PG_RESTORE_PASSWORD is not set")
                with _connect("PG_BACKUP_URL") as backup:
                    open_window(admin, migrate, backup, opts["--org"], os.environ["PG_RESTORE_PASSWORD"], hours)
                print(f"restore window open for {opts['--org']}; application logins are off")
            elif cmd == "sequences":
                with _connect("PG_BACKUP_URL") as backup:
                    print("sequences set: " + (", ".join(restore_sequences(migrate, backup)) or "none"))
            else:
                close_window(admin, migrate, abandon=bool(args))
                print("restore window closed; application logins are on")
    except Refused as exc:
        print(f"restore_window: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
