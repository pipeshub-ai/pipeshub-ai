"""The per-run index of one repository sync: what the listing kept, what is stored, what is held for content.

A local SQLite file on scratch storage, created fresh for each full sync and never reused after a crash (so no
journal, no fsync). One writer task; not thread-safe. Prune and classification read it only after
``mark_complete()``, which the caller calls once both the listing and the stored-row paging have finished.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.types import (
    Decision,
    HeldBlob,
    KeptEntry,
    StoredRow,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from pathlib import Path

# Stored statuses of a record whose indexing has not finished: re-persisting it needs no new content.
PENDING_STATUSES: Final = frozenset({"NOT_STARTED", "QUEUED", "IN_PROGRESS"})

_SCHEMA: Final = """
CREATE TABLE kept (path BLOB PRIMARY KEY, sha TEXT NOT NULL, mode INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE stored (
    path BLOB PRIMARY KEY, record_id TEXT NOT NULL, sha TEXT, status TEXT NOT NULL, placeholder INTEGER NOT NULL,
    trashed INTEGER NOT NULL, delete_source TEXT, origin TEXT NOT NULL, revision TEXT, mime TEXT, name TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE held (path BLOB PRIMARY KEY, sha TEXT NOT NULL, chunk INTEGER) WITHOUT ROWID;
CREATE INDEX held_sha ON held (sha);
CREATE TABLE sizes (sha TEXT PRIMARY KEY, size INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


class IndexNotComplete(RuntimeError):
    """A classification, prune or eviction was asked for before the listing and stored rows were both in."""


class RepoIndex:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: sqlite3.Connection | None = None
        directory = path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if stat.S_IMODE(directory.stat().st_mode) & 0o077:
            raise PermissionError("index directory must not be readable by others")
        # O_EXCL: a name already there is never reused (a crashed run's index is an orphan, not input).
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        # Who owns this scratch file: the sweeper removes an index only when this owner is gone.
        owner_mod.write_owner(owner_mod.index_owner_file(path), owner_mod.new_owner())
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=True)
        try:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.executescript(_SCHEMA)
        except BaseException:
            db.close()
            raise
        self._db = db

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise ValueError("index is closed")
        return self._db

    def _write(self, sql: str, rows: Iterable[tuple]) -> None:
        db = self.db
        db.execute("BEGIN")
        try:
            db.executemany(sql, rows)
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def add_kept(self, entries: Iterable[KeptEntry]) -> None:
        self._write(
            "INSERT OR REPLACE INTO kept VALUES (?,?,?)",
            ((e.path, e.sha, e.mode) for e in entries),
        )

    def add_stored(self, rows: Iterable[StoredRow]) -> None:
        self._write(
            "INSERT OR REPLACE INTO stored VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                (
                    r.path,
                    r.record_id,
                    r.sha,
                    r.status,
                    int(r.placeholder),
                    int(r.trashed),
                    r.delete_source,
                    r.origin,
                    r.revision,
                    r.mime,
                    r.name,
                )
                for r in rows
            ),
        )

    def set_sizes(self, sizes: Iterable[tuple[str, int]]) -> None:
        """Measured blob sizes (from the size oracle) by sha; a held blob without one has ``size_est=None``."""
        self._write("INSERT OR REPLACE INTO sizes VALUES (?,?)", sizes)

    def mark_complete(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('complete','1')")

    @property
    def complete(self) -> bool:
        return (
            self.db.execute("SELECT 1 FROM meta WHERE name='complete'").fetchone()
            is not None
        )

    def _need_complete(self) -> None:
        if not self.complete:
            raise IndexNotComplete

    def classify(
        self,
        would_publish: Callable[[KeptEntry, StoredRow | None], bool],
        batch: int = 5000,
    ) -> Iterator[tuple[Decision, KeptEntry | StoredRow]]:
        """Every kept entry's decision, in path order, then every stored row to prune.

        ``would_publish`` is DSEP's ``save_would_publish`` applied to this entry: whether saving it would publish a
        record (a new or changed one). Not publishing and nothing stored → ``PERSIST_NOW`` (no content work); not
        publishing and stored → ``SKIP_UNCHANGED``. Publishing → ``HOLD`` (it needs content), except a stored row
        of the same sha whose indexing is still pending, which is ``PERSIST_NOW``. ``HOLD`` entries are recorded
        in the held table as the iterator advances.
        """
        self._need_complete()
        db = self.db
        last = b""
        while True:
            page = db.execute(
                "SELECT k.path, k.sha, k.mode, s.record_id, s.sha, s.status, s.placeholder, s.trashed, s.delete_source,"
                " s.origin, s.revision, s.mime, s.name FROM kept k LEFT JOIN stored s ON s.path = k.path"
                " WHERE k.path > ? ORDER BY k.path LIMIT ?",
                (last, batch),
            ).fetchall()
            if not page:
                break
            last = page[-1][0]
            held: list[tuple[bytes, str]] = []
            decided: list[tuple[Decision, KeptEntry]] = []
            for row in page:
                kept = KeptEntry(bytes(row[0]), row[1], row[2])
                stored = None if row[3] is None else _stored(bytes(row[0]), row[3:])
                decision = _decide(kept, stored, publishes=would_publish(kept, stored))
                if decision is Decision.HOLD:
                    held.append((kept.path, kept.sha))
                decided.append((decision, kept))
            if held:
                self._write(
                    "INSERT OR REPLACE INTO held (path, sha) VALUES (?,?)", held
                )
            yield from decided
        for stored_row in self.prune_set():
            yield Decision.PRUNE, stored_row

    def held(self) -> Iterator[HeldBlob]:
        """One entry per distinct held sha (blobs at several paths are fetched once), in sha order."""
        self._need_complete()
        cursor = self.db.execute(
            "SELECT MIN(h.path), h.sha, z.size, MIN(h.chunk) FROM held h LEFT JOIN sizes z ON z.sha = h.sha"
            " GROUP BY h.sha ORDER BY h.sha"
        )
        for path, sha, size, chunk in cursor:
            yield HeldBlob(bytes(path), sha, size, chunk)

    def held_paths(self, shas: Sequence[str]) -> Iterator[HeldBlob]:
        """Every held path of these shas (the records to persist once their chunk is in place)."""
        for start in range(0, len(shas), 500):
            part = shas[start : start + 500]
            marks = ",".join("?" * len(part))
            for path, sha, size, chunk in self.db.execute(
                f"SELECT h.path, h.sha, z.size, h.chunk FROM held h LEFT JOIN sizes z ON z.sha = h.sha"
                f" WHERE h.sha IN ({marks}) ORDER BY h.path",
                part,
            ):
                yield HeldBlob(bytes(path), sha, size, chunk)

    def set_chunk(self, shas: Sequence[str], chunk: int) -> None:
        self._need_complete()
        for start in range(0, len(shas), 500):
            part = shas[start : start + 500]
            marks = ",".join("?" * len(part))
            self.db.execute(
                f"UPDATE held SET chunk=? WHERE sha IN ({marks})", (chunk, *part)
            )

    def prune_set(self) -> Iterator[StoredRow]:
        """Stored rows whose path the listing did not keep. Refused until the index is complete."""
        self._need_complete()
        last = b""
        while True:
            page = self.db.execute(
                "SELECT s.path, s.record_id, s.sha, s.status, s.placeholder, s.trashed, s.delete_source, s.origin,"
                " s.revision, s.mime, s.name FROM stored s LEFT JOIN kept k ON k.path = s.path"
                " WHERE k.path IS NULL AND s.path > ? ORDER BY s.path LIMIT 5000",
                (last,),
            ).fetchall()
            if not page:
                return
            last = page[-1][0]
            for row in page:
                yield _stored(bytes(row[0]), row[1:])

    def close(self) -> None:
        db, self._db = self._db, None
        if db is not None:
            db.close()

    def remove(self) -> None:
        self.close()
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        with contextlib.suppress(FileNotFoundError):
            owner_mod.index_owner_file(self.path).unlink()


def _stored(path: bytes, f: Sequence) -> StoredRow:
    return StoredRow(
        f[0], path, f[1], f[2], bool(f[3]), bool(f[4]), f[5], f[6], f[7], f[8], f[9]
    )


def _decide(kept: KeptEntry, stored: StoredRow | None, *, publishes: bool) -> Decision:
    if not publishes:
        return Decision.SKIP_UNCHANGED if stored is not None else Decision.PERSIST_NOW
    if (
        stored is not None
        and stored.sha == kept.sha
        and stored.status in PENDING_STATUSES
    ):
        return Decision.PERSIST_NOW
    return Decision.HOLD
