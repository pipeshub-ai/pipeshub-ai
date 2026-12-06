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
