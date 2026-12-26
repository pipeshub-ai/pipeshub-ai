"""The background build against pushes, deletions, janitors and locks that arrive while it runs."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import errno
import hashlib
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import budget, store

KEY = "repo-key-0001"
ROOT = Path(__file__).resolve().parents[5]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def e(path, text):
    return {"path": path, "sha256": sha(text), "content": text}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def tree_map(repo):
    tree = repo.current_tree()
    return {str(p.relative_to(tree)): p.read_bytes() for p in tree.rglob("*") if p.is_file()}


@pytest.fixture
def gate(monkeypatch):
    started, release = threading.Event(), threading.Event()
    real = store.Repo._build_generation

    def slow(self, db, progress=None):
        started.set()
        assert release.wait(60)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", slow)
    return started, release


def test_a_deletion_during_a_build_does_not_fail_the_build(repo, gate):
    started, release = gate
    repo.store([e("a.py", "1\n"), e("b.py", "1\n"), e("z.py", "z\n")])
    first = repo.request_commit()
    assert started.wait(30)
    assert repo.diff([], False, ["z.py"]).deleted == ["z.py"]  # a normal push: the object stays while the build may still name it
    assert repo._object(sha("z\n")).exists()
    release.set()
    assert repo.wait_commit(first["epoch"], 120)
    assert repo.commit_status()["state"] != "failed"
    second = repo.request_commit()
    repo.wait_commit(second["epoch"], 120)
    assert tree_map(repo) == {"a.py": b"1\n", "b.py": b"1\n"}
    assert not repo._object(sha("z\n")).exists()  # taken by the cleanup after the switch, once no row names it


def test_a_build_whose_object_vanished_is_repeated_not_failed(repo, monkeypatch):
    repo.store([e("a.py", "1\n"), e("b.py", "1\n")])
    real = store.Repo._build_generation
    calls = []

    def losing(self, db, progress=None):
        if not calls:
            calls.append(1)
            self.diff([], False, ["b.py"])  # the row goes while the build reads its snapshot
            error = store.StoreError("staged_bytes_missing")
            error.path, error.sha = "b.py", sha("1\n")  # the row it named, which the diff has just removed
            raise error
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", losing)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 120)  # the second attempt, from a fresh snapshot, publishes
    assert repo.commit_status()["state"] == "idle" and "a.py" in tree_map(repo)


def test_the_janitor_leaves_the_objects_a_running_build_names(repo, gate):
    started, release = gate
    repo.store([e("a.py", "1\n")])
    first = repo.request_commit()
    assert started.wait(30)
    out = repo.janitor()
    assert out["objects"] == 0 and repo._object(sha("1\n")).exists()
    release.set()
    assert repo.wait_commit(first["epoch"], 120)


def test_a_code_change_pushed_after_the_builds_snapshot_moves_code_changed_at_in_the_next_epoch(repo, monkeypatch):
    repo.store([e("a.py", "def f():\n    return 1\n")])
    repo.commit()
    before = int(repo.meta().get("codeChangedAt", 0))
    real = store.Repo._changes_code
    fired = []

    def changes_code(self, db, current, *rest):
        out = real(self, db, current, *rest)
        if not fired:
            fired.append(1)
            time.sleep(0.01)
            self.store([e("a.py", "def f():\n    return 2\n")])  # another client's push, after this build's snapshot was read
        return out

    monkeypatch.setattr(store.Repo, "_changes_code", changes_code)
    status = repo.request_commit()
    repo.wait_commit(status["epoch"], 120)
    assert int(repo.meta().get("codeChangedAt", 0)) == before  # the first epoch published nothing of the push that landed after its snapshot
    status = repo.request_commit()  # that client commits too
    repo.wait_commit(status["epoch"], 120)
    assert tree_map(repo)["a.py"] == b"def f():\n    return 2\n"
    assert int(repo.meta().get("codeChangedAt", 0)) > before  # the code graph is owed a build


def test_the_decision_about_code_comes_from_the_rows_the_build_read(repo):
    repo.store([e("a.py", "def f():\n    return 1\n"), e("README.md", "# x\n")])
    repo.commit()
    first = int(repo.meta()["codeChangedAt"])
    repo.store([e("README.md", "# y\n")])  # no code row changes
    repo.commit()
    assert int(repo.meta()["codeChangedAt"]) == first
    repo.diff([], False, ["a.py"])  # a code file removed
    repo.commit()
    assert int(repo.meta()["codeChangedAt"]) > first


def test_the_store_wide_lock_timeout_is_a_busy_error_not_an_os_error(repo, tmp_path, monkeypatch):
    holder = textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        from app.connectors.sources.local_repo import budget
        with budget.store_lock(Path({str(tmp_path)!r})):
            print("held", flush=True)
            sys.stdin.readline()  # held until the parent says the contender has returned
        """)
    other = subprocess.Popen([sys.executable, "-I", "-c", holder], stdout=subprocess.PIPE, stdin=subprocess.PIPE)
    try:
        assert other.stdout.readline().strip() == b"held"
        monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.5)
        with pytest.raises(store.StoreError) as exc:
            repo.store([e("b.py", "2\n")])
        assert exc.value.reason == "repository_busy"
    finally:
        other.communicate(b"release\n", timeout=30)


def test_the_store_wide_lock_is_not_held_while_a_batch_writes_and_syncs(repo, tmp_path, monkeypatch):
    real = store.Repo._make_durable
    seen = []

    def durable(self, written):
        try:
            with budget.store_lock(tmp_path, 0.3):  # another repository's admission must be able to get in
                seen.append("free")
        except BlockingIOError:
            seen.append("held")
        return real(self, written)

    monkeypatch.setattr(store.Repo, "_make_durable", durable)
    repo.store([e("a.py", "1\n")])
    assert seen == ["free"]


def test_two_batches_cannot_spend_the_same_free_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    first = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    second = store.Repo("org1", "user2", "repo-key-0002", base=tmp_path)
    for r in (first, second):
        r.save_meta(name="x")
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    reserve = second.budget().reserve
    monkeypatch.setattr(budget, "statvfs", lambda path: (reserve + 3 * 4096, 10 * 1024**3, 100 * 1024**3))  # room for three blocks beyond the reserve
    # the first batch is mid-flight with a promise of two blocks; the second sees only what is left
    budget.write_reservation(tmp_path, str(first.dir.relative_to(tmp_path)), 2 * 4096)
    stored, rejected = second.store([e(f"f{i}.py", f"{i}\n") for i in range(3)])
    assert len(stored) == 1 and {r["reason"] for r in rejected} == {"insufficient_space"}  # three blocks of room, two promised away
    assert budget.reserved_by_others(tmp_path, "someone-else") >= 0


def test_a_file_the_volume_cannot_take_is_refused_alone_when_it_fills_mid_batch(repo, monkeypatch):
    real = store.Repo._put_object
    n = [0]

    def put(self, sha_, data, written):
        n[0] += 1
        if n[0] == 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, sha_, data, written)

    monkeypatch.setattr(store.Repo, "_put_object", put)
    stored, rejected = repo.store([e(f"f{i}.py", f"{i}\n") for i in range(5)])
    assert len(stored) == 4 and rejected == [{"path": "f2.py", "reason": "insufficient_space"}]
    with repo._db().read() as conn:
        assert store.ManifestDB.counters(conn) == store.ManifestDB.recount(conn) == (4, 8)


def test_a_janitor_run_resumes_where_the_last_one_stopped_so_no_repository_is_starved(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    for i in range(6):
        r = store.Repo("org1", f"user{i}", f"repo-key-000{i}", base=tmp_path)
        r.save_meta(name=f"r{i}")
        r.store([e("a.py", "1\n")])
    now = [0.0]
    monkeypatch.setattr(store, "_monotonic", lambda: now[0])  # a clock the test moves: a loaded host cannot change what a "second" is
    seen = []
    real = store.Repo.janitor

    def slow(self):
        seen.append(self.dir.parent.name)
        now[0] += 0.3  # each repository costs 0.3 s of the fake clock
        return real(self)

    monkeypatch.setattr(store.Repo, "janitor", slow)
    for _ in range(4):
        store.janitor_all(tmp_path, max_seconds=0.5)  # time for two repositories a run
    assert len(set(seen)) == 6  # four short runs reach every repository, not the first two each time

def test_the_slice_of_a_janitor_run_follows_the_measured_cost(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(store, "JANITOR_BUDGET_SECONDS", 0.0)
    for i in range(3):
        r = store.Repo("org1", f"user{i}", f"repo-key-000{i}", base=tmp_path)
        r.save_meta(name=f"r{i}")
        r.store([e("a.py", "1\n")])
    done = store.janitor_all(tmp_path)
    assert done["repositories"] == 3 and done["stopped"] == 0  # a small store fits the minimum slice
    import json

    cursor = json.loads((tmp_path / store.JANITOR_CURSOR).read_text())
    assert cursor["after"] == "" and cursor["cost"] > 0  # the whole store was visited; the cost of one repository is remembered


def test_a_summary_left_stale_by_a_crash_is_rebuilt_at_start(repo):
    repo.store([e(f"f{i}.py", "x" * 5000) for i in range(4)])
    good = repo.budget().held
    base = repo.dir.parents[2]
    budget.write_summary(base, dict.fromkeys(budget.read_summary(base, store._physical_of), 0))  # valid checksum, wrong numbers
    assert repo.budget().held != good
    store.janitor_all(base, revalidate=True)
    assert repo.budget().held == good


def test_a_build_is_repeated_as_often_as_rows_keep_changing_under_it_and_fails_only_for_bytes_that_were_lost(repo, monkeypatch):
    repo.store([e("a.py", "v0\n")])
    real = store.Repo._build_generation
    calls = []

    def churn(self, db, progress=None):
        n = len(calls)
        if n < 6:  # six builds in a row lose their object to a push that replaced the row
            calls.append(n)
            named = sha(f"v{n}\n")
            self.store([e("a.py", f"v{n + 1}\n")])
            error = store.StoreError("staged_bytes_missing")
            error.path, error.sha = "a.py", named
            raise error
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", churn)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 120)  # no fixed count of attempts: every repeat followed a row that was gone
    assert repo.commit_status()["state"] == "idle" and tree_map(repo)["a.py"] == b"v6\n"


def test_bytes_that_are_lost_while_their_row_is_still_staged_fail_the_build_at_once(repo, monkeypatch):
    repo.store([e("a.py", "v0\n")])
    attempts = []
    real = store.Repo._build_generation

    def lose(self, db, progress=None):
        attempts.append(1)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", lose)
    repo._object(sha("v0\n")).unlink()
    status = repo.request_commit()
    with pytest.raises(store.StoreError) as exc:
        repo.wait_commit(status["epoch"], 60)
    assert exc.value.reason == "staged_bytes_missing" and len(attempts) == 1


def test_a_build_waits_for_the_build_lock_a_diff_or_janitor_holds_instead_of_giving_up(repo, monkeypatch):
    repo.store([e("a.py", "1\n")])
    fd = repo._take_build_lock()  # what a diff's probe, a janitor or another process's build holds
    assert fd is not None
    refused = threading.Event()
    real = store.Repo._take_build_lock

    def take(self):
        got = real(self)
        if got is None:
            refused.set()  # the worker asked for the lock and was told it is held: it is waiting, not gone
        return got

    monkeypatch.setattr(store.Repo, "_take_build_lock", take)
    status = repo.request_commit()
    try:
        assert refused.wait(30)
        assert repo.commit_status()["committedEpoch"] == 0 and repo.commit_status()["state"] != "failed"  # waiting, not exited
    finally:
        import os

        os.close(fd)
    assert repo.wait_commit(status["epoch"], 60)
    assert tree_map(repo) == {"a.py": b"1\n"}


def test_the_janitor_leaves_a_repository_whose_commit_is_waiting_for_its_build(repo, gate):
    started, release = gate
    repo.store([e("a.py", "1\n")])
    status = repo.request_commit()
    assert started.wait(30)
    stale = repo.dir / "tmp" / "stale.tmp"
    stale.parent.mkdir(exist_ok=True)
    stale.write_text("x")
    os.utime(stale, (1, 1))  # long expired: a janitor that went on to clean would remove it
    assert repo.janitor() == {"builds": 0, "objects": 0, "generations": 0, "temporary": 0}  # it did not take the build lock or the repository lock
    assert stale.exists()
    release.set()
    assert repo.wait_commit(status["epoch"], 120)


def test_a_refused_file_below_a_file_leaves_that_file_in_place(repo, monkeypatch):
    # `a` is a file; `a/b` needs it to be a directory. When `a/b` is refused, nothing was stored for it, so `a` stays.
    repo.store([e("a", "x = 1\n"), e("keep.py", "k = 1\n")])
    real = store.Repo._put_object

    def full(self, sha_, data, written):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.Repo, "_put_object", full)
    stored, rejected = repo.store([e("a/b", "y = 2\n")])
    assert stored == [] and rejected == [{"path": "a/b", "reason": "insufficient_space"}]
    monkeypatch.setattr(store.Repo, "_put_object", real)
    with repo._db().read() as conn:
        assert store.ManifestDB.row(conn, "a") is not None
        assert store.ManifestDB.counters(conn) == store.ManifestDB.recount(conn) == (2, 12)


def test_a_stored_file_below_a_file_replaces_that_file(repo):
    repo.store([e("a", "x = 1\n")])
    stored, rejected = repo.store([e("a/b", "y = 2\n")])
    assert stored == ["a/b"] and rejected == []
    with repo._db().read() as conn:
        assert store.ManifestDB.row(conn, "a") is None
        assert store.ManifestDB.counters(conn) == store.ManifestDB.recount(conn) == (1, 6)


def test_a_build_that_publishes_after_the_request_returned_calls_back_from_its_thread(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="r")
    repo.store([e("a.py", "1\n")])
    inside, release, called = threading.Event(), threading.Event(), threading.Event()
    real = store.Repo._build_generation

    def slow(self, db, progress=None):
        inside.set()
        assert release.wait(30)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", slow)
    status = repo.request_commit(called.set)
    assert status["committedEpoch"] == 0 and inside.wait(10) and not called.is_set()  # the caller has its answer; the build is still running
    release.set()
    assert called.wait(30) and repo.commit_status()["committedEpoch"] >= 1  # told when the build has published, not before


def test_a_failed_build_does_not_call_back(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org1", "user1", "repo-key-0002", base=tmp_path)
    repo.save_meta(name="r")
    repo.store([e("a.py", "1\n")])
    calls = []
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(store.StoreError("boom")))
    repo.request_commit(lambda: calls.append(1))
    with pytest.raises(store.StoreError):
        repo.wait_commit(1, 30)
    assert calls == []
