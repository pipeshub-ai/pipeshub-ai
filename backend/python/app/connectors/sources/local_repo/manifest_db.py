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
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator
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

# What the repository holds on disk is the bytes of the DISTINCT objects its rows name (current rows, staged and missing ones included, and the
# superseded versions in history until they are collected): a file that many paths share is held once. ``refs`` counts the rows that name each sha;
# triggers keep it, and the ``physical_bytes`` counter, in step in the transaction of whatever changes a row, so no writer has to remember to.
_ROW_BYTES = "MAX({r}.blocks, (({r}.size + 4095) / 4096) * 4096)"


def _refs_triggers() -> str:
    out = []
    for table in ("files", "history"):
        add = lambda r: f"""
            INSERT INTO refs (sha, n, blocks) VALUES ({r}.sha, 1, {_ROW_BYTES.format(r=r)}) ON CONFLICT(sha) DO UPDATE SET n = n + 1;
            UPDATE meta SET v = CAST(CAST(v AS INTEGER) + {_ROW_BYTES.format(r=r)} AS TEXT)
              WHERE k = 'physical_bytes' AND (SELECT n FROM refs WHERE sha = {r}.sha) = 1;"""
        drop = lambda r: f"""
            UPDATE meta SET v = CAST(MAX(CAST(v AS INTEGER) - (SELECT blocks FROM refs WHERE sha = {r}.sha), 0) AS TEXT)
              WHERE k = 'physical_bytes' AND (SELECT n FROM refs WHERE sha = {r}.sha) = 1;
            UPDATE refs SET n = n - 1 WHERE sha = {r}.sha;
            DELETE FROM refs WHERE sha = {r}.sha AND n <= 0;"""
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_ins AFTER INSERT ON {table} BEGIN {add('new')} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_del AFTER DELETE ON {table} BEGIN {drop('old')} END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS {table}_refs_upd AFTER UPDATE OF sha ON {table} WHEN old.sha != new.sha BEGIN {drop('old')} {add('new')} END;")
    return "\n".join(out)


_REFS = ("CREATE TABLE IF NOT EXISTS refs (sha TEXT PRIMARY KEY, n INTEGER NOT NULL, blocks INTEGER NOT NULL) WITHOUT ROWID;\n"
         "INSERT OR IGNORE INTO meta (k, v) VALUES ('physical_bytes', '0');\n" + _refs_triggers())


class ManifestDB:
    """Short-lived connections (one per call, one transaction per ``tx``): safe across threads, nothing held open between calls."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.is_file()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(_SCHEMA)
        columns = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        for column in ("born", "mtime_ns"):
            if column not in columns:
                with contextlib.suppress(sqlite3.OperationalError):  # another connection added it first
                    conn.execute(f"ALTER TABLE files ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        conn.executescript(_VERSIONED)
        conn.executescript(_REFS)
        self._backfill_refs(conn)
        return conn

    @staticmethod
    def _backfill_refs(conn: sqlite3.Connection) -> None:
        """Once per database: count the rows that already exist (made before ``refs`` did) and set ``physical_bytes`` from them."""
        if conn.execute("SELECT 1 FROM meta WHERE k = 'refs_built'").fetchone():
            return
        conn.execute("PRAGMA busy_timeout = 50")  # fail fast, so the loop below decides how long to wait
        for attempt in range(100):  # another process may be writing: wait for it, and say so if it does not let go
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError:
                if attempt == 99:
                    logging.getLogger(__name__).warning("local repo: could not count the objects of %s (the database stayed busy); it is counted on a later open", conn.execute("PRAGMA database_list").fetchone()[2])
                    conn.execute("PRAGMA busy_timeout = 60000")
                    return
                time.sleep(0.05)
        try:
            if not conn.execute("SELECT 1 FROM meta WHERE k = 'refs_built'").fetchone():
                conn.execute("DELETE FROM refs")
                # the triggers are not firing for this bulk insert into refs itself; it counts files and history together
                conn.execute(f"INSERT INTO refs (sha, n, blocks) SELECT sha, COUNT(*), MAX({_ROW_BYTES.format(r='u')}) "
                             "FROM (SELECT sha, size, blocks FROM files UNION ALL SELECT sha, size, blocks FROM history) u GROUP BY sha")
                conn.execute("UPDATE meta SET v = CAST((SELECT COALESCE(SUM(blocks), 0) FROM refs) AS TEXT) WHERE k = 'physical_bytes'")
                conn.execute("INSERT INTO meta (k, v) VALUES ('refs_built', '1')")
                conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('refs_seq', COALESCE((SELECT v FROM meta WHERE k = 'change_seq'), '0'))")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA busy_timeout = 60000")

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction: committed when the block ends, rolled back when it raises."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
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
        conn = self._connect()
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
        row = conn.execute("SELECT n FROM refs WHERE sha = ?", (sha,)).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def refs_recount(conn: sqlite3.Connection) -> tuple[int, int]:
        """(distinct shas, bytes) from the rows themselves: what ``refs`` and ``physical_bytes`` must equal (a check, never on the request path)."""
        row = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(b), 0) FROM (SELECT sha, MAX({_ROW_BYTES.format(r='u')}) AS b FROM "
                           "(SELECT sha, size, blocks FROM files UNION ALL SELECT sha, size, blocks FROM history) u GROUP BY sha)").fetchone()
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
