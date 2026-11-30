"""Reads of a repository's manifest database: they never write, never wait behind a writer, and the schema is made once, by the write path."""

# ruff: noqa: ANN201
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app.connectors.sources.local_repo import manifest_db
from app.connectors.sources.local_repo.manifest_db import ManifestDB


def forget():
    getattr(manifest_db, "_PREPARED", {}).clear()


@pytest.fixture(autouse=True)
def fresh_process_state():
    forget()
    yield
    forget()


def test_a_read_returns_while_another_connection_holds_the_write_lock(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    forget()  # as in a process that has not opened this database yet
    writer = sqlite3.connect(tmp_path / "manifest.db", isolation_level=None, timeout=60, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('held', '1')")
    release = threading.Timer(3, lambda: writer.execute("COMMIT"))
    release.start()
    try:
        for fresh in (True, False):  # the first read of a process, and a later one
            if fresh:
                forget()
            t = time.monotonic()
            with db.read() as c:
                assert ManifestDB.get_meta(c, "x") == "1"
            assert time.monotonic() - t < 1.0, "a read waited for the write lock"
    finally:
        release.cancel()
        writer.execute("COMMIT") if writer.in_transaction else None
        writer.close()


def test_a_read_connection_cannot_write(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    with db.read() as c, pytest.raises(sqlite3.OperationalError, match="readonly"):
        ManifestDB.set_meta(c, "y", 2)
    with db.read() as c:
        assert ManifestDB.get_meta(c, "y") is None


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


def test_the_first_reader_before_any_writer_makes_a_whole_schema(tmp_path):
    path = tmp_path / "manifest.db"
    db = ManifestDB(path)
    assert not db.exists()
    with db.read() as c:
        assert ManifestDB.get_meta(c, "x") is None
    other = ManifestDB(path)  # a later process: nothing prepared, the file is read as it is found
    forget()
    assert other._current()
    with other.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
        c.execute("INSERT INTO files (path, sha, size, state) VALUES ('a', 's', 1, 1)")
    with other.read() as c:
        assert ManifestDB.get_meta(c, "x") == "1"
        assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


def test_a_database_an_earlier_release_made_is_brought_up_to_date_by_the_first_read(tmp_path):
    path = tmp_path / "manifest.db"
    old = sqlite3.connect(path, isolation_level=None)
    old.execute("PRAGMA journal_mode=WAL")
    old.executescript(manifest_db._SCHEMA)  # no versioned columns or tables
    old.execute("INSERT INTO files (path, sha, size, state) VALUES ('a', 's', 1, 0)")
    old.close()
    db = ManifestDB(path)
    assert not db._current()
    with db.read() as c:
        assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0
    forget()
    assert db._current()


def test_a_database_made_again_at_the_same_path_is_prepared_again(tmp_path):
    path = tmp_path / "manifest.db"
    db = ManifestDB(path)
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"manifest.db{suffix}").unlink(missing_ok=True)
    with db.tx() as c:  # the schema must be there again
        ManifestDB.set_meta(c, "x", 2)
    with db.read() as c:
        assert ManifestDB.get_meta(c, "x") == "2"


def test_the_object_counts_are_made_by_the_write_path_and_a_read_only_reads_them(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.read() as c:  # the first open of a new database: the schema is whole, including what counts the objects
        assert ManifestDB.get_meta(c, "refs_built") == "1"
        assert ManifestDB.get_meta(c, "physical_bytes") == "0"
    with db.tx() as c:
        c.execute("INSERT INTO files (path, sha, size, blocks, state) VALUES ('a', 's', 10, 4096, 0)")
    forget()
    with db.read() as c:
        assert ManifestDB.get_meta(c, "physical_bytes") == "4096"
        assert ManifestDB.ref_count(c, "s") == 1


def test_rows_made_before_the_object_counts_existed_are_counted_by_the_first_open(tmp_path):
    path = tmp_path / "manifest.db"
    db = ManifestDB(path)
    with db.tx() as c:
        c.execute("INSERT INTO files (path, sha, size, blocks, state) VALUES ('a', 's', 10, 4096, 0)")
        c.execute("DELETE FROM meta WHERE k IN ('refs_built', 'physical_bytes')")
        c.execute("DELETE FROM refs")
    forget()
    assert not db._current()
    with db.read() as c:
        assert ManifestDB.get_meta(c, "physical_bytes") == "4096"
        assert ManifestDB.ref_count(c, "s") == 1
    forget()
    assert db._current()


def test_a_read_of_a_database_made_before_the_counts_does_not_wait_for_a_writer_and_the_next_write_counts(tmp_path):
    path = tmp_path / "manifest.db"
    db = ManifestDB(path)
    with db.tx() as c:
        c.execute("INSERT INTO files (path, sha, size, blocks, state) VALUES ('a', 's', 10, 4096, 0)")
        c.execute("DELETE FROM meta WHERE k IN ('refs_built', 'physical_bytes')")
        c.execute("DELETE FROM refs")
    forget()
    writer = sqlite3.connect(path, isolation_level=None, timeout=60, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('held', '1')")
    try:
        t = time.monotonic()
        with db.read() as c:
            assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert time.monotonic() - t < 1.0, "a read waited for the writer to count the objects"
        assert not db._current()  # not counted yet: that is left to a write connection
    finally:
        writer.execute("COMMIT")
        writer.close()
    with db.tx() as c:
        assert ManifestDB.get_meta(c, "physical_bytes") == "4096"
    with db.read() as c:
        assert ManifestDB.get_meta(c, "refs_built") == "1"
