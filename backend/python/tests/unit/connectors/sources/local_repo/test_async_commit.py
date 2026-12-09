"""The commit is a background build: it returns at once with an epoch, reports progress, takes in pushes that land during it, and resumes after a restart."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import threading

import pytest

from app.connectors.sources.local_repo import manifest_db, store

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
    seen = []
    real = store.Repo._progress

    def spy(db):
        report = real(db)

        def wrapped(done):
            report(done)
            seen.append(done)

        return wrapped

    monkeypatch.setattr(store.Repo, "_progress", staticmethod(spy))
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)
    assert seen and max(seen) >= 29


def test_the_janitor_starts_a_build_a_restart_cut_off_instead_of_leaving_the_commit_unpublished(repo):
    put(repo, **{"a.py": "a = 1\n"})
    with repo._db().tx() as conn:  # a process died mid-build: the commit is requested, nothing builds it, no lock is held
        manifest_db.ManifestDB.set_meta(conn, "commit_epoch", 1)
        manifest_db.ManifestDB.set_meta(conn, "commit_state", "building")
    repo.janitor()  # no client reads the status: the janitor of a restarted process is the only one to notice
    assert repo.wait_commit(1, 60)
    assert (repo.current_tree() / "a.py").read_text() == "a = 1\n"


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
    first = repo.request_commit(lambda: told.append("first"))
    assert inside.wait(30)
    put(repo, **{"b.py": "b = 1\n"})  # lands during the build: it needs an epoch of its own
    second = repo.request_commit(lambda: told.append("second"))
    assert second["epoch"] == first["epoch"] + 1
    release.set()
    with pytest.raises(OSError):
        repo.wait_commit(second["epoch"], 60)
    assert told == ["first"]  # the first epoch was published and is told; the second failed and is not


def test_a_commit_that_queues_as_the_worker_ends_is_built_and_its_call_waits_for_it(repo, monkeypatch):
    put(repo, **{"a.py": "a = 1\n"})
    real = store.Repo._epochs
    seen = {"n": 0}
    told: list[int] = []

    def epochs(self, db):
        out = real(self, db)
        if threading.current_thread().name.startswith("local-repo-commit"):
            seen["n"] += 1
            if seen["n"] == 2:  # the worker has just found nothing left, and a commit queues before it retires
                self.request_commit(lambda: told.append(self.commit_status()["committedEpoch"]))
        return out

    monkeypatch.setattr(store.Repo, "_epochs", epochs)
    status = repo.request_commit()
    assert repo.wait_commit(status["epoch"], 60)
    deadline = threading.Event()
    for _ in range(300):
        if told:
            break
        deadline.wait(0.1)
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
    status = repo.request_commit(lambda: told.append("first"))
    with pytest.raises(OSError):
        repo.wait_commit(status["epoch"], 60)
    assert told == []
    monkeypatch.setattr(store.Repo, "_build_generation", real)
    again = repo.request_commit()  # a later commit, or a status read that restarts a queued build: no call of its own
    assert repo.wait_commit(again["epoch"], 60)
    for _ in range(100):
        if told:
            break
        threading.Event().wait(0.1)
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
