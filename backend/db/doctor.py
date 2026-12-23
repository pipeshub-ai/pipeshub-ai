"""Read-only health check of a migrated database: ``python -m db.doctor`` (from ``backend/``, ``PG_MIGRATE_URL``).

Runs what the migrate job checks after an upgrade, without changing anything and without the migrate lock: every branch's
epoch against this build's heads, ``kernel.rls_violations``, the vetted function manifests and the security surface snapshot.

Exit codes: 0 healthy | 1 the check itself failed | 2 bad configuration | 4 a problem was found.
"""
import os
import sys
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from db import boot_assert, migrate
from db.migrate import EXIT_CHECK, EXIT_CONFIG, EXIT_FAILED, RunnerError
from db.schema_requirements import heads

LOGIN_CHECK = Path(__file__).with_name("lib") / "login_check.sql"   # the services' start-up check (app.core.db.login_check)


def log(msg: str) -> None:
    print(f"doctor: {msg}", flush=True)  # noqa: T201 - a command-line tool; its report is its output


def check(conn: psycopg.Connection) -> None:
    # reported, not refused: the doctor's own login is the migration login, which owns the tables by design; the services refuse
    # their own logins at start-up, and the catalog checks below refuse a role that reaches around row security
    _problems, tls, version, io_method = conn.execute(LOGIN_CHECK.read_text(encoding="utf-8")).fetchone()
    log(f"server TLS {f'on ({version})' if tls else 'off'}, io_method {io_method or 'n/a'}")
    rows: dict[str, tuple[int, int]] = {}
    if conn.execute("SELECT to_regclass('kernel.schema_epoch') IS NOT NULL").fetchone()[0]:
        rows = {b: (e, m) for b, e, m in conn.execute("SELECT branch, epoch, min_code_epoch FROM kernel.schema_epoch")}
    # a branch the database has and this tree does not (an extra location, a newer build) is ignored, as at boot
    problems = boot_assert.schema_problems(rows, {b: {"requires": n, "code": n} for b, n in heads().items()})
    for p in problems:
        log(f"PROBLEM {p}: run python -m db.migrate with this build" if "<" in p else f"PROBLEM {p}: this build is older than the schema")
    if rows:                                                  # a database never migrated has no catalog checks to run yet
        # _report runs the catalog, vetted and surface layers only when the view exists (a migrate below kernel_0004 has none); every
        # build that has a doctor needs it, so a migrated database without it is a problem, not a pass
        if not conn.execute("SELECT to_regclass('kernel.rls_violations') IS NOT NULL").fetchone()[0]:
            problems.append("kernel.rls_violations is missing: the catalog, vetted function and surface checks cannot run")
            log(f"PROBLEM {problems[-1]}")
        else:
            try:
                # an index a revision retires may still be there: its drop waited on a reader, a warning the next migrate run retries
                migrate._report(conn, migrate._retiring(migrate.alembic_config(migrate.migrate_url()), conn))
            except RunnerError as exc:
                problems.append(str(exc))
    if problems:
        raise RunnerError(EXIT_CHECK, f"{len(problems)} problem(s) found")


def run() -> None:
    if os.environ.get("PG_MIGRATE_SURFACE_CHECK") == "skip":
        # the skip switch is a migrate-time escape hatch; a health check that skipped the surface would report a false all-clear
        log("PG_MIGRATE_SURFACE_CHECK=skip is ignored: the doctor always compares the security surface")
        del os.environ["PG_MIGRATE_SURFACE_CHECK"]
    dsn = make_url(migrate.migrate_url()).set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        conn = psycopg.connect(dsn, connect_timeout=10, **migrate.KEEPALIVES)
    except psycopg.Error as exc:
        raise RunnerError(EXIT_CONFIG, f"cannot connect: {str(exc).strip().splitlines()[0]}") from exc
    try:
        # one read-only snapshot: every statement sees the same catalog, and nothing can be written (also through a pooler)
        conn.read_only = True
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        check(conn)
    finally:
        conn.rollback()
        conn.close()


def main() -> int:
    try:
        run()
    except RunnerError as exc:
        log(f"error: {exc}")
        return exc.code
    except Exception as exc:
        log(f"FAILED: {type(exc).__name__}: {str(exc).strip().splitlines()[0] if str(exc).strip() else ''}")
        return EXIT_FAILED
    log("healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
