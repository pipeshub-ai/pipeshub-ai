"""A repository's manifest as rows, not one JSON file: what the server holds for each path, with counters kept in the transaction that changes the rows.

``files.json`` was read whole and rewritten whole for every upload batch, so a push cost the size of the repository once per batch. Here a batch
touches its own rows: ``sqlite3`` (WAL), one transaction per batch, the counters (``file_count``, ``total_bytes``) updated beside the rows they count.

A row names its bytes by sha (``staging/<sha[:2]>/<sha>``), so uploading a path again never overwrites bytes that a build is publishing.
``state``: 0 committed (the bytes are in the current generation), 1 staged (the bytes are in staging), 2 missing (the row is known, its bytes are
not held: the next diff asks for them again).
"""
from __future__ import annotations

import contextlib
import sqlite3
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
        return conn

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

    @classmethod
    def add_physical(cls, conn: sqlite3.Connection, delta: int) -> None:
        """The repository's bytes on disk (whole blocks of what it holds), kept beside the other counters."""
        cls.set_meta(conn, "physical_bytes", max(int(cls.get_meta(conn, "physical_bytes", "0") or 0) + delta, 0))

    @classmethod
    def bump_seq(cls, conn: sqlite3.Connection) -> None:
        """Rows changed: a commit asked for after this is a new epoch, not a join of a build that already took its snapshot."""
        cls.set_meta(conn, "change_seq", int(cls.get_meta(conn, "change_seq", "0") or 0) + 1)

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
    def has_below(conn: sqlite3.Connection, folder: str) -> bool:
        """Whether any row lies under ``folder/`` (the range ``folder/`` to ``folder0`` is every such path, and uses the key)."""
        return conn.execute("SELECT 1 FROM files WHERE path >= ? AND path < ? LIMIT 1", (folder + "/", folder + "0")).fetchone() is not None

    @staticmethod
    def paths(conn: sqlite3.Connection, after: str = "", limit: int = 10_000) -> list[str]:
        """Keyset-paged listing: the paths after ``after``, in order."""
        return [r[0] for r in conn.execute("SELECT path FROM files WHERE path > ? ORDER BY path LIMIT ?", (after, limit))]

    @staticmethod
    def sha_in_use(conn: sqlite3.Connection, sha: str) -> bool:
        return conn.execute("SELECT 1 FROM files WHERE sha = ? AND state = 1 LIMIT 1", (sha,)).fetchone() is not None
