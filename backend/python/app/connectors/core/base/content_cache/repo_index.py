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
from typing import TYPE_CHECKING, Any, Final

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

_SCHEMA: Final = """
CREATE TABLE kept (path BLOB PRIMARY KEY, sha TEXT NOT NULL, mode INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE stored (
    path BLOB PRIMARY KEY, record_id TEXT NOT NULL, sha TEXT, status TEXT NOT NULL, placeholder INTEGER NOT NULL,
    trashed INTEGER NOT NULL, delete_source TEXT, origin TEXT NOT NULL, revision TEXT, mime TEXT, name TEXT NOT NULL,
    undecidable INTEGER NOT NULL DEFAULT 0, reason TEXT, role TEXT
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
        db: sqlite3.Connection | None = None
        try:
            # Who owns this scratch file: the sweeper removes an index only when this owner is gone.
            owner_mod.write_owner(owner_mod.index_owner_file(path), owner_mod.new_owner())
            db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA journal_mode=MEMORY")  # a rollback still works (OFF leaves it undefined); nothing is journalled to disk
            db.execute("PRAGMA synchronous=OFF")
            db.executescript(_SCHEMA)
        except BaseException:
            # a failed construction leaves nothing behind (a live owner would keep the sweeper from reclaiming it)
            if db is not None:
                db.close()
            with contextlib.suppress(OSError):
                path.unlink()
            with contextlib.suppress(OSError):
                owner_mod.index_owner_file(path).unlink()
            raise
        self._db = db

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise ValueError("index is closed")
        return self._db

    def _write(self, sql: str, rows: Iterable[tuple[object, ...]]) -> None:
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
            "INSERT OR REPLACE INTO stored VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
                    int(r.undecidable),
                    r.reason,
                    r.role,
                )
                for r in rows
            ),
        )

    def set_sizes(self, sizes: Iterable[tuple[str, int]]) -> None:
        """Measured blob sizes (from the size oracle) by sha; a held blob without one has ``size_est=None``."""
        self._write("INSERT OR REPLACE INTO sizes VALUES (?,?)", sizes)

    def sizes(self, shas: Sequence[str]) -> dict[str, int]:
        """The measured size of each of these blobs that has one."""
        found: dict[str, int] = {}
        for sha in shas:
            found.update(self.db.execute("SELECT sha, size FROM sizes WHERE sha = ?", (sha,)))
        return found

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

        ``would_publish`` is DSEP's ``save_would_publish`` applied to this entry (see ``publish_rule.would_publish_for``): whether saving it would publish a
        record (a new or changed one). Not publishing and nothing stored → ``PERSIST_NOW`` (no content work); not
        publishing and stored → ``SKIP_UNCHANGED``. Publishing → ``HOLD`` (its content must be in place first).
        ``HOLD`` entries are recorded in the held table as the iterator advances.
        """
        self._need_complete()
        db = self.db
        last = b""
        while True:
            page = db.execute(
                "SELECT k.path, k.sha, k.mode, s.record_id, s.sha, s.status, s.placeholder, s.trashed, s.delete_source,"
                " s.origin, s.revision, s.mime, s.name, s.undecidable, s.reason, s.role FROM kept k LEFT JOIN stored s ON s.path = k.path"
                " WHERE k.path > ? ORDER BY k.path LIMIT ?",
                (last, batch),
            ).fetchall()
            if not page:
                break
            last = page[-1][0]
            held: list[tuple[bytes, str]] = []
            decided: list[tuple[Decision, KeptEntry]] = []
            for row in page:
                kept = KeptEntry(bytes(row[0]), row[1], row[2], row[3])
                stored = None if row[3] is None else _stored(bytes(row[0]), row[3:])
                decision = (
                    Decision.HOLD
                    if stored is not None and stored.undecidable
                    else _decide(kept, stored, publishes=would_publish(kept, stored))
                )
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

    def held_stats(self) -> tuple[int, int, int]:
        """``(distinct held shas, of them with a measured size, bytes of those)``: what the content-source choice prices."""
        self._need_complete()
        n, known, known_bytes = self.db.execute(
            "SELECT COUNT(*), COUNT(z.size), COALESCE(SUM(z.size), 0) FROM"
            " (SELECT DISTINCT sha FROM held) h LEFT JOIN sizes z ON z.sha = h.sha"
        ).fetchone()
        return int(n), int(known), int(known_bytes)

    def iter_held_paths(self, batch: int = 5000) -> Iterator[list[HeldBlob]]:
        """Every held path (not only one per sha), in path order, in batches: the records to persist when the content
        comes from per-file REST and nothing has to be fetched first."""
        self._need_complete()
        last = b""
        while True:
            rows = self.db.execute(
                "SELECT h.path, h.sha, z.size, h.chunk FROM held h LEFT JOIN sizes z ON z.sha = h.sha"
                " WHERE h.path > ? ORDER BY h.path LIMIT ?",
                (last, batch),
            ).fetchall()
            if not rows:
                return
            last = rows[-1][0]
            yield [HeldBlob(bytes(p), sha, size, chunk) for p, sha, size, chunk in rows]

    def stored_statuses(self, paths: Sequence[bytes]) -> dict[bytes, str]:
        """The stored status of each path that has a stored row (a path with none is not in the answer)."""
        found: dict[bytes, str] = {}
        for start in range(0, len(paths), 500):
            part = list(paths[start : start + 500])
            marks = ",".join("?" * len(part))
            for path, status in self.db.execute(f"SELECT path, status FROM stored WHERE path IN ({marks})", part):
                found[bytes(path)] = status
        return found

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

    def stored_record_ids(self, *, kept_only: bool, batch: int = 5000) -> Iterator[list[str]]:
        """The record ids of the stored rows, in path order, a page at a time: those whose path the listing kept
        (``kept_only``), or every stored row. What a full sync notes as kept when it does not write a record (see
        ``GitSync._note_kept``). Refused until the index is complete."""
        self._need_complete()
        last = b""
        join = "JOIN kept k ON k.path = s.path" if kept_only else ""
        while True:
            page = self.db.execute(
                f"SELECT s.path, s.record_id FROM stored s {join} WHERE s.path > ? ORDER BY s.path LIMIT ?", (last, batch)
            ).fetchall()
            if not page:
                return
            last = page[-1][0]
            yield [row[1] for row in page]

    def unchanged_record_ids(self, *, batch: int = 5000) -> Iterator[list[str]]:
        """The ids of the live records whose file the listing still has with the same content, a page at a time."""
        self._need_complete()
        last = b""
        while True:
            page = self.db.execute(
                "SELECT s.path, s.record_id FROM stored s JOIN kept k ON k.path = s.path AND k.sha = s.sha"
                " WHERE NOT s.trashed AND NOT s.placeholder AND s.path > ? ORDER BY s.path LIMIT ?", (last, batch)
            ).fetchall()
            if not page:
                return
            last = page[-1][0]
            yield [row[1] for row in page]

    def prune_set(self) -> Iterator[StoredRow]:
        """Stored rows whose path the listing did not keep. Refused until the index is complete."""
        self._need_complete()
        last = b""
        while True:
            page = self.db.execute(
                "SELECT s.path, s.record_id, s.sha, s.status, s.placeholder, s.trashed, s.delete_source, s.origin,"
                " s.revision, s.mime, s.name, s.undecidable, s.reason, s.role FROM stored s LEFT JOIN kept k ON k.path = s.path"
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


def _stored(path: bytes, f: Sequence[Any]) -> StoredRow:
    return StoredRow(
        f[0], path, f[1], f[2], bool(f[3]), bool(f[4]), f[5], f[6], f[7], f[8], f[9], bool(f[10]), f[11], f[12]
    )


def _decide(kept: KeptEntry, stored: StoredRow | None, *, publishes: bool) -> Decision:
    if not publishes:
        if stored is None:
            return Decision.PERSIST_NOW
        if stored.trashed and stored.delete_source == "CONNECTOR":
            # a file the connector deleted and the source has again: saving restores it, with no event for a manual-only file,
            # so there is no content to wait for. (A file the user deleted stays in the trash: its save leaves it there.)
            return Decision.PERSIST_NOW
        if stored.sha != kept.sha and not stored.trashed:
            # the content changed and nothing is published (automatic indexing is off): there is no content to wait for, but the
            # stored revision must follow the source or it stays stale for ever
            return Decision.PERSIST_NOW
        return Decision.SKIP_UNCHANGED
    return Decision.HOLD
