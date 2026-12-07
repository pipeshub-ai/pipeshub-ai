"""Upkeep of the vector tables that no write does for itself. Every job is idempotent, resumable (a batch is one transaction, so a
kill loses at most that batch), and safe to run twice at once (one advisory lock per org and job, ``SKIP LOCKED`` on the rows).

Jobs role (``jobs``: a psycopg connection; the tables are org data behind row-level security and its policies see every org):
* :func:`group_gc`: membership rows of groups that no point refers to any more.
* :func:`purge_tombstones` / :func:`drop_tombstones`: the physical delete behind HNSW safe mode (pgvector before 0.8.4).
* :func:`collection_purge`: the rows of collections marked deleting (a rebuild, a dropped strategy), then their catalog rows.
Owner credential (``owner``: a SQLAlchemy connection outside a transaction, as in ``lib.ddl``):
* :func:`reindex_leaf`: rebuild the vector indexes of a leaf and vacuum it once (safe mode's nightly step).

Safe-mode nightly, in this order so that a kill at any point is repaired by the next run: purge the points of tombstoned rows (the
tombstones stay), rebuild the vector index of every leaf that still has tombstones, then drop the tombstones that no point has.
"""
import os
from collections.abc import Callable
from datetime import datetime

import psycopg
from sqlalchemy import Connection

from db.lib import fold, placement

BATCH = 5000
GC_LOCK, PURGE_LOCK, NIGHTLY_LOCK, COLLECTION_LOCK = 7362, 7363, 7365, 7367
GROUP_GRACE = "1 hour"          # a group row younger than this is never collected: its writer may not have committed its points yet
COLLECTION_GRACE_S = 3600       # a collection marked deleting keeps its rows this long: a writer that resolved it before the mark may still commit
COLLECTION_GRACE_MIN_S = 600


GC = """
WITH dead AS (
  SELECT g.collection_id, g.group_key FROM retrieval.point_groups g
   WHERE g.org_id = %(org)s AND g.computed_at < now() - %(grace)s::interval
     AND NOT EXISTS (SELECT 1 FROM retrieval.points p WHERE p.org_id = %(org)s AND p.collection_id = g.collection_id AND p.group_key = g.group_key)
   ORDER BY g.collection_id, g.group_key LIMIT %(batch)s FOR UPDATE OF g SKIP LOCKED),
mem AS (DELETE FROM retrieval.group_members m USING dead d
         WHERE m.org_id = %(org)s AND m.collection_id = d.collection_id AND m.group_key = d.group_key RETURNING 1),
grp AS (DELETE FROM retrieval.point_groups g USING dead d
         WHERE g.org_id = %(org)s AND g.collection_id = d.collection_id AND g.group_key = d.group_key RETURNING 1)
SELECT (SELECT count(*) FROM grp)"""

# The points of tombstoned rows, locked first with their tombstones (a writer that holds one is skipped: it is reviving it; one that
# revived and committed since this statement's snapshot has deleted the tombstone, which the lock recheck then sees), with their text. Postings and
# the point count were settled when the tombstone was written. The tombstones stay until the index is rebuilt.
PURGE = """
WITH victims AS (
  SELECT p.point_sk FROM retrieval.points p JOIN retrieval.point_tombstones t ON t.org_id = p.org_id AND t.point_sk = p.point_sk
   WHERE p.org_id = %(org)s ORDER BY p.point_sk LIMIT %(batch)s FOR UPDATE OF p, t SKIP LOCKED),
txt AS (DELETE FROM retrieval.point_text x USING victims v WHERE x.org_id = %(org)s AND x.point_sk = v.point_sk RETURNING 1),
pts AS (DELETE FROM retrieval.points d USING victims v WHERE d.org_id = %(org)s AND d.point_sk = v.point_sk RETURNING 1)
SELECT (SELECT count(*) FROM pts)"""

DROP = """
WITH d AS (
  DELETE FROM retrieval.point_tombstones t WHERE t.org_id = %(org)s AND t.point_sk IN (
    SELECT s.point_sk FROM retrieval.point_tombstones s WHERE s.org_id = %(org)s
       AND (%(leaves)s::text[] IS NULL OR s.tableoid::regclass::text = ANY(%(leaves)s::text[]))
       AND NOT EXISTS (SELECT 1 FROM retrieval.points p WHERE p.org_id = %(org)s AND p.point_sk = s.point_sk) LIMIT %(batch)s)
  RETURNING 1)
SELECT count(*) FROM d"""

class PoolerError(RuntimeError):
    """The connection does not keep a session lock (a transaction-mode pooler)."""


def nightly_lock(jobs: psycopg.Connection) -> bool:
    """Take the session-level lock of the whole nightly run on this connection (False: another nightly is running). It is released when
    the connection closes, so a killed run never leaves it held. Raises PoolerError when the connection is behind a pooler that would
    drop it: the lock is proved held by a separate statement, as the migrate lock is."""
    if len({jobs.execute("SELECT pg_backend_pid()").fetchone()[0] for _ in range(3)}) > 1:
        raise PoolerError("PG_JOBS_URL points at a connection pooler; use the direct address")
    if not jobs.execute("SELECT pg_try_advisory_lock(%s, 0)", (NIGHTLY_LOCK,)).fetchone()[0]:
        return False
    if not jobs.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid() "
                        "AND classid = %s", (NIGHTLY_LOCK,)).fetchone()[0]:
        raise PoolerError("the session advisory lock is not held after it was taken: PG_JOBS_URL points at a connection pooler; use the direct address")
    return True


def _one(jobs: psycopg.Connection, org: str, lock_class: int, sql: str, leaves: list[str] | None = None) -> int:
    with jobs.transaction():
        if not fold.org_lock(jobs, org, lock_class):
            return fold.BUSY
        return jobs.execute(sql, {"org": org, "batch": BATCH, "grace": GROUP_GRACE, "leaves": leaves}).fetchone()[0]


def group_gc_org(jobs: psycopg.Connection, org: str) -> int:
    return _one(jobs, org, GC_LOCK, GC)


def purge_org(jobs: psycopg.Connection, org: str) -> int:
    return _one(jobs, org, PURGE_LOCK, PURGE)


def drop_org(jobs: psycopg.Connection, org: str, leaves: list[str] | None = None) -> int:
    return _one(jobs, org, PURGE_LOCK, DROP, leaves)


Result = tuple[dict[str, int], dict[str, str]]       # (org -> rows done, org -> first line of the error)


def group_gc(jobs: psycopg.Connection) -> Result:
    """Delete the membership rows of groups that have no point (and are older than :data:`GROUP_GRACE`); points never lose their
    group, search treats a missing group as "no membership"."""
    return fold.each_org(jobs, fold.orgs_to_recount(jobs), group_gc_org, BATCH)


def tombstoned_orgs(jobs: psycopg.Connection) -> list[str]:
    return [r[0] for r in jobs.execute("SELECT DISTINCT org_id FROM retrieval.point_tombstones ORDER BY 1")]


def purge_tombstones(jobs: psycopg.Connection) -> Result:
    return fold.each_org(jobs, tombstoned_orgs(jobs), purge_org, BATCH)


def drop_tombstones(jobs: psycopg.Connection, tombstone_leaves: list[str] | None = None) -> Result:
    """Drop the tombstones whose point is gone (only those held in ``tombstone_leaves`` when given)."""
    return fold.each_org(jobs, tombstoned_orgs(jobs), lambda j, org: drop_org(j, org, tombstone_leaves), BATCH)


# For each org with tombstones: the leaf they sit in, and the leaf of the points tree that holds the org's points (its own LIST leaf if it
# has one, else the hash leaf its id falls in).
LEAF_PAIRS = """
SELECT tl.org_id, tl.oid::regclass::text, pg_get_expr(tc.relpartbound, tc.oid),
       (SELECT pl.relid::regclass::text FROM pg_partition_tree('retrieval.points') pl JOIN pg_class pc ON pc.oid = pl.relid
         WHERE pl.isleaf AND pg_get_expr(pc.relpartbound, pc.oid) = pg_get_expr(tc.relpartbound, tc.oid)) AS same_bound,
       (SELECT pl.relid::regclass::text FROM pg_partition_tree('retrieval.points') pl JOIN pg_class pc ON pc.oid = pl.relid
         WHERE pl.isleaf AND (pg_get_expr(pc.relpartbound, pc.oid) = format('FOR VALUES IN (%L)', tl.org_id)
            OR (pg_get_expr(pc.relpartbound, pc.oid) ~ 'modulus'
                AND NOT EXISTS (SELECT 1 FROM pg_class o WHERE o.relnamespace = 'retrieval'::regnamespace AND o.relname = 'points_o_' || tl.org_id)
                AND satisfies_hash_partition('retrieval.points_default'::regclass::oid,
                      (regexp_match(pg_get_expr(pc.relpartbound, pc.oid), 'modulus (\\d+), remainder (\\d+)'))[1]::int,
                      (regexp_match(pg_get_expr(pc.relpartbound, pc.oid), 'modulus (\\d+), remainder (\\d+)'))[2]::int, tl.org_id)))) AS holder
  FROM (SELECT DISTINCT org_id, tableoid AS oid FROM retrieval.point_tombstones) tl JOIN pg_class tc ON tc.oid = tl.oid"""


def tombstoned_leaves(jobs: psycopg.Connection) -> dict[str, str | None]:
    """Tombstone leaf -> the points leaf to rebuild, from the catalog. None: the leaf holds tombstones of an org whose points are in
    another kind of leaf (an org that is only partly placed): nothing is rebuilt or dropped for it."""
    pairs: dict[str, str | None] = {}
    for _, tomb, _, same_bound, holder in jobs.execute(LEAF_PAIRS).fetchall():
        ok = holder is not None and holder == same_bound
        pairs[tomb] = (same_bound if ok else None) if pairs.get(tomb, same_bound) is not None else None
    return pairs


def reindex_leaf(owner: Connection, leaf: str, report: Callable[[str], None] | None = None) -> list[str]:
    """Rebuild the vector indexes of ``leaf`` (``REINDEX INDEX CONCURRENTLY``, so reads and writes go on) and vacuum it once: the
    fresh indexes hold no dead rows, so the vacuum does the cleanup that autovacuum is told not to do. Leftovers of an interrupted
    run are dropped first. Returns the indexes rebuilt."""
    for (ix,) in owner.exec_driver_sql(
            "SELECT i.indexrelid::regclass::text FROM pg_index i WHERE i.indrelid = %s::regclass AND NOT i.indisvalid "
            "AND i.indexrelid::regclass::text ~ '_cc(new|old)[0-9]*$'", (leaf,)).fetchall():
        owner.exec_driver_sql(f"DROP INDEX CONCURRENTLY IF EXISTS {ix}")
    names = [r[0] for r in owner.exec_driver_sql(
        "SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am a ON a.oid = c.relam "
        "WHERE i.indrelid = %s::regclass AND i.indisvalid AND a.amname = 'hnsw' ORDER BY 1", (leaf,))]
    if names:
        plan = placement._plan(owner, leaf, None, placement._spaces(owner))
        if report:
            report(f"{leaf}: rebuilding {len(names)} index(es) with {plan.memory_mb} MB and {plan.workers} worker(s)")
        owner.exec_driver_sql(f"SET maintenance_work_mem = '{plan.memory_mb}MB'")
        owner.exec_driver_sql(f"SET max_parallel_maintenance_workers = {plan.workers}")
        try:
            for ix in names:
                owner.exec_driver_sql(f"REINDEX INDEX CONCURRENTLY {ix}")
        finally:
            owner.exec_driver_sql("RESET maintenance_work_mem")
            owner.exec_driver_sql("RESET max_parallel_maintenance_workers")
    owner.exec_driver_sql(f"VACUUM (INDEX_CLEANUP ON) {leaf}")
    return names


# ---- collections marked deleting ---------------------------------------------------------------------------------------------------
# A collection marked deleting is unreachable by every reader, and its name can be created again under a new id, so every row that
# still carries the old id is dead. Per org, in this order: the postings, the points (with their text and tombstones), then once no
# point is left the groups and memberships, then under the fold's own lock the counters and term frequencies (a fold running at the
# same time would write them back). The catalog row goes only when no point, group or posting of the id is left in any org.

COLLECTION_GRACE_MAX_S = 31_536_000

# In HNSW safe mode a point is not deleted but tombstoned, as a safe-mode record delete does: the nightly deletes it after its leaf's
# index is rebuilt, and the catalog row waits for that.
COLL_POINTS = """
WITH victims AS (
  SELECT p.point_sk FROM retrieval.points p WHERE p.org_id = %(org)s AND p.collection_id = %(cid)s
   ORDER BY p.group_key LIMIT %(batch)s FOR UPDATE OF p SKIP LOCKED),
txt AS (DELETE FROM retrieval.point_text x USING victims v WHERE x.org_id = %(org)s AND x.point_sk = v.point_sk RETURNING 1),
tmb AS (DELETE FROM retrieval.point_tombstones t USING victims v WHERE t.org_id = %(org)s AND t.point_sk = v.point_sk RETURNING 1),
pts AS (DELETE FROM retrieval.points d USING victims v WHERE d.org_id = %(org)s AND d.point_sk = v.point_sk RETURNING 1)
SELECT (SELECT count(*) FROM pts)"""

COLL_TOMBSTONE = """
WITH victims AS (
  SELECT p.point_sk FROM retrieval.points p WHERE p.org_id = %(org)s AND p.collection_id = %(cid)s
     AND NOT EXISTS (SELECT 1 FROM retrieval.point_tombstones t WHERE t.org_id = %(org)s AND t.point_sk = p.point_sk)
   ORDER BY p.group_key LIMIT %(batch)s FOR UPDATE OF p SKIP LOCKED),
ins AS (INSERT INTO retrieval.point_tombstones (org_id, point_sk) SELECT %(org)s, v.point_sk FROM victims v ON CONFLICT DO NOTHING RETURNING 1)
SELECT (SELECT count(*) FROM ins)"""

COLL_HAS_POINTS = "SELECT EXISTS (SELECT 1 FROM retrieval.points p WHERE p.org_id = %(org)s AND p.collection_id = %(cid)s)"

# (table, primary key): every key leads with org_id; those that go on with collection_id are read in key order
COLL_POSTINGS = ("postings", "org_id, collection_id, space_id, term, point_sk")
COLL_GROUPS = (("group_members", "org_id, collection_id, group_key, kind, member_id"), ("point_groups", "org_id, collection_id, group_key"))
COLL_COUNTS = (("lexical_term_delta", "org_id, seq"), ("lexical_df", "org_id, collection_id, space_id, term"), ("lexical_df_delta", "org_id, seq"),
               ("collection_stats", "org_id, collection_id, space_id"), ("member_stats", "org_id, collection_id, space_id, kind, member_id"),
               ("lexical_df_pending", "org_id, collection_id, space_id"), ("lexical_bound_pending", "org_id, collection_id, space_id"))


def _prefix_delete(table: str, key: str) -> str:
    return (f"DELETE FROM retrieval.{table} WHERE org_id = %(org)s AND ({key}) IN ("
            f"SELECT {key} FROM retrieval.{table} WHERE org_id = %(org)s AND collection_id = %(cid)s LIMIT %(batch)s)")


def collection_grace_s() -> int:
    """PG_COLLECTION_PURGE_GRACE_S (whole seconds, 600 to a year; default one hour). ValueError names a bad value."""
    raw = os.environ.get("PG_COLLECTION_PURGE_GRACE_S", "").strip()
    if not raw:
        return COLLECTION_GRACE_S
    if not raw.isdigit() or not COLLECTION_GRACE_MIN_S <= int(raw) <= COLLECTION_GRACE_MAX_S:
        raise ValueError(f"PG_COLLECTION_PURGE_GRACE_S must be whole seconds from {COLLECTION_GRACE_MIN_S} to {COLLECTION_GRACE_MAX_S}, got {raw!r}")
    return int(raw)


def deleting_collections(jobs: psycopg.Connection, grace_s: int) -> list[tuple[int, datetime]]:
    """The collections marked deleting longer than ``grace_s`` ago whose catalog row is still there: (collection_id, deleting_since)."""
    return [(r[0], r[1]) for r in jobs.execute("SELECT collection_id, deleting_since FROM retrieval.collection_purge_due(%s)", (grace_s,))]


def collection_orgs(jobs: psycopg.Connection) -> list[str]:
    """Every org that can hold vector rows (each one that ever wrote a point has a space)."""
    return [r[0] for r in jobs.execute("SELECT DISTINCT org_id FROM retrieval.org_spaces ORDER BY 1")]


WAITING = -2        # what an org's step returns when only tombstoned points are left: the nightly deletes them, the next pass the rest


def collection_purge_org(jobs: psycopg.Connection, org: str, cid: int, *, safe_mode: bool) -> int:
    """One batch of the collection's rows in ``org``, one transaction: postings first, then points; once no point is left, the groups,
    then the counters. Returns the rows done: 0 when nothing is left in this org, :data:`fold.BUSY` when another purge (or the fold,
    for the counters) holds the org, :data:`WAITING` when only points the nightly has still to delete are left (safe mode)."""
    p = {"org": org, "cid": cid, "batch": BATCH}
    with jobs.transaction():
        if not fold.org_lock(jobs, org, COLLECTION_LOCK):
            return fold.BUSY
        if n := jobs.execute(_prefix_delete(*COLL_POSTINGS), p).rowcount:
            return n
        if n := jobs.execute(COLL_TOMBSTONE if safe_mode else COLL_POINTS, p).fetchone()[0]:
            return n
        if jobs.execute(COLL_HAS_POINTS, p).fetchone()[0]:
            return WAITING
        for table, key in COLL_GROUPS:
            if n := jobs.execute(_prefix_delete(table, key), p).rowcount:
                return n
        if not fold.org_lock(jobs, org):
            return fold.BUSY
        fold.keeps_bounds(jobs)
        return sum(jobs.execute(_prefix_delete(table, key), p).rowcount for table, key in COLL_COUNTS)


def _purge_orgs(jobs: psycopg.Connection, orgs: list[str], cid: int, safe_mode: bool) -> tuple[dict[str, int], dict[str, str], bool]:
    """Each org until it is clean or has had :data:`fold.MAX_BATCHES` transactions: (org -> rows done, org -> error or busy, every org
    clean). An org that fails is left for the next pass and does not hold up the others."""
    done: dict[str, int] = {}
    failed: dict[str, str] = {}
    clean = True
    for org in orgs:
        n = 1
        try:
            for _ in range(fold.MAX_BATCHES):
                if (n := collection_purge_org(jobs, org, cid, safe_mode=safe_mode)) <= 0:
                    break
                done[org] = done.get(org, 0) + n
        except psycopg.Error as exc:
            failed[org] = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            clean = False
            continue
        if n == fold.BUSY:
            failed[org] = "busy (another run of the job holds it)"
        clean = clean and n == 0
    return done, failed, clean


def collection_count(jobs: psycopg.Connection, org: str, cid: int) -> int:
    """The points of the collection in ``org`` (for a dry run; counted up to a million and one)."""
    return jobs.execute("SELECT count(*) FROM (SELECT 1 FROM retrieval.points WHERE org_id = %s AND collection_id = %s LIMIT 1000001) x",
                        (org, cid)).fetchone()[0]


CollectionResult = tuple[dict[int, dict[str, int]], dict[str, str], list[int]]   # (cid -> org -> rows done or counted, org -> error, cids removed)


def collection_purge(jobs: psycopg.Connection, *, safe_mode: bool, grace_s: int | None = None, dry_run: bool = False) -> CollectionResult:
    """Delete the rows of every collection marked deleting longer than the grace ago, org by org (each org bounded per pass, as the
    other jobs), then the catalog row of each collection no org holds a row of any more (it is how the next pass finds what is left).
    ``dry_run`` counts the points per org and writes nothing."""
    grace = collection_grace_s() if grace_s is None else grace_s
    done: dict[int, dict[str, int]] = {}
    failed: dict[str, str] = {}
    removed: list[int] = []
    due = deleting_collections(jobs, grace)
    orgs = collection_orgs(jobs) if due else []
    for cid, _ in due:
        if dry_run:
            done[cid] = {org: n for org in orgs if (n := collection_count(jobs, org, cid))}
            continue
        done[cid], bad, clean = _purge_orgs(jobs, orgs, cid, safe_mode)
        failed.update({f"{org} (collection {cid})": msg for org, msg in bad.items()})
        if clean and jobs.execute("SELECT purged_id FROM retrieval.collection_purge_mark(%s::smallint, %s)", (cid, grace)).fetchone():
            removed.append(cid)
    if not dry_run:
        jobs.execute("SELECT retrieval.sweep_purged_collections()")
    return done, failed, removed
