"""A repository's manifest as rows, not one JSON file: what the server holds for each path, with counters kept in the transaction that changes the rows.

``files.json`` was read whole and rewritten whole for every upload batch, so a push cost the size of the repository once per batch. Here a batch
touches its own rows: ``sqlite3`` (WAL), one transaction per batch, the counters (``file_count``, ``total_bytes``) updated beside the rows they count.

A row names its bytes by sha (``staging/<sha[:2]>/<sha>``), so uploading a path again never overwrites bytes that a build is publishing.
``state``: 0 committed (the bytes are in the current generation), 1 staged (the bytes are in staging), 2 missing (the row is known, its bytes are
not held: the next diff asks for them again).
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

COMMITTED, STAGED, MISSING = 0, 1, 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, sha TEXT NOT NULL, size INTEGER NOT NULL, blocks INTEGER NOT NULL DEFAULT 0,
                                  state INTEGER NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS files_sha ON files (sha) WHERE state = 1;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL) WITHOUT ROWID;
"""

# Added by the versioned-rows release; all of it additive, so the code before it still reads and writes ``files`` correctly and ignores the rest.
_VERSIONED = """
CREATE TABLE IF NOT EXISTS history (path TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL, blocks INTEGER NOT NULL DEFAULT 0,
                                    mtime_ns INTEGER NOT NULL DEFAULT 0, born INTEGER NOT NULL, died INTEGER, PRIMARY KEY (path, born)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pins (id INTEGER PRIMARY KEY AUTOINCREMENT, g INTEGER NOT NULL, lease_until REAL NOT NULL, owner TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS sync_cursor (connector_id TEXT PRIMARY KEY, g_synced INTEGER NOT NULL, fingerprint TEXT NOT NULL DEFAULT '') WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gc_candidates (sha TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS resend (path TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS damaged (path TEXT PRIMARY KEY, sha TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS files_born ON files (born);
CREATE INDEX IF NOT EXISTS files_sha_all ON files (sha);
CREATE INDEX IF NOT EXISTS history_died ON history (died);
CREATE INDEX IF NOT EXISTS history_sha ON history (sha);
"""
SCHEMA_VERSION = 1

# What the repository holds on disk, counted in inodes, a block-rounded size for each. ``refs`` keeps, for each sha, how many rows name it (``n_all``:
# staged and committed current rows and history versions; a missing row holds no bytes) and how many of those have a file of their own in a generation
# tree (``n_ch``: committed rows and history versions). The bytes of one sha are one object (``objects/<sha>``), which the first path placed in a
# generation takes over by a hard link; every further path has an inode of its own (a copy or a clone), so the sha costs ``blocks x max(1, n_ch)``:
# staged copies of it share the object and cost nothing more until they are committed. Triggers keep ``refs`` and the ``physical_bytes`` counter in step
# in the transaction of whatever changes a row, so no writer has to remember to. (The object's own inode outlives the path it was linked to when that
# path goes while others stay: at most one block-rounded size per sha, until the last row naming it is gone and the object is removed.)
_ROW_BYTES = "MAX({r}.blocks, (({r}.size + 4095) / 4096) * 4096)"
_COST = "COALESCE((SELECT blocks * (CASE WHEN n_all > 0 THEN MAX(1, n_ch) ELSE 0 END) FROM refs WHERE sha = {r}.sha), 0)"


def _refs_triggers() -> str:
    out = []
    for table, held, own in (("files", "({r}.state != 2)", "({r}.state = 0)"), ("history", "1", "1")):
        def add(r: str, held: str = held, own: str = own) -> str:
            h, o = held.format(r=r), own.format(r=r)
            return f"""
            UPDATE meta SET v = CAST(MAX(CAST(v AS INTEGER) - {_COST.format(r=r)}, 0) AS TEXT) WHERE k = 'physical_bytes' AND {h};
            INSERT INTO refs (sha, n_all, n_ch, blocks) SELECT {r}.sha, 1, {o}, {_ROW_BYTES.format(r=r)} WHERE {h}
              ON CONFLICT(sha) DO UPDATE SET n_all = n_all + 1, n_ch = n_ch + {o}, blocks = MAX(blocks, excluded.blocks);
            UPDATE meta SET v = CAST(CAST(v AS INTEGER) + {_COST.format(r=r)} AS TEXT) WHERE k = 'physical_bytes' AND {h};"""

        def drop(r: str, held: str = held, own: str = own) -> str:
            h, o = held.format(r=r), own.format(r=r)
            return f"""
            UPDATE meta SET v = CAST(MAX(CAST(v AS INTEGER) - {_COST.format(r=r)}, 0) AS TEXT) WHERE k = 'physical_bytes' AND {h};
            UPDATE refs SET n_all = n_all - 1, n_ch = n_ch - {o} WHERE sha = {r}.sha AND {h};
            DELETE FROM refs WHERE sha = {r}.sha AND n_all <= 0;
            UPDATE meta SET v = CAST(CAST(v AS INTEGER) + {_COST.format(r=r)} AS TEXT) WHERE k = 'physical_bytes' AND {h};"""

        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_ins AFTER INSERT ON {table} BEGIN {add('new')} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_del AFTER DELETE ON {table} BEGIN {drop('old')} END;")
        cols = "sha, state" if table == "files" else "sha"
        when = "old.sha != new.sha OR old.state != new.state" if table == "files" else "old.sha != new.sha"
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_upd AFTER UPDATE OF {cols} ON {table} WHEN {when} BEGIN {drop('old')} {add('new')} END;")
    return "\n".join(out)


_REFS = ("CREATE TABLE IF NOT EXISTS refs (sha TEXT PRIMARY KEY, n_all INTEGER NOT NULL, n_ch INTEGER NOT NULL, blocks INTEGER NOT NULL) WITHOUT ROWID;\n"
         "INSERT OR IGNORE INTO meta (k, v) VALUES ('physical_bytes', '0');\n" + _refs_triggers())

# (distinct shas, bytes) from the rows themselves, by the rule above: what ``refs`` and ``physical_bytes`` must equal.
_RECOUNT_ROWS = ("SELECT sha, size, blocks, 0 AS ch FROM files WHERE state = 1 UNION ALL SELECT sha, size, blocks, 1 FROM files WHERE state = 0 "
                 "UNION ALL SELECT sha, size, blocks, 1 FROM history")


# Databases whose schema this process has already made current, by path and the file's identity (a database deleted and made again is prepared again).
_PREPARED: dict[str, tuple[int, int]] = {}
_PREPARE_LOCK = threading.Lock()
# What a database must hold for a read to go ahead without the write path (every table and index the readers and writers use).
_REQUIRED = frozenset({"files", "meta", "history", "pins", "sync_cursor", "gc_candidates", "resend", "damaged", "files_sha", "files_born", "files_sha_all", "history_died",
                       "history_sha", "refs", "files_refs_ins", "files_refs_del", "files_refs_upd", "history_refs_ins", "history_refs_del", "history_refs_upd"})


def _identity(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


class ManifestDB:
    """Short-lived connections (one per call, one transaction per ``tx``): safe across threads, nothing held open between calls."""

    def __init__(self, path: Path, guard: Callable[[sqlite3.Connection], Callable[[], None] | None] | None = None) -> None:
        self.path = path
        self.guard = guard  # run on the write connection once it holds the write lock: None to go on, or what must be repaired first (outside the transaction)

    def exists(self) -> bool:
        return self.path.is_file()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _prepared(self) -> bool:
        try:
            return _PREPARED.get(str(self.path)) == _identity(self.path)
        except OSError:
            return False

    def _connect(self) -> sqlite3.Connection:
        """A connection for writing. The schema is made (or brought up to date) once per process for each database file, not on every connection."""
        if self._prepared():
            return self._open()
        with _PREPARE_LOCK:
            conn = self._open()
            try:
                if self._prepare(conn):
                    _PREPARED[str(self.path)] = _identity(self.path)
            except BaseException:
                conn.close()
                raise
            return conn

    @staticmethod
    def _prepare(conn: sqlite3.Connection, wait: bool = True) -> bool:
        """Make the schema current. False when the object count could not be made yet (it is tried again on the next write connection)."""
        conn.executescript(_SCHEMA)
        columns = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        for column in ("born", "mtime_ns"):
            if column not in columns:
                with contextlib.suppress(sqlite3.OperationalError):  # another connection added it first
                    conn.execute(f"ALTER TABLE files ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        conn.executescript(_VERSIONED)
        conn.executescript(_REFS)
        return ManifestDB._backfill_refs(conn, wait)

    @staticmethod
    def _backfill_refs(conn: sqlite3.Connection, wait: bool = True) -> bool:
        """Once per database: count the rows that already exist (made before ``refs`` did) and set ``physical_bytes`` from them.
        Whether it is done (False when the database stayed busy: the next open tries again)."""
        if conn.execute("SELECT 1 FROM meta WHERE k = 'refs_built'").fetchone():
            return True
        conn.execute("PRAGMA busy_timeout = 50")  # fail fast, so the loop below decides how long to wait
        for attempt in range(100 if wait else 1):  # another process may be writing: wait for it, and say so if it does not let go
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError:
                if not wait:  # a reader does not wait: the next write connection counts
                    conn.execute("PRAGMA busy_timeout = 60000")
                    return False
                if attempt == 99:
                    logging.getLogger(__name__).warning("local repo: could not count the objects of %s (the database stayed busy); it is counted on a later open", conn.execute("PRAGMA database_list").fetchone()[2])
                    conn.execute("PRAGMA busy_timeout = 60000")
                    return False
                time.sleep(0.05)
        try:
            if not conn.execute("SELECT 1 FROM meta WHERE k = 'refs_built'").fetchone():
                conn.execute("DELETE FROM refs")
                # the triggers are not firing for this bulk insert into refs itself; it counts files and history together
                conn.execute(f"INSERT INTO refs (sha, n_all, n_ch, blocks) SELECT sha, COUNT(*), SUM(ch), MAX({_ROW_BYTES.format(r='u')}) "
                             f"FROM ({_RECOUNT_ROWS}) u GROUP BY sha")
                conn.execute("UPDATE meta SET v = CAST((SELECT COALESCE(SUM(blocks * MAX(1, n_ch)), 0) FROM refs) AS TEXT) WHERE k = 'physical_bytes'")
                conn.execute("INSERT INTO meta (k, v) VALUES ('refs_built', '1')")
                conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('refs_seq', COALESCE((SELECT v FROM meta WHERE k = 'change_seq'), '0'))")
            conn.execute("COMMIT")
            return True
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA busy_timeout = 60000")

    def ensure(self) -> None:
        """Make the schema and the object counts current, waiting for a writer if one holds the lock (the open path; a read never waits)."""
        if not self._prepared():
            self._connect().close()

    def _prepare_for_read(self) -> None:
        """Bring the database up to date for a reader without waiting for anyone: if the write lock is held, the reader goes on with what is there
        (the object counts it would have made wait for the next write connection) and the schema is tried again on the next read."""
        if not _PREPARE_LOCK.acquire(blocking=False):
            return
        try:
            conn = self._open()
            try:
                conn.execute("PRAGMA busy_timeout = 0")
                if self._prepare(conn, wait=False):
                    _PREPARED[str(self.path)] = _identity(self.path)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
            finally:
                conn.close()
        finally:
            _PREPARE_LOCK.release()

    def _connect_read(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _current(self) -> bool:
        """Whether the database already has the whole schema, found by reading it (no lock is taken, nothing is written)."""
        if not self.path.is_file():
            return False
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        try:
            conn.execute("PRAGMA query_only = ON")
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if not _REQUIRED <= have:
                return False
            columns = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            return {"born", "mtime_ns"} <= columns and conn.execute("SELECT 1 FROM meta WHERE k = 'refs_built'").fetchone() is not None
        except sqlite3.DatabaseError:
            return False
        finally:
            conn.close()

    def _begin(self) -> sqlite3.Connection:
        """A connection inside ``BEGIN IMMEDIATE`` whose guard has passed. A guard that finds something to repair (an earlier release wrote since this
        call looked) gets the transaction rolled back, the repair made, and the write lock taken again, so nothing is written over what the repair
        had to derive from."""
        for _ in range(3):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                repair = self.guard(conn) if self.guard is not None else None
                if repair is None:
                    return conn
                conn.execute("ROLLBACK")
            except BaseException:
                conn.close()
                raise
            conn.close()
            repair()
        raise sqlite3.OperationalError("an earlier release kept writing to this repository")

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction: committed when the block ends, rolled back when it raises."""
        conn = self._begin()
        try:
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """A connection that cannot write: it never takes the write lock, so it does not wait behind a writer (WAL), and a write on it raises.

        A database that does not exist yet, or that an earlier release made, is brought up to date first (once), without waiting for a writer: behind a
        held write lock the read goes on with what is there; a database that is already current is only read."""
        if not self._prepared():
            if self._current():
                with contextlib.suppress(OSError):
                    _PREPARED[str(self.path)] = _identity(self.path)
            else:
                self._prepare_for_read()
        conn = self._connect_read()
        try:
            yield conn
        finally:
            conn.close()

    # ---- meta and counters (read inside a transaction or on their own)
    @staticmethod
    def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
        row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row[0] if row else default

    @staticmethod
    def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:  # noqa: ANN401
        conn.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (key, str(value)))

    @classmethod
    def counters(cls, conn: sqlite3.Connection) -> tuple[int, int]:
        return int(cls.get_meta(conn, "file_count", "0") or 0), int(cls.get_meta(conn, "total_bytes", "0") or 0)

    @classmethod
    def bump(cls, conn: sqlite3.Connection, files: int, size: int) -> None:
        count, total = cls.counters(conn)
        cls.set_meta(conn, "file_count", count + files)
        cls.set_meta(conn, "total_bytes", total + size)

    @staticmethod
    def has_object(conn: sqlite3.Connection, sha: str) -> bool:
        """Whether some row already names these bytes (so another path to them costs no space)."""
        return conn.execute("SELECT 1 FROM refs WHERE sha = ?", (sha,)).fetchone() is not None

    @staticmethod
    def ref_count(conn: sqlite3.Connection, sha: str) -> int:
        row = conn.execute("SELECT n_all FROM refs WHERE sha = ?", (sha,)).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def commit_growth(conn: sqlite3.Connection) -> int:
        """What ``physical_bytes`` rises by when every staged row is committed: each staged sha costs ``blocks x max(1, n_ch)`` and costs it once
        whatever its staged copies, so the growth is the part past the object that is already counted."""
        row = conn.execute("SELECT COALESCE(SUM(r.blocks * (MAX(1, r.n_ch + s.k) - MAX(1, r.n_ch))), 0) FROM "
                           "(SELECT sha, COUNT(*) AS k FROM files WHERE state = 1 GROUP BY sha) s JOIN refs r ON r.sha = s.sha").fetchone()
        return int(row[0])

    @staticmethod
    def refs_recount(conn: sqlite3.Connection) -> tuple[int, int]:
        """(distinct shas, bytes) from the rows themselves: what ``refs`` and ``physical_bytes`` must equal (a check, never on the request path)."""
        row = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(b * MAX(1, c)), 0) FROM (SELECT sha, MAX({_ROW_BYTES.format(r='u')}) AS b, SUM(ch) AS c "
                           f"FROM ({_RECOUNT_ROWS}) u GROUP BY sha)").fetchone()
        return int(row[0]), int(row[1])

    @classmethod
    def bump_seq(cls, conn: sqlite3.Connection) -> None:
        """Rows changed: a commit asked for after this is a new epoch, not a join of a build that already took its snapshot.

        ``e1_seq`` follows ``change_seq`` here and only here: a write by the code before the versioned rows bumps ``change_seq`` alone, which is how an
        earlier writer is noticed (together with ``committed_epoch`` and the generation in ``repo.json``, which that code's commit changes instead)."""
        seq = int(cls.get_meta(conn, "change_seq", "0") or 0) + 1
        cls.set_meta(conn, "change_seq", seq)
        cls.set_meta(conn, "e1_seq", seq)
        cls.set_meta(conn, "refs_seq", seq)  # a release that counts distinct objects wrote this; one that does not leaves it behind

    @staticmethod
    def recount(conn: sqlite3.Connection) -> tuple[int, int]:
        """The counters from the rows (a check, never on the request path)."""
        row = conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files").fetchone()
        return int(row[0]), int(row[1])

    # ---- rows
    @staticmethod
    def row(conn: sqlite3.Connection, path: str) -> tuple[str, int, int, int] | None:
        r = conn.execute("SELECT sha, size, blocks, state FROM files WHERE path = ?", (path,)).fetchone()
        return (r[0], int(r[1]), int(r[2]), int(r[3])) if r else None

    @staticmethod
    def row_full(conn: sqlite3.Connection, path: str) -> tuple[str, int, int, int, int, int] | None:
        """(sha, size, blocks, state, born, mtime_ns) of the current row of a path."""
        r = conn.execute("SELECT sha, size, blocks, state, born, mtime_ns FROM files WHERE path = ?", (path,)).fetchone()
        return tuple(int(x) if i else x for i, x in enumerate(r)) if r else None  # type: ignore[return-value]

    @staticmethod
    def supersede(conn: sqlite3.Connection, path: str) -> None:
        """Before an upload, a removal or an ancestor deletion replaces a committed row, keep that version for the snapshots that read it.

        It goes to ``history`` with ``died`` NULL, once: the commit closes it. Nothing is written for a staged or a missing row."""
        r = conn.execute("SELECT sha, size, blocks, mtime_ns, born FROM files WHERE path = ? AND state = ?", (path, COMMITTED)).fetchone()
        if r is not None:
            conn.execute("INSERT OR IGNORE INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES (?, ?, ?, ?, ?, ?, NULL)", (path, *r))

    @staticmethod
    def is_damaged(conn: sqlite3.Connection, path: str) -> bool:
        """Whether the bytes of this path's committed row could not be made again here (the client is asked for them)."""
        return conn.execute("SELECT 1 FROM damaged WHERE path = ?", (path,)).fetchone() is not None

    @staticmethod
    def has_below(conn: sqlite3.Connection, folder: str) -> bool:
        """Whether any row lies under ``folder/`` (the range ``folder/`` to ``folder0`` is every such path, and uses the key)."""
        return conn.execute("SELECT 1 FROM files WHERE path >= ? AND path < ? LIMIT 1", (folder + "/", folder + "0")).fetchone() is not None

    @staticmethod
    def paths(conn: sqlite3.Connection, after: str = "", limit: int = 10_000) -> list[str]:
        """Keyset-paged listing: the paths after ``after``, in order."""
        return [r[0] for r in conn.execute("SELECT path FROM files WHERE path > ? ORDER BY path LIMIT ?", (after, limit))]

    @staticmethod
    def sha_in_use(conn: sqlite3.Connection, sha: str) -> bool:
        """Whether any row, current or superseded, still names the bytes."""
        return (conn.execute("SELECT 1 FROM files WHERE sha = ? LIMIT 1", (sha,)).fetchone() is not None
                or conn.execute("SELECT 1 FROM history WHERE sha = ? LIMIT 1", (sha,)).fetchone() is not None)

    # ---- the generation as the database keeps it, and what a snapshot reads
    @classmethod
    def generation(cls, conn: sqlite3.Connection) -> int:
        return int(cls.get_meta(conn, "c_generation", "0") or 0)

    @staticmethod
    def snapshot_page(conn: sqlite3.Connection, g: int, after: str = "", limit: int = 1000) -> list[tuple[str, str, int, int]]:
        """A page of generation ``g``, in path order: ``(path, sha, size, mtime_ns)``.

        The committed rows born by ``g``, and the versions in ``history`` that were live at ``g`` (born by it, not yet died, or died after it). A
        staged or missing row is never part of a snapshot. Two rows for one path in a page mean the rows are wrong, and the caller must not go on."""
        # One row more than the page: two rows for one path are adjacent in this order, and a pair split by the page's edge is caught by it.
        rows = conn.execute(
            "SELECT path, sha, size, mtime_ns FROM files WHERE state = 0 AND born <= ?1 AND path > ?2 "
            "UNION ALL SELECT path, sha, size, mtime_ns FROM history WHERE born <= ?1 AND (died IS NULL OR died > ?1) AND path > ?2 "
            "ORDER BY path LIMIT ?3", (g, after, limit + 1)).fetchall()
        for first, second in zip(rows, rows[1:]):
            if first[0] == second[0]:
                raise ValueError(f"two rows for {first[0]!r} at generation {g}")
        rows = rows[:limit]
        return [(r[0], r[1], int(r[2]), int(r[3])) for r in rows]
