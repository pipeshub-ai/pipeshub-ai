"""Reads of a repository's manifest database never write, never create the file, never take the write lock and never wait for a writer or for the
repository lock; the schema and the object counts are made by the write path (and by the open path only when the write lock is free)."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import random
import sqlite3
import subprocess
import sys
import threading

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from app.connectors.sources.local_repo.manifest_db import ManifestDB
from tests.support.blocked_on_lock import run_waiting_for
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

    def write():
        with db.tx() as c:  # waits for the writer, then counts before anything of its own
            return (ManifestDB.get_meta(c, "refs_built"), ManifestDB.refs_recount(c)[0], c.execute("SELECT COUNT(*) FROM refs").fetchone()[0],
                    int(ManifestDB.get_meta(c, "physical_bytes")), ManifestDB.refs_recount(c)[1])

    built, distinct, counted, physical, recounted = run_waiting_for(write, writer.release)  # released only once the write is queued behind it
    assert built == "1" and distinct == counted == 7 and physical == recounted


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


def test_a_database_is_in_place_only_with_its_whole_schema(tmp_path, monkeypatch):
    """The first reader of a repository another thread is creating finds it missing, never a file without its tables."""
    db = ManifestDB(tmp_path / "manifest.db")
    inside, go = threading.Event(), threading.Event()
    real = ManifestDB._prepare

    def paused(conn):
        inside.set()
        assert go.wait(SETTLE_S)
        return real(conn)

    monkeypatch.setattr(ManifestDB, "_prepare", staticmethod(paused))

    def create():
        with db.tx():
            pass

    creator = threading.Thread(target=create)
    creator.start()
    try:
        assert inside.wait(SETTLE_S)
        assert not db.exists()
        with pytest.raises(FileNotFoundError), db.read():
            pass
    finally:
        go.set()
        creator.join(SETTLE_S)
    with db.read() as c:
        assert ManifestDB.get_meta(c, "x") is None  # the tables are there


def test_reads_racing_the_creation_of_a_repository_in_another_process_never_see_half_a_database(tmp_path):
    code = (
        "import hashlib, sys\nfrom pathlib import Path\nfrom app.connectors.sources.local_repo import store\n"
        "r = store.Repo('org1', 'user1', sys.argv[2], base=Path(sys.argv[1]))\nr.save_meta(name='x')\n"
        "r.store([{'path': 'a.py', 'sha256': hashlib.sha256(b'A').hexdigest(), 'content': 'A'}])\nr.commit()\n"
    )
    seen = []
    for i in range(3):
        key = f"race-create-{i:04d}"
        child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), key])
        reader = store.Repo("org1", "user1", key, base=tmp_path)
        reads = (reader.file_count, reader.commit_status, reader.user_bytes, reader.resend_paths, lambda r=reader: list(r.iter_paths()))
        while child.poll() is None:
            for read in reads:
                try:
                    read()
                except Exception as exc:  # whatever a read raises while another process creates the repository is the finding
                    seen.append(f"{type(exc).__name__}: {exc}")
        assert child.returncode == 0
        assert reader.file_count() == 1
    assert not seen, seen[:5]


def test_a_read_of_a_database_removed_after_it_was_listed_is_missing_not_a_fault(tmp_path):
    db = ManifestDB(tmp_path / "manifest.db")
    with db.tx() as c:
        ManifestDB.set_meta(c, "x", 1)
    with pytest.raises(FileNotFoundError), db.read() as c:
        for suffix in ("", "-wal", "-shm"):
            (tmp_path / f"manifest.db{suffix}").unlink(missing_ok=True)
        raise sqlite3.OperationalError("disk I/O error")
    assert not (tmp_path / "manifest.db").exists()


def test_prepare_nowait_does_not_create_a_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        ManifestDB(tmp_path / "manifest.db").prepare_nowait()
    assert list(tmp_path.iterdir()) == []


def test_resend_paths_of_a_database_without_the_table_is_empty_while_the_write_lock_is_held(tmp_path):
    path = legacy_repo(tmp_path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("DROP TABLE IF EXISTS resend")
    conn.close()
    forget()
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    writer = Writer(path)
    try:
        assert prompt(repo.resend_paths, writer) == set()
    finally:
        writer.release()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_reads_racing_destroy_leave_nothing_behind_and_fail_only_as_missing(tmp_path, seed):
    rnd = random.Random(seed)
    errors = []
    for i in range(12):
        key = f"race-destroy-{seed}-{i:03d}"
        owner = store.Repo("org1", "user1", key, base=tmp_path)
        owner.save_meta(name="x")
        owner.store([e("a.py", "A\n"), e("b.py", "B\n")])
        owner.commit()
        stop = threading.Event()

        def reader(key=key, stop=stop):
            repo = store.Repo("org1", "user1", key, base=tmp_path)
            reads = (repo.file_count, repo.commit_status, repo.user_bytes, repo.resend_paths, lambda: repo.snapshot_row(1, "a.py"),
                     lambda: list(repo.iter_paths()), lambda: list(repo.snapshot_entries(1)))
            while not stop.is_set():
                try:
                    rnd.choice(reads)()
                except (FileNotFoundError, store.StoreError):
                    pass  # missing is the answer once the repository is gone
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=reader) for _ in range(3)]
        for t in threads:
            t.start()
        try:
            assert owner.destroy() is True
        finally:
            stop.set()
            for t in threads:
                t.join(SETTLE_S)
        assert not owner.dir.exists(), sorted(str(p.relative_to(owner.dir)) for p in owner.dir.rglob("*"))
    assert not errors, errors[:5]


# ---- the connector: a repository that goes while a sync reads it is refused as gone, not raised as a missing file ------------------------------
def gone_connector(tmp_path, monkeypatch):
    from tests.unit.connectors.sources.local_repo.test_connector import (
        KEY as CONNECTOR_KEY,
    )
    from tests.unit.connectors.sources.local_repo.test_connector import connector

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    c, _ = connector()
    return c, CONNECTOR_KEY


def test_a_sync_that_loses_the_repository_while_resolving_its_root_is_refused_as_gone(tmp_path, monkeypatch):
    from app.connectors.sources.local_folder import scan

    c, key = gone_connector(tmp_path, monkeypatch)
    repo = store.Repo("org-1", "u1", key)
    repo.save_meta(name="x")
    repo.store([e("a.py", "A\n")])
    repo.commit()

    def gone(self):
        raise FileNotFoundError("manifest.db")

    monkeypatch.setattr(store.Repo, "meta", gone)  # the name is read from the database after the tree is found
    with pytest.raises(scan.PathRefused, match="gone"):
        c._resolve_root({"customValues": {"repo_key": key}})
    monkeypatch.undo()
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(store.Repo, "current_tree", gone)
    with pytest.raises(scan.PathRefused, match="gone"):
        c._resolve_root({"customValues": {"repo_key": key}})


def test_a_sync_that_loses_the_repository_while_opening_a_file_is_refused_as_gone(tmp_path, monkeypatch):
    from app.connectors.sources.local_folder import scan

    c, key = gone_connector(tmp_path, monkeypatch)
    c._repo_key = key
    store.Repo("org-1", "u1", key).save_meta(name="x")

    def gone(self, g, path):
        raise FileNotFoundError("manifest.db")

    monkeypatch.setattr(store.Repo, "generation", lambda self: 1)
    monkeypatch.setattr(store.Repo, "snapshot_row", gone)
    with pytest.raises(scan.PathRefused, match="gone"):
        c._open_row("a.py")


# ---- a database that lacks tables while others repair it, and one that lost its meta ------------------------------------------------------------
def test_a_write_that_finds_gc_candidates_missing_while_the_write_lock_is_held_does_not_fail_for_it(tmp_path):
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    repo.save_meta(name="x")
    repo.store([e("a.py", "A\n")])
    path = repo.dir / "manifest.db"
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE gc_candidates")
    conn.commit()
    conn.close()
    forget()
    writer = Writer(path)  # another process is repairing: the open cannot make the table now
    try:
        assert prompt(lambda: store.Repo("org1", "user1", KEY, base=tmp_path)._process_candidates(ManifestDB(path)), writer) == 0  # reads it as no candidates
    except BaseException:
        writer.release()
        raise
    done = threading.Event()
    errors = []

    def write():
        try:
            store.Repo("org1", "user1", KEY, base=tmp_path).store([e("b.py", "B\n")])
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        done.set()

    thread = threading.Thread(target=write)
    thread.start()
    writer.release()  # the repair is over: the write goes on
    assert done.wait(SETTLE_S)
    thread.join()
    assert not errors, errors
    with ManifestDB(path).read() as c:
        assert not ManifestDB.missing_objects(c)
        assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_the_reads_of_a_repository_that_lost_its_meta_table_are_all_the_one_refusal(tmp_path):
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    repo.save_meta(name="x")
    repo.store([e("a.py", "A\n")])
    repo.commit()
    conn = sqlite3.connect(repo.dir / "manifest.db")
    for name in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE meta")
    conn.commit()
    conn.close()
    forget()
    for call in (repo.meta, repo.file_count, repo.commit_status):
        with pytest.raises(store.StoreError) as exc:
            call()
        assert exc.value.reason == "state_unreadable"


def test_reads_of_a_repository_upgraded_from_the_release_before_the_database_do_not_wait_for_the_repository_lock(tmp_path):
    """After the import, ``files.json`` stays as the tombstone for a downgrade: it must not send every read through the repository lock."""
    from tests.support.old_release import store as old

    legacy = old.Repo("org1", "user1", KEY, base=tmp_path)
    legacy.save_meta(name="x")
    legacy.store([e(f"f{i}.py", f"x{i}\n") for i in range(5)])
    legacy.commit()
    opened = store.Repo("org1", "user1", KEY, base=tmp_path)
    assert opened.file_count() == 5  # the first open: the import
    assert (opened.dir / "files.json").read_bytes().strip() == store.TOMBSTONE
    g = opened.generation()
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl,os,sys,time\nfd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT)\nfcntl.flock(fd,fcntl.LOCK_EX)\nprint('held',flush=True)\nsys.stdin.readline()",
         str(opened.dir / ".repo.lock")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"

        def release():
            holder.stdin.write("\n")
            holder.stdin.flush()

        for call in (lambda: store.Repo("org1", "user1", KEY, base=tmp_path).file_count(),
                     lambda: store.Repo("org1", "user1", KEY, base=tmp_path).snapshot_row(g, "f3.py"),
                     lambda: store.Repo("org1", "user1", KEY, base=tmp_path).commit_status()):
            assert returns_while_held(call, release) is not None
    finally:
        holder.kill()
        holder.wait()


def test_a_files_json_that_is_not_the_tombstone_still_goes_through_the_import(tmp_path):
    from tests.support.old_release import store as old

    legacy = old.Repo("org1", "user1", KEY, base=tmp_path)
    legacy.save_meta(name="x")
    legacy.store([e("a.py", "a\n")])
    legacy.commit()
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    assert repo.file_count() == 1
    legacy2 = old.Repo("org1", "user1", KEY, base=tmp_path)  # a downgrade pushes again
    (repo.dir / "files.json").unlink()
    legacy2.store([e("a.py", "a\n"), e("b.py", "b\n")])
    assert store.Repo("org1", "user1", KEY, base=tmp_path).file_count() == 2
