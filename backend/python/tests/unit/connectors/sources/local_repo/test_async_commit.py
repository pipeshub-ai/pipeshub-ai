"""The commit is a background build: it returns at once with an epoch, reports progress, takes in pushes that land during it, and resumes after a restart."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import threading

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from app.connectors.sources.local_repo.store import StoreError
from tests.support.settle import SETTLE_S

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="shop")
    return r


def put(repo, **files):
    return repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


@pytest.fixture
def slow_build(monkeypatch):
    """Hold every build inside ``_build_generation`` until released, so the test can act while a commit is running."""
    inside, release = threading.Event(), threading.Event()
    real = store.Repo._build_generation

    def slow(self, db, progress=None):
        inside.set()
        assert release.wait(30)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", slow)
    return inside, release


def test_a_commit_returns_at_once_with_an_epoch_and_the_build_finishes_in_the_background(repo, slow_build):
    inside, release = slow_build
    put(repo, **{"a.py": "a = 1\n"})
    status = repo.request_commit()
    assert status["epoch"] == 1 and status["committedEpoch"] == 0  # not published yet, and the call did not wait for it
    assert inside.wait(10) and repo.commit_status()["state"] == "building"
    assert repo.meta().get("generation", 0) == 0
    release.set()
    assert repo.wait_commit(1, 30)
    done = repo.commit_status()
    assert done["committedEpoch"] == 1 and done["state"] == "idle" and (repo.current_tree() / "a.py").read_text() == "a = 1\n"


def test_a_push_during_a_build_is_published_by_a_follow_up_build_and_never_under_the_wrong_bytes(repo, slow_build):
    inside, release = slow_build
    put(repo, **{"a.py": "v = 1\n", "b.py": "b = 1\n"})
    first = repo.request_commit()
    assert inside.wait(10)
    put(repo, **{"a.py": "v = 3\n"})  # the same path re-sent while the build of epoch 1 is linking it
    joined = repo.request_commit()
    assert joined["epoch"] == first["epoch"] + 1  # rows changed since the snapshot: a new epoch, not a join
    release.set()
    assert repo.wait_commit(joined["epoch"], 60)
    assert (repo.current_tree() / "a.py").read_text() == "v = 3\n"  # the follow-up build published what was sent last
    with repo._db().read() as conn:
        rows = {p: (s, st) for p, s, st in conn.execute("SELECT path, sha, state FROM files")}
    assert rows["a.py"] == (sha("v = 3\n"), manifest_db.COMMITTED) and rows["b.py"][1] == manifest_db.COMMITTED


def test_a_commit_with_nothing_new_joins_the_running_build(repo, slow_build):
    inside, release = slow_build
    put(repo, **{"a.py": "a = 1\n"})
    first = repo.request_commit()
    assert inside.wait(10)
    again = repo.request_commit()  # a second client commits what the build already has
    assert again["epoch"] == first["epoch"]
    release.set()
    assert repo.wait_commit(first["epoch"], 30) and repo.commit_status()["committedEpoch"] == first["epoch"]


def test_a_file_another_client_sent_during_a_build_is_published_for_that_client_too(repo, slow_build):
    inside, release = slow_build
    put(repo, **{"a.py": "a = 1\n"})
    repo.request_commit()
    assert inside.wait(10)
    put(repo, **{"b.py": "b = 1\n"})  # client B uploads, then commits
    b = repo.request_commit()
    release.set()
    assert repo.wait_commit(b["epoch"], 60)
    assert sorted(p.name for p in repo.current_tree().iterdir()) == ["a.py", "b.py"]  # not left staged behind A's epoch


def test_a_build_cut_off_by_a_restart_is_started_again_from_the_database(repo):
    put(repo, **{"a.py": "a = 1\n"})
    db = repo._db()
    with db.tx() as conn:  # what a process leaves when it dies in the middle of a build
        manifest_db.ManifestDB.set_meta(conn, "commit_epoch", 1)
        manifest_db.ManifestDB.set_meta(conn, "commit_state", "building")
        manifest_db.ManifestDB.set_meta(conn, "snapshot_seq", manifest_db.ManifestDB.get_meta(conn, "change_seq", "0"))  # it took its snapshot, and no row changed since
    assert repo.commit_status()["state"] in ("building", "queued", "idle")  # reading the status starts the build again
    assert repo.wait_commit(1, 60)
    assert (repo.current_tree() / "a.py").read_text() == "a = 1\n"


def test_a_failed_build_is_reported_and_a_new_commit_repeats_it(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("disk went away")))
    status = repo.request_commit()
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"])
    failed = repo.commit_status()
    assert failed["state"] == "failed" and failed["reason"] == "OSError" and failed["committedEpoch"] == 0
    monkeypatch.setattr(store.Repo, "_build_generation", real)
    again = repo.request_commit()
    assert repo.wait_commit(again["epoch"], 60) and (repo.current_tree() / "a.py").exists()


def test_a_build_that_cannot_take_its_lock_for_lack_of_space_ends_its_run_and_is_retried_when_space_is_back(repo, monkeypatch):
    import errno

    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._take_build_lock

    def full(self):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store.Repo, "_take_build_lock", full)
    status = repo.request_commit()
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"], 30)  # the run ended (it did not hang) and says why
    assert not repo._build_alive()  # a run that never ended would keep every later commit from starting a build
    assert repo.commit_status()["state"] == "failed"
    monkeypatch.setattr(store.Repo, "_take_build_lock", real)
    again = repo.request_commit()
    assert repo.wait_commit(again["epoch"], 60) and (repo.current_tree() / "a.py").exists()


def test_the_build_reports_progress(repo, monkeypatch):
    put(repo, **{f"f{i}.py": f"x = {i}\n" for i in range(30)})
    ticks = iter(range(0, 10**6, 11))
    real_clock = store._monotonic

    def clock() -> float:  # every report is due: more than ten seconds pass between two rows, for the build only: the deadline of ``wait_commit`` is on this clock too
        return float(next(ticks)) if threading.current_thread().name.startswith("local-repo-commit") else real_clock()

    monkeypatch.setattr(store, "_monotonic", clock)
    real = store.Repo._changes_code
    seen: list[dict] = []

    def paused(self, *args, **kwargs):  # the generation is built and not yet published: what a client polling now would read
        seen.append(self.commit_status()["progress"])
        return real(self, *args, **kwargs)

    monkeypatch.setattr(store.Repo, "_changes_code", paused)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"])  # no timeout: the wait's own clock reads would otherwise spend the fake clock's ticks (and its 60 s) in the middle of the build
    assert seen and seen[0]["total"] == 30 and seen[0]["done"] >= 29  # the persisted progress advanced, not only the calls


def test_the_janitor_starts_a_build_a_restart_cut_off_instead_of_leaving_the_commit_unpublished(repo):
    put(repo, **{"a.py": "a = 1\n"})
    with repo._db().tx() as conn:  # a process died mid-build: the commit is requested, nothing builds it, no lock is held
        manifest_db.ManifestDB.set_meta(conn, "commit_epoch", 1)
        manifest_db.ManifestDB.set_meta(conn, "commit_state", "building")
        manifest_db.ManifestDB.set_meta(conn, "snapshot_seq", manifest_db.ManifestDB.get_meta(conn, "change_seq", "0"))
    repo.janitor()  # no client reads the status: the janitor of a restarted process is the only one to notice
    assert repo.wait_commit(1, 60)
    assert (repo.current_tree() / "a.py").read_text() == "a = 1\n"


def test_a_build_that_fails_before_it_has_the_build_lock_ends_the_wait_with_its_error(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})

    def broken(self, db):
        raise StoreError("repository_busy")

    monkeypatch.setattr(store.Repo, "_wait_build_lock", broken)
    status = repo.request_commit()
    with pytest.raises(StoreError) as exc:
        repo.wait_commit(status["epoch"], SETTLE_S)  # not left waiting for a thread that has gone
    assert exc.value.reason == "repository_busy"


def test_a_failed_build_does_not_stop_the_janitor(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("disk went away")))
    status = repo.request_commit()
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"])
    assert repo.commit_status()["state"] == "failed"
    (repo.generations / ".build-000099").mkdir()
    assert repo.janitor()["builds"] == 1 and not (repo.generations / ".build-000099").exists()  # a failed build does not hold the janitor off
    monkeypatch.setattr(store.Repo, "_build_generation", real)
    assert repo.wait_commit(repo.request_commit()["epoch"], 60)


def test_a_worker_thread_that_cannot_start_is_not_left_listed_as_running(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real_start = threading.Thread.start

    def refuse(self):
        if self.name.startswith("local-repo-commit"):
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError):
        repo.request_commit()
    assert not repo._build_alive()  # a run whose event is never set would keep every later commit and the janitor from starting a worker
    monkeypatch.setattr(threading.Thread, "start", real_start)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60) and (repo.current_tree() / "a.py").exists()


def test_the_call_of_an_epoch_that_is_published_is_made_even_when_a_later_epoch_of_the_same_worker_fails(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    inside, release = threading.Event(), threading.Event()
    real = store.Repo._build_generation
    calls = []

    def build(self, db, progress=None):
        calls.append(1)
        if len(calls) == 1:
            inside.set()
            assert release.wait(30)
            return real(self, db, progress)
        raise OSError("the disk went away")

    monkeypatch.setattr(store.Repo, "_build_generation", build)
    told: list[str] = []
    first_told = threading.Event()
    first = repo.request_commit(lambda: (told.append("first"), first_told.set()))
    assert inside.wait(30)
    put(repo, **{"b.py": "b = 1\n"})  # lands during the build: it needs an epoch of its own
    second = repo.request_commit(lambda: told.append("second"))
    assert second["epoch"] == first["epoch"] + 1
    release.set()
    with pytest.raises(OSError):
        repo.wait_commit(second["epoch"], 60)
    assert first_told.wait(SETTLE_S)  # the first epoch was published and is told, by its own thread, which may run after the failure is seen
    assert told == ["first"]  # the second failed and is not


def test_a_commit_that_queues_as_the_worker_ends_is_built_and_its_call_waits_for_it(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._epochs
    seen = {"n": 0}
    told: list[int] = []
    called = threading.Event()

    def epochs(self, db):
        out = real(self, db)
        if threading.current_thread().name.startswith("local-repo-commit"):
            seen["n"] += 1
            if seen["n"] == 2:  # the worker has just found nothing left, and a commit queues before it retires
                self.request_commit(lambda: (told.append(self.commit_status()["committedEpoch"]), called.set()))
        return out

    monkeypatch.setattr(store.Repo, "_epochs", epochs)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)
    assert called.wait(30)  # the follow-up's own call, signalled by the call itself
    assert told and told[0] >= status["epoch"] + 1  # called only once its own epoch is published, not when the worker that was ending left


def test_an_upload_that_lands_after_the_snapshot_stays_staged_until_the_next_commit(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation

    def build(self, db, progress=None):
        put(repo, **{"b.py": "b = 1\n"})  # between the snapshot sequence and the read of the rows, as a push from another request would
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", build)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)
    tree = repo.current_tree()
    assert (tree / "a.py").exists() and not (tree / "b.py").exists()  # b.py was not part of the snapshot this commit asked for
    monkeypatch.setattr(store.Repo, "_build_generation", real)
    again = repo.request_commit()
    assert repo.wait_commit(again["epoch"], 60) and (repo.current_tree() / "b.py").exists()


def test_a_build_of_a_repository_deleted_and_registered_again_does_not_publish_into_the_new_one(repo, monkeypatch, tmp_path):
    put(repo, **{"a.py": "a = 1\n"})
    inside, release = threading.Event(), threading.Event()
    real = store.Repo._changes_code

    def paused(self, *args, **kwargs):
        out = real(self, *args, **kwargs)
        inside.set()
        assert release.wait(30)
        return out

    monkeypatch.setattr(store.Repo, "_changes_code", paused)
    status = repo.request_commit()
    assert inside.wait(30)
    repo.destroy()
    again = store.Repo("org1", "user1", KEY, base=tmp_path)
    again.save_meta(name="shop2")
    put(again, **{"z.py": "z = 1\n"})
    release.set()
    with pytest.raises(store.StoreError) as exc:
        repo.wait_commit(status["epoch"], 60)
    assert exc.value.reason == "repository_removed"
    assert again.current_tree() is None or again.current_tree().exists()  # never a pointer at the generation that went with the old folder


def test_the_call_of_a_commit_whose_build_failed_is_made_when_the_build_that_replaces_it_publishes(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("the disk went away")))
    told: list[str] = []
    called = threading.Event()
    status = repo.request_commit(lambda: (told.append("first"), called.set()))
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"], 60)
    assert told == []
    monkeypatch.setattr(store.Repo, "_build_generation", real)
    again = repo.request_commit()  # a later commit, or a status read that restarts a queued build: no call of its own
    assert repo.wait_commit(again["epoch"], 60)
    assert called.wait(30)  # signalled by the call itself
    assert told == ["first"]  # the push that was published late is still handed to the connector


def test_an_interrupt_in_the_build_thread_ends_the_run_and_is_not_swallowed(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    repo.request_commit()
    repo.wait_commit(1, 60)
    put(repo, **{"b.py": "b = 1\n"})

    def interrupted(self, db, epoch):
        raise KeyboardInterrupt

    monkeypatch.setattr(store.Repo, "_build_epoch", interrupted)
    with repo._lock:
        db = repo._db(create=True)
        with db.tx() as conn:
            store.ManifestDB.set_meta(conn, "commit_epoch", 5)
    run = store._Build()
    with pytest.raises(KeyboardInterrupt):
        repo._run_builds(run)
    assert run.done.is_set() and run.finished  # the run is ended for whoever waits, and the interrupt still reaches the thread


def test_a_worker_runs_in_the_context_of_the_call_that_asked_for_the_commit(repo, monkeypatch):
    import contextvars

    var = contextvars.ContextVar("request_id", default="none")
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation
    seen: list[str] = []

    def spying(self, db, progress=None):
        seen.append(var.get())
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", spying)
    var.set("req-42")  # what the middleware binds for the request
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)
    assert seen == ["req-42"]  # a bare thread would start with the default and log without the fields of the request


def test_the_epoch_a_call_asked_for_is_returned_even_when_another_commit_queued_a_later_one(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real, real_build = store.Repo._attach, store.Repo._build_epoch
    done = {"b": False}
    release = threading.Event()

    def build(self, db, epoch, *args, **kwargs):
        if self.dir != repo.dir:
            return real_build(self, db, epoch, *args, **kwargs)  # a worker of another test's repository is not this test's to hold
        assert release.wait(30)  # the worker takes no snapshot until the other commit has queued: a snapshot taken after the second upload would
        return real_build(self, db, epoch, *args, **kwargs)  # make that commit join epoch 1 (correctly), which is not what this test is about

    def attach(self, epoch, on_published):
        real(self, epoch, on_published)
        if not done["b"] and self.dir == repo.dir:  # another repository's commit is not the one this test races
            done["b"] = True
            put(repo, **{"b.py": "b = 1\n"})
            repo.request_commit()  # another commit queues the next epoch before this call reads its status
            release.set()

    monkeypatch.setattr(store.Repo, "_build_epoch", build)
    monkeypatch.setattr(store.Repo, "_attach", attach)
    other = store.Repo("org9", "user9", "other-key-0009", base=repo.dir.parents[2])
    other.save_meta(name="other")
    put(other, **{"z.py": "z = 1\n"})
    other.commit()  # another repository's commit goes through the same hooks first: it must not use up the one this test races
    status = repo.request_commit()
    assert status["requestedEpoch"] == 1 and status["epoch"] >= 2  # the status is the latest; the call waits for its own
    assert repo.wait_commit(status["requestedEpoch"], 60)


def test_a_commit_requested_after_the_build_took_a_snapshot_that_holds_its_upload_joins_that_build(repo, monkeypatch):
    """The other order of the test above: the snapshot lands between the second upload and the second request, so that build already holds what the
    second commit would publish and the commit joins it (the same epoch back) instead of queueing another."""
    put(repo, **{"a.py": "a = 1\n"})
    real, real_epoch, real_build = store.Repo._attach, store.Repo._build_epoch, store.Repo._build_generation
    gate, reached, hold = threading.Event(), threading.Event(), threading.Event()
    joined: list[int] = []

    def build_epoch(self, db, epoch, *args, **kwargs):
        if self.dir == repo.dir:  # a worker of another test's repository is neither held nor counted
            assert gate.wait(30)
        return real_epoch(self, db, epoch, *args, **kwargs)

    def build_generation(self, db, progress=None):
        if self.dir == repo.dir:
            reached.set()
            assert hold.wait(30)
        return real_build(self, db, progress)

    other = store.Repo("org9", "user9", "other-key-0009", base=repo.dir.parents[2])
    other.save_meta(name="other")
    put(other, **{"z.py": "z = 1\n"})

    def attach(self, epoch, on_published):
        real(self, epoch, on_published)
        if not joined and self.dir == repo.dir:
            joined.append(0)
            put(repo, **{"b.py": "b = 1\n"})
            other.commit()  # another repository's worker runs the hooks too (a worker left by an earlier test would): it must not satisfy the wait below
            gate.set()  # the worker takes its snapshot now, and it holds b.py
            assert reached.wait(30)
            joined[0] = repo.request_commit()["requestedEpoch"]
            hold.set()

    monkeypatch.setattr(store.Repo, "_build_epoch", build_epoch)
    monkeypatch.setattr(store.Repo, "_build_generation", build_generation)
    monkeypatch.setattr(store.Repo, "_attach", attach)
    status = repo.request_commit()
    assert status["requestedEpoch"] == 1 and joined == [1]  # the second commit asked for no new epoch
    assert repo.wait_commit(1, 60) and (repo.current_tree() / "b.py").exists()  # and its upload is published by the build it joined


def test_a_replacement_repository_does_not_join_or_inherit_the_failure_of_the_worker_of_the_one_it_replaced(repo, monkeypatch, tmp_path):
    put(repo, **{"a.py": "a = 1\n"})
    inside, release = threading.Event(), threading.Event()
    real = store.Repo._changes_code

    def paused(self, *args, **kwargs):
        out = real(self, *args, **kwargs)
        if not inside.is_set():
            inside.set()
            assert release.wait(30)
        return out

    monkeypatch.setattr(store.Repo, "_changes_code", paused)
    repo.request_commit()
    assert inside.wait(30)
    old_run = store._builds[str(repo.dir)]
    repo.destroy()
    again = store.Repo("org1", "user1", KEY, base=tmp_path)
    again.save_meta(name="shop2")
    put(again, **{"z.py": "z = 1\n"})
    release.set()
    new_status = again.request_commit()  # queued while the old worker is still ending
    assert old_run.done.wait(60) and isinstance(old_run.error, store.StoreError) and old_run.error.reason == "repository_removed"
    assert again.wait_commit(new_status["requestedEpoch"], 60)  # built by a worker of its own
    assert (again.current_tree() / "z.py").exists() and again.commit_status()["state"] != "failed"


def test_an_object_that_cannot_be_removed_after_the_switch_does_not_fail_the_publication(repo, monkeypatch):
    import errno
    from pathlib import Path

    put(repo, **{"a.py": "a = 1\n"})
    orphan = repo._object(hashlib.sha256(b"orphan").hexdigest())
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("orphan")  # named by no row: the cleanup after the switch tries to remove it
    real = Path.unlink

    def refuse(self, *a, **k):
        if self == orphan:
            raise OSError(errno.EACCES, "Permission denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)  # the tree is switched and the rows are committed: this is not a failed publication
    assert repo.commit_status()["committedEpoch"] >= status["epoch"] and (repo.current_tree() / "a.py").exists()


def test_a_retry_right_after_a_failed_commit_inherits_its_call_even_when_the_old_worker_is_still_settling(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real_gen = store.Repo._build_generation
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("the disk went away")))
    real_settle = store.Repo._settle
    after_done = threading.Event()

    def settle(self, leftover, error, incarnation=None):
        out = real_settle(self, leftover, error, incarnation)
        assert not store._builds[str(self.dir)].done.is_set()  # the call is parked before the run is ended
        after_done.set()
        return out

    monkeypatch.setattr(store.Repo, "_settle", settle)
    told: list[str] = []
    called = threading.Event()
    status = repo.request_commit(lambda: (told.append("first"), called.set()))
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"], 60)
    assert after_done.is_set()
    monkeypatch.setattr(store.Repo, "_build_generation", real_gen)
    again = repo.request_commit()  # the retry starts at once: its worker finds the parked call
    assert repo.wait_commit(again["epoch"], 60) and called.wait(30) and told == ["first"]


def test_the_calls_a_replacement_inherited_go_back_to_the_queue_when_its_thread_cannot_start(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    key = str(repo.dir)
    store._orphans[key] = (repo._incarnation(repo._db()), [(1, lambda: None)])
    real_start = threading.Thread.start

    def refuse(self):
        if self.name.startswith("local-repo-commit"):
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError):
        repo.request_commit()
    assert len(store._orphans.get(key, (None, []))[1]) >= 1  # not lost with the run that never started
    store._orphans.pop(key, None)


def test_a_caller_is_woken_when_its_epoch_publishes_not_when_a_later_epoch_of_the_worker_ends(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._build_generation
    second_inside, release_second = threading.Event(), threading.Event()
    third_inside, release_third = threading.Event(), threading.Event()
    calls = []

    def build(self, db, progress=None):
        calls.append(1)
        if len(calls) == 2:
            second_inside.set()
            assert release_second.wait(30)
        if len(calls) == 3:
            third_inside.set()  # the third epoch is a long build: held here until the test lets it go
            assert release_third.wait(30)
        return real(self, db, progress)

    monkeypatch.setattr(store.Repo, "_build_generation", build)
    first = repo.request_commit()
    assert repo.wait_commit(first["requestedEpoch"], 60)
    put(repo, **{"b.py": "b = 1\n"})
    second = repo.request_commit()
    assert second_inside.wait(30)
    put(repo, **{"c.py": "c = 1\n"})
    third = repo.request_commit()  # queued behind the second
    release_second.set()
    assert third_inside.wait(30)  # the worker has gone on to the third epoch, which does not finish until released
    assert repo.wait_commit(second["requestedEpoch"], 30)  # the caller of the second is woken by its publication, not by the worker's end
    assert repo.commit_status()["committedEpoch"] < third["requestedEpoch"]  # the third is still being built
    release_third.set()
    assert repo.wait_commit(third["requestedEpoch"], 60)


def test_a_commit_call_that_is_slow_does_not_hold_the_next_epoch(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    stuck, release = threading.Event(), threading.Event()
    first = repo.request_commit(lambda: (stuck.set(), release.wait(30)))
    assert repo.wait_commit(first["requestedEpoch"], 60)
    assert stuck.wait(30)  # the call is blocked on its broker
    put(repo, **{"b.py": "b = 1\n"})
    second = repo.request_commit()
    assert repo.wait_commit(second["requestedEpoch"], 30)  # the next epoch was built while the call waits
    release.set()


def test_the_status_fields_come_from_one_snapshot(repo):
    put(repo, **{"a.py": "a = 1\n"})
    status = repo.request_commit()
    repo.wait_commit(status["requestedEpoch"], 60)
    out = repo.commit_status()
    assert out["committedEpoch"] <= out["epoch"] and "requestedEpoch" not in out


def test_a_failure_is_recorded_even_when_the_incarnation_could_not_be_read_at_the_start(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._incarnation
    calls = {"n": 0}

    def flaky(self, db):  # a transient database error at the start of the run reads as no incarnation
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, db)

    monkeypatch.setattr(store.Repo, "_incarnation", flaky)
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("the disk went away")))
    status = repo.request_commit()
    with pytest.raises(OSError):
        repo.wait_commit(status["requestedEpoch"], 60)
    assert repo.commit_status()["state"] == "failed"  # not left "building", which a later worker would take for a cut-off build


def _cut_off_after_the_snapshot(repo):
    """What a process leaves when it exits while its (daemon) build thread builds epoch 2: the epoch is requested, the state is ``building`` and the
    snapshot was taken, and files were uploaded since."""
    put(repo, **{"a.py": "a = 1\n"})
    repo.request_commit()
    repo.wait_commit(1, 60)
    put(repo, **{"b.py": "b = 1\n"})
    with repo._db().tx() as conn:
        store.ManifestDB.set_meta(conn, "commit_epoch", 2)
        store.ManifestDB.set_meta(conn, "commit_state", "building")
        store.ManifestDB.set_meta(conn, "snapshot_seq", int(store.ManifestDB.get_meta(conn, "change_seq")))
    put(repo, **{"c.py": "c = 1\n"})  # uploaded after the snapshot


def test_a_commit_after_a_restart_that_cut_a_build_off_publishes_in_one_call(repo):
    _cut_off_after_the_snapshot(repo)
    status = repo.request_commit()  # the client's normal flow: one commit after its uploads
    assert repo.wait_commit(status["requestedEpoch"], 60)
    tree = repo.current_tree()
    assert (tree / "b.py").exists() and (tree / "c.py").exists() and repo.commit_status()["state"] != "failed"


def test_an_epoch_cut_off_after_its_snapshot_is_published_by_the_status_read_without_another_commit(repo):
    _cut_off_after_the_snapshot(repo)
    repo.commit_status()  # a status poll restarts the build from the database
    assert repo.wait_commit(2, 60)  # built from a fresh snapshot: what a late-starting queued build publishes too
    assert (repo.current_tree() / "b.py").exists() and (repo.current_tree() / "c.py").exists()  # the upload after the cut-off snapshot is in it


def test_a_failure_write_that_is_interrupted_is_not_swallowed(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    repo.request_commit()
    repo.wait_commit(1, 60)
    put(repo, **{"b.py": "b = 1\n"})
    with repo._db().tx() as conn:
        store.ManifestDB.set_meta(conn, "commit_epoch", 2)
    monkeypatch.setattr(store.Repo, "_build_generation", lambda self, db, progress=None: (_ for _ in ()).throw(OSError("the disk went away")))
    real = store.ManifestDB.set_meta

    def interrupt(conn, key, value):
        if key == "commit_state" and value == "failed":
            raise KeyboardInterrupt
        return real(conn, key, value)

    monkeypatch.setattr(store.ManifestDB, "set_meta", staticmethod(interrupt))
    run = store._Build()
    run.incarnation = repo._incarnation(repo._db())
    with pytest.raises(KeyboardInterrupt):
        repo._run_builds(run)  # a bare ``except BaseException`` around the failure write would swallow it
    assert run.done.is_set()


def test_a_cleanup_that_fails_after_the_publication_does_not_fail_the_published_epoch(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    monkeypatch.setattr(store.Repo, "gc_history", lambda self, db: (_ for _ in ()).throw(OSError("the disk went away")))
    status = repo.request_commit()
    assert repo.wait_commit(status["requestedEpoch"], 60)  # published: the caller is told so
    after = repo.commit_status()
    assert after["state"] != "failed" and after["committedEpoch"] == status["requestedEpoch"]  # and the status does not say "commit again"
    assert (repo.current_tree() / "a.py").exists()


@pytest.mark.parametrize("error", ["file", "sqlite"])
def test_a_failed_commit_logs_no_path_driver_text_or_org_and_user_id(tmp_path, monkeypatch, caplog, error):
    import sqlite3

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-secret-id", "user-secret-id", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    put(repo, **{"a.py": "a = 1\n"})

    text = "SELECT secret-query FROM files at /org-secret-id/user-secret-id"  # built here: the failing line below must not carry the literal into a traceback

    def boom(self, db, progress=None):
        failure = FileNotFoundError(str(self.dir)) if error == "file" else sqlite3.OperationalError(text)
        raise failure

    monkeypatch.setattr(store.Repo, "_build_generation", boom)
    with caplog.at_level("DEBUG"):
        status = repo.request_commit()
        with pytest.raises((OSError, sqlite3.Error, store.StoreError)):
            repo.wait_commit(status["requestedEpoch"], 60)
    assert any("commit_failed" in r.getMessage() for r in caplog.records), "the failure was not logged"
    for text in (caplog.text, *(str(r.exc_text) for r in caplog.records)):
        assert "secret-query" not in text and "org-secret-id" not in text and "user-secret-id" not in text, text


def test_a_status_read_while_the_build_ends_does_not_start_a_second_build(repo, monkeypatch):
    # The run ends (its failure recorded, then done) while the status reads the stored state, which still says "queued".
    db = repo._db(create=True)
    with db.tx() as conn:
        store.ManifestDB.set_meta(conn, "commit_epoch", 1)
        store.ManifestDB.set_meta(conn, "committed_epoch", 0)
        store.ManifestDB.set_meta(conn, "commit_state", "queued")
    run = store._Build()
    monkeypatch.setitem(store._builds, str(repo.dir), run)
    real_get = store.ManifestDB.get_meta

    def get_meta(conn, key, default=None):
        value = real_get(conn, key, default)
        if key == "commit_state":
            run.done.set()
        return value

    monkeypatch.setattr(store.ManifestDB, "get_meta", staticmethod(get_meta))
    started = []
    monkeypatch.setattr(store.Repo, "_start_build", lambda self: started.append(1))
    assert repo.commit_status()["state"] == "queued"
    assert started == []  # the run was alive when the status began; a stale "queued" must not start another
