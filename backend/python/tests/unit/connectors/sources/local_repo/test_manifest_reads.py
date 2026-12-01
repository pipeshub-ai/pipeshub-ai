"""Reads of a repository's manifest database never write, never create the file, never take the write lock and never wait for a writer or for the
repository lock; the schema and the object counts are made by the write path (and by the open path only when the write lock is free)."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import sqlite3
import threading

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from app.connectors.sources.local_repo.manifest_db import ManifestDB
from tests.support.read_while_held import returns_while_held
from tests.support.release_before_counts import store as before_counts
from tests.support.settle import SETTLE_S

KEY = "repo-key-0001"
OTHER = "repo-key-0002"


def forget():
    manifest_db._PREPARED.clear()


@pytest.fixture(autouse=True)
def fresh_process_state(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    forget()
    yield
    forget()


def e(path, text):
    return {"path": path, "sha256": hashlib.sha256(text.encode()).hexdigest(), "content": text}


def legacy_repo(base, key=KEY):
    """A repository the release before the counts made: the versioned rows, no ``refs``, no ``refs_built``."""
    repo = before_counts.Repo("org1", "user1", key, base=base)
    repo.save_meta(name="x")
    repo.store([e(f"f{i}.py", "same\n" if i < 4 else f"x{i}\n") for i in range(10)])
    repo.commit()
    return repo.dir / "manifest.db"


class Writer:
    """Another connection holding the write lock until ``release``."""

    def __init__(self, path) -> None:
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=60, check_same_thread=False)
        self.conn.execute("BEGIN IMMEDIATE")

    def release(self):
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")
        self.conn.close()


def prompt(fn, holder):
    """``fn()``'s result, asserting it returned while ``holder`` (a ``Writer`` or an ``Event`` to set) was still holding what it must not wait for."""
    return returns_while_held(fn, holder.release if isinstance(holder, Writer) else holder.set)


# ---- ManifestDB ---------------------------------------------------------------------------------------------------------------------------
def test_a_read_returns_while_another_connection_holds_the_write_lock(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    forget()
    writer = Writer(tmp_path / "manifest.db")
    try:
        def read():
            with db.read() as c:
                return ManifestDB.get_meta(c, "x")

        for _ in range(2):
            assert prompt(read, writer) == "1"
    finally:
        writer.release()


def test_a_read_connection_cannot_write(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    with db.read() as c, pytest.raises(sqlite3.OperationalError, match="readonly"):
        ManifestDB.set_meta(c, "y", 2)


def test_a_read_of_a_missing_database_reports_it_missing_and_creates_nothing(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with pytest.raises(FileNotFoundError), db.read():
        pass
    assert list(tmp_path.iterdir()) == []


def test_a_read_does_not_create_the_file_when_the_database_is_removed_after_the_check(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx():
        pass
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"manifest.db{suffix}").unlink(missing_ok=True)
    with pytest.raises((FileNotFoundError, sqlite3.OperationalError)), db.read():
        pass
    assert not (tmp_path / "manifest.db").exists()


def test_the_schema_is_made_once_per_database_not_for_every_connection(tmp_path, monkeypatch):
    calls = []
    real = ManifestDB._prepare
    monkeypatch.setattr(ManifestDB, "_prepare", staticmethod(lambda conn: (calls.append(1), real(conn))[1]))
    db = ManifestDB(tmp_path / "manifest.db")
    for i in range(5):
        with db.tx() as c:
            ManifestDB.set_meta(c, "k", i)
        with db.read() as c:
            assert ManifestDB.get_meta(c, "k") == str(i)
    assert len(calls) == 1


def test_a_database_made_again_at_the_same_path_is_prepared_again(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"manifest.db{suffix}").unlink(missing_ok=True)
    with db.tx() as c:  # the schema must be there again
        ManifestDB.set_meta(c, "x", 2)
    with db.read() as c:
        assert ManifestDB.get_meta(c, "x") == "2"


def test_the_first_write_counts_the_objects_of_a_database_made_before_the_counts_inside_its_own_transaction(tmp_path):
    path = legacy_repo(tmp_path)
    db = ManifestDB(path)
    with db.read() as c:  # a read sees what is there and changes nothing
        assert ManifestDB.get_meta(c, "refs_built") is None
        assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 10
    with db.read() as c:
        assert ManifestDB.get_meta(c, "refs_built") is None
    writer = Writer(path)
    threading.Timer(0.3, writer.release).start()
    with db.tx() as c:  # waits for the writer, then counts before anything of its own
        assert ManifestDB.get_meta(c, "refs_built") == "1"
        assert ManifestDB.refs_recount(c)[0] == c.execute("SELECT COUNT(*) FROM refs").fetchone()[0] == 7
        assert int(ManifestDB.get_meta(c, "physical_bytes")) == ManifestDB.refs_recount(c)[1]


def test_prepare_nowait_counts_when_the_write_lock_is_free_and_gives_up_at_once_when_it_is_not(tmp_path):
    path = legacy_repo(tmp_path)
    db = ManifestDB(path)
    writer = Writer(path)
    try:
        assert prompt(db.prepare_nowait, writer) is False
    finally:
        writer.release()
    with db.read() as c:
        assert ManifestDB.get_meta(c, "refs_built") is None  # nothing was half made
    assert db.prepare_nowait() is True
    with db.read() as c:
        assert ManifestDB.get_meta(c, "refs_built") == "1"
        assert int(ManifestDB.get_meta(c, "physical_bytes")) == ManifestDB.refs_recount(c)[1]


# ---- Repo ---------------------------------------------------------------------------------------------------------------------------------
def test_repo_reads_of_a_database_made_before_the_counts_do_not_wait_for_a_writer(tmp_path):
    path = legacy_repo(tmp_path)
    forget()
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    writer = Writer(path)
    try:
        assert prompt(repo.file_count, writer) == 10
        assert prompt(lambda: repo.snapshot_row(repo.generation(), "f1.py"), writer) is not None
        assert prompt(repo.commit_status, writer) is not None
    finally:
        writer.release()
    store.Repo("org1", "user1", KEY, base=tmp_path)._db()  # the lock is free: the open counts
    with ManifestDB(path).read() as c:
        assert ManifestDB.get_meta(c, "refs_built") == "1"


def test_one_busy_repository_does_not_stall_the_first_open_of_another(tmp_path):
    busy, idle = legacy_repo(tmp_path, KEY), legacy_repo(tmp_path, OTHER)
    forget()
    writer = Writer(busy)
    try:
        first = threading.Thread(target=lambda: store.Repo("org1", "user1", KEY, base=tmp_path).file_count())
        first.start()
        assert prompt(store.Repo("org1", "user1", OTHER, base=tmp_path).file_count, writer) == 10
        first.join(SETTLE_S)  # the busy repository's own read returned too, with its writer still open
        assert not first.is_alive()
    finally:
        writer.release()
    assert idle.is_file()


def test_repo_reads_do_not_wait_for_an_upload_batch_that_holds_the_repository_lock(tmp_path, monkeypatch):
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    repo.save_meta(name="x")
    repo.store([e("a.py", "a\n")])
    repo.commit()
    inside, go = threading.Event(), threading.Event()
    real = store.Repo._make_durable

    def slow(self, written):
        inside.set()
        go.wait(10)
        return real(self, written)

    monkeypatch.setattr(store.Repo, "_make_durable", slow)
    uploader = threading.Thread(target=lambda: store.Repo("org1", "user1", KEY, base=tmp_path).store([e("b.py", "b\n")]))
    uploader.start()
    try:
        assert inside.wait(10)
        reader = store.Repo("org1", "user1", KEY, base=tmp_path)
        assert prompt(reader.file_count, go) >= 1
        assert prompt(reader.commit_status, go) is not None
        assert prompt(lambda: reader.snapshot_row(reader.generation(), "a.py"), go) is not None
    finally:
        go.set()
        uploader.join(30)


def test_a_read_of_a_repository_that_does_not_exist_reports_it_missing_and_creates_nothing(tmp_path):
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    assert repo._db() is None
    assert repo.file_count() == 0
    assert not (repo.dir / "manifest.db").exists()
