"""Maintenance with the migrate credential and the same lock as the migrate job:

    python -m db.maintain placement [--watch [SECONDS]]   create the LIST leaf of every org that asked for one (retrieval.placement_requests);
                                                          needs PG_JOBS_URL. --watch keeps running (the placement worker: a writing service
                                                          waits for it before an org's first vector write); every pass also runs `analyze`
    python -m db.maintain analyze                     ANALYZE the kg tables the knowledge-hub browse reads when a connector's first load or a restore
                                                      asked for it (kg.analyze_requests; db/lib/kg_stats.py); needs PG_JOBS_URL

    python -m db.maintain fold [--watch [SECONDS]]    fold the point-count and term-frequency deltas of every org (collection_stats, lexical_df), one transaction
                                                      per org, then fill the term bounds an upgrade left missing (lexical_bound_pending, up to 200
                                                      per transaction and 20,000 per org per pass); needs PG_JOBS_URL. --watch repeats (default 30 s)
    python -m db.maintain recount [<org>]             recompute the point counts and term frequencies from the live rows (every org, or one); needs PG_JOBS_URL
    python -m db.maintain group-gc                    delete the membership of groups that have no point (every org); needs PG_JOBS_URL
    python -m db.maintain collection-purge [--dry-run]
                                                      delete the rows of the collections marked deleting (a rebuild, a retired strategy) more than
                                                      PG_COLLECTION_PURGE_GRACE_S ago (default 3600, at least 600), org by org, then their catalog rows;
                                                      in safe mode the points are tombstoned and the catalog row waits for the nightly. --dry-run
                                                      counts the points per org and changes nothing. Needs PG_JOBS_URL
    python -m db.maintain upkeep [--watch [SECONDS]]  collection-purge, then group-gc; with --watch every SECONDS (default 3600), and once a
                                                      UTC day from PG_NIGHTLY_HOUR_UTC (default 3) the nightly (only its purge and tombstone drop
                                                      without PG_MIGRATE_URL, which the index rebuilds need). Run it wherever `placement --watch`
                                                      runs. Needs PG_JOBS_URL
    python -m db.maintain build-indexes               the vector indexes of every points leaf for every embedding space, sized to the leaf
    python -m db.maintain nightly [--all]             HNSW safe mode (pgvector before 0.8.4): delete the points of tombstoned rows, rebuild the vector
                                                      index of each leaf that had tombstones (--all: of every leaf) and vacuum it, drop the
                                                      tombstones; also indexes the leaves that lack an index. With the mode off only the delete and the drop run. One
                                                      nightly at a time (a second one exits 6, busy). Needs PG_JOBS_URL
    python -m db.maintain monthly [--drop] [--split-default] [--notifications-days N] [--mail-log-days N]
                                                      the month partitions of platform.notifications and platform.mail_log (db/lib/partitions.py): create
                                                      the previous month and the next three, then drop the months that ended N days ago (default 30 and 90)
                                                      when they are empty; a month that still holds rows is listed, and dropped only with --drop.
                                                      --split-default moves the rows of the DEFAULT partition into month partitions (one transaction that
                                                      locks the table; refused above MAINTAIN_SPLIT_DEFAULT_MAX_ROWS rows, default 1,000,000). Exits 6 when a
                                                      month is blocked by rows in the DEFAULT partition or a split was refused. `placement --watch` runs the
                                                      create and the empty drops once a day (MAINTAIN_NOTIFICATIONS_DAYS, MAINTAIN_MAIL_LOG_DAYS)

Every job is per organisation, idempotent and resumable; none runs unless it is invoked. A pass is bounded (batches per org), so rerun a job that reports more to do. Exit codes of a one-shot placement run: 0 every request placed (or none pending), 1 a request failed (it is retried by the next run), 2
configuration, 3 lock wait timed out, 5 a request was refused by the placement rules. The other jobs: 0 done, 1 failed, 2 configuration, 3
lock wait timed out, 6 done but some org or leaf failed or was busy (the failure is on the log; the next run resumes).
"""
import os
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import TypeVar

import psycopg
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import InterfaceError, OperationalError

from db import tls
from db.lib import fold, kg_stats, partitions, placement, upkeep
from db.migrate import (
    EXIT_CONFIG,
    EXIT_FAILED,
    KEEPALIVES,
    OWNER_ROLE,
    RunnerError,
    locked,
    log,
    migrate_url,
)

T = TypeVar("T")
EXIT_REFUSED = 5
EXIT_PARTIAL = 6                # a job finished but some orgs or leaves failed; the next run resumes
MONTHLY_EVERY_S = 24 * 3600
MONTHLY_RETRY_S = 3600
UPKEEP_EVERY_S = 3600.0
NIGHTLY_HOUR_UTC = 3
USAGE = ("usage: python -m db.maintain placement [--watch [SECONDS]] | analyze | fold [--watch [SECONDS]] | recount [<org>] | build-indexes | group-gc | nightly [--all]"
         " | monthly [--drop] [--split-default] [--notifications-days N] [--mail-log-days N] | collection-purge [--dry-run] | upkeep [--watch [SECONDS]]\n"
         "placement, analyze, fold, recount, group-gc, nightly, collection-purge and upkeep need PG_JOBS_URL (the jobs role, direct address); placement, analyze,"
         " build-indexes, nightly and monthly also PG_MIGRATE_URL")


def _interval(args: list[str], default: float) -> float:
    try:
        value = float(args[0]) if args else default
    except ValueError:
        raise RunnerError(EXIT_CONFIG, USAGE) from None
    if not 0 < value < float("inf"):
        raise RunnerError(EXIT_CONFIG, USAGE)
    return value


def _first_line(exc: BaseException) -> str:
    return str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__


def _jobs_url() -> str:
    raw = os.environ.get("PG_JOBS_URL", "").replace("postgresql+psycopg://", "postgresql://")
    if not raw:
        raise RunnerError(EXIT_CONFIG, "PG_JOBS_URL is not set (the jobs role, direct address)")
    tls.note_plaintext("PG_JOBS_URL", raw)
    return raw


def _placement_pass(url: str) -> tuple[list[str], list[str], list[str]]:
    """One pass over the pending requests. The migrate lock is taken only when there is something to do, so an idle worker never
    holds up a deployment. Returns (done, failed, refused)."""
    with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
        if not placement.has_pending(jobs):
            return [], [], []
        with locked(url):
            engine = create_engine(url, isolation_level="AUTOCOMMIT")
            try:
                with engine.connect() as conn:
                    conn.exec_driver_sql(f"SET ROLE {OWNER_ROLE}")
                    return placement.run_requests(conn, jobs)
            finally:
                engine.dispose()


def _analyze_pass(url: str) -> list[str]:
    """Delete the analyze requests the statistics already cover, then ANALYZE as the owner the tables still due (``kg_stats``). The migrate lock is taken only when a table is
    due, so an idle worker, or one waiting out the interval between two ANALYZEs of a table, never holds up a deployment. Returns the tables analyzed."""
    with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
        kg_stats.close_covered(jobs)
        todo = kg_stats.due(jobs)
        if not todo:
            return []
        with locked(url) as owner:
            owner.execute(f"SET ROLE {OWNER_ROLE}")
            done = kg_stats.analyze(owner, kg_stats.due(jobs))       # again under the lock: a pass it waited behind may have analyzed them
        kg_stats.close_covered(jobs)
        return done


def _owner_pass(url: str, work: Callable[[Connection], T], wait_s: float | None = None) -> T:
    """Run ``work(owner)`` as the owner role under the migrate lock."""
    with locked(url, wait_s):
        engine = create_engine(url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql(f"SET ROLE {OWNER_ROLE}")
                return work(conn)
        finally:
            engine.dispose()


def _build_indexes(url: str) -> list[str]:
    """Index every points leaf that lacks an index of a registered embedding space (concurrently, so writers are not blocked), one
    leaf at a time under the migrate lock, so a deployment or a placement never waits for the whole run."""
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            todo = placement.leaves_missing_indexes(conn)
    finally:
        engine.dispose()
    built = []
    for leaf in todo:
        built += _owner_pass(url, lambda c, leaf=leaf: (placement.set_cleanup_option(c, leaf), placement.build_leaf_indexes(c, leaf, report=log))[1])
    return built


def _summary(done: list[str], failed: list[str], refused: list[str]) -> str:
    return (f"leaves created: {', '.join(done) or 'none'}" + (f"; failed (retried later): {', '.join(failed)}" if failed else "")
            + (f"; refused: {', '.join(refused)}" if refused else ""))


def _monthly(owner: Connection, keep_days: dict[str, int], *, drop_with_rows: bool = False, split_max: int | None = None) -> bool:
    """Create the coming month partitions, optionally split the DEFAULT partitions, and drop the months past ``keep_days`` (only the empty ones unless
    ``drop_with_rows``). Logs every step; returns True when something was blocked, refused or failed."""
    bad = False
    for table in partitions.TABLES:
        if not partitions.exists(owner, table):
            continue
        try:
            if split_max is not None:
                moved_to, rows = partitions.split_default(owner, table, max_rows=split_max)
                if rows > split_max:
                    bad = True
                    log(f"{table}: DEFAULT partition holds {rows} rows, above MAINTAIN_SPLIT_DEFAULT_MAX_ROWS ({split_max}): not split")
                elif rows:
                    log(f"{table}: {rows} rows moved from the DEFAULT partition into {', '.join(moved_to)}")
            created, blocked = partitions.ensure_months(owner, table)
            if created:
                log(f"{table}: month partitions created: {', '.join(created)}")
            if blocked:
                bad = True
                log(f"{table}: blocked (rows of the month are in the DEFAULT partition, or a table of that name is not attached): {', '.join(blocked)}; "
                    "run `python -m db.maintain monthly --split-default`")
            due = partitions.past_retention(owner, table, keep_days[table])
            dropped, kept = partitions.drop_months(owner, due, with_rows=drop_with_rows)
            if dropped:
                log(f"{table}: month partitions dropped (older than {keep_days[table]} days): {', '.join(dropped)}")
            if kept:
                log(f"{table}: past retention but holding rows, kept (drop them with --drop): {', '.join(kept)}")
        except Exception as exc:                    # the other table still runs; the next pass retries
            bad = True
            log(f"{table}: monthly pass failed: {_first_line(exc)}")
    return bad


def _monthly_argv(args: list[str]) -> tuple[bool, bool, dict[str, int]]:
    drop = split = False
    keep = dict(partitions.KEEP_DAYS)
    flags = {"--notifications-days": "notifications", "--mail-log-days": "mail_log"}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--drop" and not drop:
            drop = True
        elif a == "--split-default" and not split:
            split = True
        elif a in flags and i + 1 < len(args) and args[i + 1].isdigit() and int(args[i + 1]) >= 1:
            keep[flags[a]] = int(args[i + 1])
            i += 1
        else:
            raise RunnerError(EXIT_CONFIG, USAGE)
        i += 1
    return drop, split, keep


def _watch(url: str, interval: float) -> None:
    log(f"placement worker running (every {interval:g}s)")
    keep_days = partitions.keep_days_from_env()
    next_monthly = time.monotonic()
    while True:
        if time.monotonic() >= next_monthly:            # only the steps that move no row and drop no row that exists
            next_monthly = time.monotonic() + MONTHLY_EVERY_S
            try:                                        # a short lock wait: placement requests queue behind this pass
                _owner_pass(url, lambda owner: _monthly(owner, keep_days), wait_s=5.0)
            except Exception as exc:                    # the database is away or a deployment holds the lock: tried again in an hour
                next_monthly = time.monotonic() + MONTHLY_RETRY_S
                log(f"monthly pass failed: {_first_line(exc)}")
        full = False
        try:
            done, failed, refused = _placement_pass(url)
            if done or failed or refused:
                log(_summary(done, failed, refused))
            full = len(done) + len(failed) + len(refused) >= placement.MAX_PER_PASS     # more wait behind the cap: no sleep, but the analyze pass still runs
        except (RunnerError, psycopg.Error, OperationalError, InterfaceError, OSError) as exc:   # the database is away or the lock is busy: try again
            log(f"placement pass failed: {_first_line(exc)}")
        try:
            if analyzed := _analyze_pass(url):
                log(f"kg tables analyzed: {', '.join(analyzed)}")
        except (RunnerError, psycopg.Error, OperationalError, InterfaceError, OSError) as exc:
            log(f"analyze pass failed: {_first_line(exc)}")
        if not full:
            time.sleep(interval)


def _fold_pass() -> tuple[dict[str, int], dict[str, str], tuple[dict[str, int], dict[str, str], int]]:
    """Fold the deltas, then fill the term bounds that are missing (after an upgrade, or a delta without one)."""
    with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
        return (*fold.run(jobs), fold.fill_bounds(jobs))


def _fold_log(folded: dict[str, int], failed: dict[str, str], bounds: tuple[dict[str, int], dict[str, str], int]) -> int:
    """Log the result of a fold pass; the exit code (6 when any org failed)."""
    if folded or failed:
        log(f"point counts folded for {len(folded)} org(s), {sum(folded.values())} deltas" + _failed_line(failed))
    filled, bad, pending = bounds
    if filled or bad:
        log(f"term bounds filled: {sum(filled.values())} in {len(filled)} org(s), {pending} collection(s) still pending" + _failed_line(bad))
    return EXIT_PARTIAL if failed or bad else 0


def _fold_watch(interval: float) -> None:
    log(f"fold worker running (every {interval:g}s)")
    while True:
        try:
            _fold_log(*_fold_pass())
        except (RunnerError, psycopg.Error, OSError) as exc:        # the database is away: try again
            log(f"fold pass failed: {_first_line(exc)}")
        time.sleep(interval)


def _failed_line(failed: dict[str, str]) -> str:
    return "; failed: " + ", ".join(f"{k} ({m})" for k, m in failed.items()) if failed else ""


def _nightly(url: str, *, every_leaf: bool) -> int:
    """Safe-mode nightly. The order makes every kill repairable: the points of tombstoned rows go first (the tombstones stay), then the
    indexes of the leaves that still have tombstones are rebuilt, then the tombstones of the leaves that were rebuilt go (all of them
    when the mode is off). A leaf whose rebuild failed keeps its tombstones, so the next run rebuilds it."""
    bad = 0
    with psycopg.connect(_jobs_url(), autocommit=True, **KEEPALIVES) as jobs:      # keepalives: a run that lasts hours must notice a dead link
        try:
            if not upkeep.nightly_lock(jobs):               # held on this connection for the whole run
                log("busy: another nightly is running; nothing was done")
                return EXIT_PARTIAL
        except upkeep.PoolerError as exc:
            raise RunnerError(EXIT_CONFIG, str(exc)) from exc
        safe = _safe_mode(jobs)

        def options(conn: Connection) -> list[str]:
            nonlocal bad
            leaves = placement.points_leaves(conn)
            for leaf in leaves:                         # in safe mode a leaf without the option gets it, whatever created the leaf or when
                try:
                    placement.set_cleanup_option(conn, leaf, "2s")     # a leaf that is busy is skipped: the next run retries it
                except Exception as exc:
                    bad += 1
                    log(f"{leaf}: autovacuum option not set: {_first_line(exc)}")
            return leaves

        all_leaves = _owner_pass(url, options)
        try:                                                # leaves that lack the index of a space registered after they were made
            _build_indexes(url)
        except Exception as exc:
            bad += 1
            log(f"index build failed: {_first_line(exc)}")
        purged, failed = upkeep.purge_tombstones(jobs)
        bad += len(failed)
        log(f"safe mode {'on' if safe else 'off'}; points purged: {sum(purged.values())} in {len(purged)} org(s)" + _failed_line(failed))
        pairs = upkeep.tombstoned_leaves(jobs)
        for tomb, leaf in pairs.items():
            if leaf is None:
                bad += 1
                log(f"{tomb}: no points leaf with the same orgs (an org that is only partly placed): left alone")
        todo = all_leaves if safe and every_leaf else sorted({lf for lf in pairs.values() if lf})
        rebuilt: set[str] = set()
        for leaf in todo if safe else []:
            try:                                          # one leaf at a time: a deployment never waits for the whole run
                log(f"{leaf}: rebuilt {len(_owner_pass(url, lambda c, leaf=leaf: upkeep.reindex_leaf(c, leaf, log)))} index(es), vacuumed")
                rebuilt.add(leaf)
            except Exception as exc:                        # the other leaves still run
                bad += 1
                log(f"{leaf}: failed: {_first_line(exc)}")
        droppable = [t for t, lf in pairs.items() if lf and (not safe or lf in rebuilt)]
        dropped, failed = upkeep.drop_tombstones(jobs, droppable)
        bad += len(failed)
        log(f"tombstones dropped: {sum(dropped.values())} in {len(dropped)} org(s)" + _failed_line(failed))
    return EXIT_PARTIAL if bad else 0


def _safe_mode(jobs: psycopg.Connection) -> bool:
    return placement.parse_version(jobs.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()[0]) < placement.SAFE_BELOW


def _collection_purge(*, dry_run: bool = False) -> int:
    """One collection-purge pass, logged; the exit code (6 when an org failed or was busy)."""
    with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
        done, failed, removed = upkeep.collection_purge(jobs, safe_mode=_safe_mode(jobs), dry_run=dry_run)
    for cid, rows in done.items():
        if rows or dry_run:
            log(f"collection {cid}: {'points to delete' if dry_run else 'rows deleted'}: " + (", ".join(f"{org} {n}" for org, n in rows.items()) or "none"))
    if removed:
        log(f"collections removed from the catalog: {', '.join(map(str, removed))}")
    if failed:
        log("collection purge" + _failed_line(failed))
    return EXIT_PARTIAL if failed else 0


def _group_gc() -> int:
    with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
        done, failed = upkeep.group_gc(jobs)
    log(f"groups collected: {sum(done.values())} in {len(done)} org(s)" + _failed_line(failed))
    return EXIT_PARTIAL if failed else 0


def _tombstones_only() -> int:
    """The part of the nightly that needs no owner step: delete the points of tombstoned rows, and drop the tombstones when safe mode is
    off (with it on they stay until the leaf's index is rebuilt, which needs PG_MIGRATE_URL)."""
    with psycopg.connect(_jobs_url(), autocommit=True, **KEEPALIVES) as jobs:
        safe = _safe_mode(jobs)
        purged, failed = upkeep.purge_tombstones(jobs)
        log(f"safe mode {'on' if safe else 'off'}; points purged: {sum(purged.values())} in {len(purged)} org(s)" + _failed_line(failed))
        if not safe:
            dropped, more = upkeep.drop_tombstones(jobs)
            failed |= more
            log(f"tombstones dropped: {sum(dropped.values())} in {len(dropped)} org(s)" + _failed_line(more))
    return EXIT_PARTIAL if failed else 0


def nightly_hour() -> int:
    raw = os.environ.get("PG_NIGHTLY_HOUR_UTC", "").strip()
    if not raw:
        return NIGHTLY_HOUR_UTC
    if not raw.isdigit() or int(raw) > 23:
        raise ValueError(f"PG_NIGHTLY_HOUR_UTC must be an hour from 0 to 23, got {raw!r}")
    return int(raw)


def _nightly_due(now: datetime, hour: int, last: date | None) -> bool:
    """Once a UTC day, at the first pass from ``hour`` on."""
    return now.hour >= hour and last != now.date()


def _upkeep_pass(hour: int, last_nightly: date | None, now: datetime) -> date | None:
    """collection-purge, group-gc and, when due, the nightly. A failed step is logged and retried by the next pass; returns the day of the
    last nightly that ran."""
    for name, job in (("collection purge", _collection_purge), ("group-gc", _group_gc)):
        try:
            job()
        except (RunnerError, psycopg.Error, OperationalError, InterfaceError, OSError) as exc:
            log(f"{name} pass failed: {_first_line(exc)}")
    if not _nightly_due(now, hour, last_nightly):
        return last_nightly
    try:
        if os.environ.get("PG_MIGRATE_URL", "").strip():
            _nightly(migrate_url(), every_leaf=False)
        else:
            log("nightly without PG_MIGRATE_URL: tombstoned points purged only; rebuilding the indexes of safe mode needs the migrate credential")
            _tombstones_only()
        return now.date()
    except (RunnerError, psycopg.Error, OperationalError, InterfaceError, OSError) as exc:
        log(f"nightly failed (retried next pass): {_first_line(exc)}")
        return last_nightly


def _upkeep_watch(interval: float) -> None:
    hour = nightly_hour()
    log(f"upkeep worker running (every {interval:g}s; nightly from {hour:02d}:00 UTC)")
    last: date | None = None
    while True:
        last = _upkeep_pass(hour, last, datetime.now(timezone.utc))
        time.sleep(interval)


def main(argv: list[str]) -> int:
    try:
        cmd = argv[0] if argv else ""
        if cmd in ("placement", "build-indexes", "nightly"):
            try:
                placement.check_build_settings()
            except ValueError as exc:
                raise RunnerError(EXIT_CONFIG, str(exc)) from exc
        if cmd in ("placement", "analyze"):        # a malformed interval never fixes itself: exit 2 here, not a failure on every pass
            try:
                kg_stats.every_s()
                partitions.keep_days_from_env()
            except ValueError as exc:
                raise RunnerError(EXIT_CONFIG, str(exc)) from exc
        if cmd == "recount" and len(argv) in (1, 2):
            if len(argv) == 2 and not placement.is_org_id(argv[1]):
                raise RunnerError(EXIT_CONFIG, USAGE)
            busy = failed = 0
            with psycopg.connect(_jobs_url(), autocommit=True) as jobs:
                for org in argv[1:] or fold.orgs_to_recount(jobs):
                    try:
                        done = fold.recount_org(jobs, org)
                    except psycopg.Error as exc:       # a held org (25006) or a database error: reported, the next run retries it
                        failed += 1
                        log(f"org {org}: failed: {_first_line(exc)}")
                        continue
                    busy += done is None
                    log(f"org {org}: " + ("busy (a fold or recount holds it; run again)" if done is None else ", ".join(f"collection {c} space {s}: {n}" for c, s, n in done) or "no points"))
            return EXIT_PARTIAL if busy or failed else 0
        if cmd == "fold" and (len(argv) == 1 or (len(argv) in (2, 3) and argv[1] == "--watch")):
            if len(argv) == 1:
                return _fold_log(*_fold_pass())
            _fold_watch(_interval(argv[2:], 30.0))
            return 0
        if cmd == "group-gc" and len(argv) == 1:
            return _group_gc()
        if cmd in ("collection-purge", "upkeep"):        # a bad setting never fixes itself: exit 2 here, not a failure on every pass
            try:
                upkeep.collection_grace_s()
                nightly_hour()
            except ValueError as exc:
                raise RunnerError(EXIT_CONFIG, str(exc)) from exc
        if cmd == "collection-purge" and argv[1:] in ([], ["--dry-run"]):
            return _collection_purge(dry_run=len(argv) == 2)
        if cmd == "upkeep" and (len(argv) == 1 or (len(argv) in (2, 3) and argv[1] == "--watch")):
            _jobs_url()
            if len(argv) == 1:
                return max(_collection_purge(), _group_gc())
            _upkeep_watch(_interval(argv[2:], UPKEEP_EVERY_S))
            return 0
        if cmd == "nightly" and (len(argv) == 1 or argv[1:] == ["--all"]):
            return _nightly(migrate_url(), every_leaf=len(argv) == 2)
        if cmd == "analyze" and len(argv) == 1:
            log(f"kg tables analyzed: {', '.join(_analyze_pass(migrate_url())) or 'none'}")
            return 0
        if cmd == "build-indexes" and len(argv) == 1:
            log(f"indexes ensured: {', '.join(_build_indexes(migrate_url())) or 'none'}")
            return 0
        if cmd == "monthly":
            drop, split, keep = _monthly_argv(argv[1:])
            try:
                split_max = partitions.split_max_rows() if split else None
            except ValueError as exc:
                raise RunnerError(EXIT_CONFIG, str(exc)) from exc
            bad = _owner_pass(migrate_url(), lambda owner: _monthly(owner, keep, drop_with_rows=drop, split_max=split_max))
            return EXIT_PARTIAL if bad else 0
        if not (cmd == "placement" and (len(argv) == 1 or (len(argv) in (2, 3) and argv[1] == "--watch"))):
            raise RunnerError(EXIT_CONFIG, USAGE)
        url = migrate_url()
        if len(argv) > 1:
            _jobs_url()                       # a missing PG_JOBS_URL never fixes itself: exit 2 here, not an endless retry
            _watch(url, _interval(argv[2:], 1.0))
            return 0
        done, failed, refused = _placement_pass(url)
        log(_summary(done, failed, refused))
        return EXIT_REFUSED if refused else EXIT_FAILED if failed else 0
    except RunnerError as exc:
        log(str(exc))
        return exc.code
    except Exception as exc:
        log(f"failed: {_first_line(exc)}")
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
