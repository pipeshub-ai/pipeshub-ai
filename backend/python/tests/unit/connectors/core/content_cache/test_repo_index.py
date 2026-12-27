
from __future__ import annotations

import dataclasses
import os
import sqlite3
import stat
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache.repo_index import (
    IndexNotComplete,
    RepoIndex,
)
from app.connectors.core.base.content_cache.types import (
    Decision,
    HeldBlob,
    KeptEntry,
    StoredRow,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

A, B, C = "a" * 40, "b" * 40, "c" * 40


def row(path: bytes, sha: str | None, status: str = "COMPLETED", rid: str | None = None) -> StoredRow:
    return StoredRow(rid or path.decode(), path, sha, status, False, False, None, "CONNECTOR", sha, None, path.decode())


@pytest.fixture
def index(tmp_path: Path) -> Iterator[RepoIndex]:
    ix = RepoIndex(tmp_path / "scratch" / "index.run1.sqlite")
    yield ix
    ix.close()


def test_file_modes_and_journal(tmp_path: Path) -> None:
    ix = RepoIndex(tmp_path / "s" / "i.sqlite")
    assert stat.S_IMODE((tmp_path / "s").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "s" / "i.sqlite").stat().st_mode) == 0o600
    assert ix.db.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    assert ix.db.execute("PRAGMA synchronous").fetchone()[0] == 0
    ix.close()


def test_existing_name_is_never_reused(tmp_path: Path) -> None:
    RepoIndex(tmp_path / "i.sqlite").close()
    with pytest.raises(FileExistsError):
        RepoIndex(tmp_path / "i.sqlite")


def test_open_dir_readable_by_others_refused(tmp_path: Path) -> None:
    d = tmp_path / "open"
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    with pytest.raises(PermissionError):
        RepoIndex(d / "i.sqlite")


def test_incomplete_index_refuses_prune_classify_and_held(index: RepoIndex) -> None:
    index.add_kept([KeptEntry(b"x", A, 0o100644)])
    index.add_stored([row(b"y", B)])
    for call in (lambda: list(index.prune_set()), lambda: list(index.classify(lambda k, s: True)), lambda: list(index.held()),
                 lambda: index.set_chunk([A], 0)):
        with pytest.raises(IndexNotComplete):
            call()
    index.mark_complete()
    assert [r.path for r in index.prune_set()] == [b"y"]


def test_classify_decisions_and_prune(index: RepoIndex) -> None:
    index.add_kept([
        KeptEntry(b"new", A, 0o100644), KeptEntry(b"same", A, 0o100644), KeptEntry(b"changed", B, 0o100644),
        KeptEntry(b"pending", C, 0o100644), KeptEntry(b"link", C, 0o120000), KeptEntry(b"dup", A, 0o100755),
    ])
    index.add_stored([
        row(b"same", A), row(b"changed", A), row(b"pending", C, "QUEUED"), row(b"gone", A), row(b"link", C),
    ])
    index.mark_complete()
    seen = []

    def would(kept, stored) -> Decision:
        seen.append(kept.path)
        return kept.path not in (b"same", b"link")  # "pending" publishes here: a lost event or a changed type

    got = {(d, e.path) for d, e in index.classify(would, batch=2)}
    assert got == {
        (Decision.HOLD, b"new"), (Decision.SKIP_UNCHANGED, b"same"), (Decision.HOLD, b"changed"),
        (Decision.HOLD, b"pending"), (Decision.SKIP_UNCHANGED, b"link"), (Decision.HOLD, b"dup"),
        (Decision.PRUNE, b"gone"),
    }
    assert sorted(seen) == sorted([b"new", b"same", b"changed", b"pending", b"link", b"dup"])  # each once, across batches


def test_no_stored_row_and_no_content_work_persists_now(index: RepoIndex) -> None:
    index.add_kept([KeptEntry(b"empty", A, 0o100644)])
    index.mark_complete()
    assert [d for d, _ in index.classify(lambda k, s: False)] == [Decision.PERSIST_NOW]


def test_held_one_per_sha_chunks_and_sizes(index: RepoIndex) -> None:
    index.add_kept([KeptEntry(b"p1", A, 0o100644), KeptEntry(b"p2", A, 0o100644), KeptEntry(b"q", B, 0o100644)])
    index.set_sizes([(A, 7)])
    index.mark_complete()
    list(index.classify(lambda k, s: True))
    held = list(index.held())
    assert [(h.sha, h.size_est, h.chunk) for h in held] == [(A, 7, None), (B, None, None)]
    index.set_chunk([A], 3)
    assert {h.path for h in index.held_paths([A])} == {b"p1", b"p2"}
    assert [(h.sha, h.chunk) for h in index.held()] == [(A, 3), (B, None)]


def test_sizes_are_looked_up_by_sha_and_one_that_was_not_measured_is_left_out(index: RepoIndex) -> None:
    shas = [f"{i:040x}" for i in range(1200)]  # more than one query holds
    index.set_sizes((sha, i) for i, sha in enumerate(shas) if i != 700)
    found = index.sizes(shas)
    assert len(found) == 1199 and shas[700] not in found
    assert found[shas[0]] == 0 and found[shas[1199]] == 1199, "an empty file has a size: 0 is not 'unknown'"


def test_prune_set_pages_over_batch_boundary(index: RepoIndex) -> None:
    index.add_stored([row(b"%06d" % i, A) for i in range(12000)])
    index.add_kept([KeptEntry(b"%06d" % i, A, 0o100644) for i in range(0, 12000, 2)])
    index.mark_complete()
    gone = [r.path for r in index.prune_set()]
    assert gone == [b"%06d" % i for i in range(1, 12000, 2)], "an omitted path or a kept one returned as a prune candidate"


def test_unchanged_records_are_the_live_ones_the_listing_has_with_the_same_content(index: RepoIndex) -> None:
    index.add_kept([KeptEntry(p, A, 0o100644) for p in (b"same", b"same2", b"edited", b"new", b"trashed", b"stub")])
    index.add_stored([
        row(b"same", A), row(b"same2", A), row(b"edited", B), row(b"gone", A),
        dataclasses.replace(row(b"trashed", A), trashed=True), dataclasses.replace(row(b"stub", A), placeholder=True),
    ])
    index.mark_complete()
    assert list(index.unchanged_record_ids(batch=1)) == [["same"], ["same2"]]


def test_close_then_use_raises_and_remove_deletes(tmp_path: Path) -> None:
    ix = RepoIndex(tmp_path / "i.sqlite")
    ix.remove()
    assert not (tmp_path / "i.sqlite").exists()
    with pytest.raises(ValueError):
        ix.add_kept([])


def test_failed_batch_rolls_back(index: RepoIndex) -> None:
    def gen() -> Iterator[HeldBlob]:
        yield KeptEntry(b"ok", A, 0o100644)
        raise RuntimeError

    with pytest.raises(RuntimeError):
        index.add_kept(gen())
    assert index.db.execute("SELECT COUNT(*) FROM kept").fetchone()[0] == 0
    assert isinstance(index.db, sqlite3.Connection)


def test_a_returning_manual_only_file_the_connector_deleted_is_restored_and_a_user_deleted_one_stays_in_the_trash(index: RepoIndex) -> None:
    """A connector-deleted ``AUTO_INDEX_OFF`` file that returns at the same sha publishes nothing (no content to wait for) yet its
    save restores it: it is persisted now, as the REST full sync does, not skipped. A file the user deleted stays in the trash."""
    index.add_kept([KeptEntry(b"back", A, 0o100644), KeptEntry(b"mine", B, 0o100644), KeptEntry(b"live", C, 0o100644)])
    index.add_stored([
        StoredRow("r1", b"back", A, "AUTO_INDEX_OFF", False, True, "CONNECTOR", "CONNECTOR", A, None, "back"),
        StoredRow("r2", b"mine", B, "AUTO_INDEX_OFF", False, True, "USER", "CONNECTOR", B, None, "mine"),
        row(b"live", C),
    ])
    index.mark_complete()
    got = {e.path: d for d, e in index.classify(lambda kept, stored: False) if isinstance(e, KeptEntry)}
    assert got == {b"back": Decision.PERSIST_NOW, b"mine": Decision.SKIP_UNCHANGED, b"live": Decision.SKIP_UNCHANGED}


def test_a_changed_file_with_nothing_to_publish_is_persisted_so_its_revision_follows_the_source(index: RepoIndex) -> None:
    """Review thread: with automatic indexing off nothing publishes, but a file whose content changed must still be saved (its
    stored revision would stay stale); an unchanged one is skipped and a trashed one is left alone."""
    index.add_kept([KeptEntry(b"changed", B, 0o100644), KeptEntry(b"same", A, 0o100644), KeptEntry(b"trashed", B, 0o100644)])
    index.add_stored([
        row(b"changed", A, "AUTO_INDEX_OFF"), row(b"same", A, "AUTO_INDEX_OFF"),
        StoredRow("r3", b"trashed", A, "AUTO_INDEX_OFF", False, True, "USER", "CONNECTOR", A, None, "trashed"),
    ])
    index.mark_complete()
    got = {e.path: d for d, e in index.classify(lambda k, s: False) if isinstance(e, KeptEntry)}
    assert got == {b"changed": Decision.PERSIST_NOW, b"same": Decision.SKIP_UNCHANGED, b"trashed": Decision.SKIP_UNCHANGED}


def test_the_stored_reason_comes_back_from_the_index(index: RepoIndex) -> None:
    index.add_kept([KeptEntry(b"kept", A, 0o100644)])
    index.add_stored([replace(row(b"kept", A), reason="stopped"), replace(row(b"gone", A), reason="stopped")])
    index.mark_complete()
    seen: list[str | None] = []
    list(index.classify(lambda _kept, stored: bool(seen.append(stored.reason))))
    assert (seen, [r.reason for r in index.prune_set()]) == (["stopped"], ["stopped"])
