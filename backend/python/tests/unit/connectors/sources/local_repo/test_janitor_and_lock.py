"""The janitor clears what a crash left, safely and repeatably; the repository lock holds across real processes."""

# ruff: noqa: ANN201
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import store

KEY = "repo-key-0001"
ROOT = Path(__file__).resolve().parents[5]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def put(repo, **files):
    return repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


def test_the_janitor_clears_a_crash_and_does_it_again_without_harm(repo):
    put(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    put(repo, **{"b.py": "b = 1\n"})  # staged, referenced: must stay
    orphan = repo._object(sha("orphan\n"))
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("orphan\n")  # bytes of a batch that was killed before its rows committed
    (repo.generations / ".build-000099").mkdir()
    (repo.generations / ".build-000099" / "half.py").write_text("x")
    old = repo.dir / "tmp" / "left"
    old.parent.mkdir(exist_ok=True)
    old.write_text("x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    first = repo.janitor()
    assert first["builds"] == 1 and first["objects"] == 1 and first["temporary"] == 1
    assert not orphan.exists() and not (repo.generations / ".build-000099").exists() and not old.exists()
    assert repo.staged_bytes("b.py") == b"b = 1\n"  # a row's bytes are never taken
    assert repo.janitor() == {"builds": 0, "objects": 0, "generations": 0, "temporary": 0}  # repeating changes nothing


def test_the_janitor_keeps_a_generation_a_sync_reads_and_drops_the_rest(repo):
    put(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    tree, release = repo.pin()
    put(repo, **{"a.py": "a = 2\n"})
    repo.commit()
    with store._builds_guard:
        worker = store._builds.get(str(repo.dir))
    assert worker is None or worker.done.wait(30)  # the commit returns once its epoch is published; the worker holds the build lock, which the janitor needs, until it ends
    stale = repo.generations / "g000050"
    stale.mkdir()
    repo.janitor()
    assert tree.exists() and not stale.exists()
    release()
    repo.janitor()
    assert not tree.exists() and repo.current_tree().exists()


def test_the_janitor_leaves_a_half_built_generation_while_a_build_holds_the_build_lock(repo):
    put(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    with store._builds_guard:
        worker = store._builds.get(str(repo.dir))
    assert worker is None or worker.done.wait(30)  # the commit returns once its epoch is published; the worker still holds the build lock until it ends
    building = repo.generations / ".build-000077"
    building.mkdir()
    fd = repo._take_build_lock()  # what a running build, in any process, holds
    assert fd is not None
    try:
        assert repo.janitor()["builds"] == 0 and building.exists()
    finally:
        os.close(fd)
    assert repo.janitor()["builds"] == 1 and not building.exists()


def test_the_janitor_of_the_whole_store_visits_every_repository(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    for key in ("repo-key-0001", "repo-key-0002"):
        r = store.Repo("org1", "user1", key, base=tmp_path)
        r.save_meta(name=key)
        put(r, **{"a.py": "a\n"})
        o = r._object(sha("o"))
        o.parent.mkdir(parents=True, exist_ok=True)
        o.write_text("o")
    totals = store.janitor_all(tmp_path)
    assert totals["repositories"] == 2 and totals["objects"] == 2  # each repository's orphan; the staged file a row names stays


def test_a_repository_whose_manifest_cannot_be_read_does_not_end_the_janitor_pass(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repos = []
    for key in ("repo-key-0001", "repo-key-0002", "repo-key-0003"):
        r = store.Repo("org1", "user1", key, base=tmp_path)
        r.save_meta(name=key)
        put(r, **{"a.py": "a\n"})
        repos.append(r)
    broken = sorted(repos, key=lambda r: str(r.dir))[0]
    (broken.dir / "manifest.db").write_bytes(b"this is not a database" * 500)
    for suffix in ("-wal", "-shm"):
        (broken.dir / f"manifest.db{suffix}").unlink(missing_ok=True)
    totals = store.janitor_all(tmp_path, revalidate=True)  # neither the start-up revalidation nor the visit of the broken one stops the pass
    assert totals["repositories"] == 2
    assert (broken.dir / "manifest.db").read_bytes().startswith(b"this is not a database")  # kept as it was, not replaced by empty state


def _child(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-I", "-c", textwrap.dedent(code)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _holder(tmp_path: Path, seconds: float) -> subprocess.Popen:
    """A real process that holds the repository lock for ``seconds`` and says when it has it."""
    return _child(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        from app.connectors.sources.local_repo import store
        repo = store.Repo("org1", "user1", {KEY!r}, base=Path({str(tmp_path)!r}))
        with repo._lock:
            print("held", flush=True)
            time.sleep({seconds})
        """)


def test_a_second_process_waits_for_the_repository_and_then_proceeds(repo, tmp_path, monkeypatch):
    other = _holder(tmp_path, 1.5)
    assert other.stdout.readline().strip() == b"held"
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 30)
    started = time.monotonic()
    stored, rejected = put(repo, **{"a.py": "a = 1\n"})  # blocks until the other process lets go
    assert time.monotonic() - started >= 1.0 and stored == ["a.py"] and rejected == []
    assert other.wait(30) == 0


def test_a_second_process_that_waits_too_long_is_refused_cleanly_and_changes_nothing(repo, tmp_path, monkeypatch):
    other = _holder(tmp_path, 4)
    assert other.stdout.readline().strip() == b"held"
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.5)
    with pytest.raises(store.StoreError) as exc:
        put(repo, **{"a.py": "a = 1\n"})
    assert exc.value.reason == "repository_busy"
    assert other.wait(30) == 0
    assert repo.manifest() == {}  # nothing was written while it was held
    assert put(repo, **{"a.py": "a = 1\n"})[0] == ["a.py"]  # and it works once the other has let go


def test_the_lock_is_reentrant_within_a_process(repo):
    with repo._lock:
        with repo._lock:
            assert repo.meta().get("name") == "x"


def test_the_janitor_keeps_a_published_generation_while_a_build_holds_the_build_lock(repo):
    # A build renames its generation into place and switches `current` to it a moment later; in between it is not current and no sync reads it.
    put(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    with store._builds_guard:
        worker = store._builds.get(str(repo.dir))
    assert worker is None or worker.done.wait(30)  # the commit returns when its epoch is published; the worker still holds the build lock and retires generations until it ends
    published = repo.generations / "g000099"
    published.mkdir()
    fd = repo._take_build_lock()
    assert fd is not None
    try:
        assert repo.janitor()["generations"] == 0 and published.exists()
    finally:
        os.close(fd)
    assert repo.janitor()["generations"] >= 1 and not published.exists()


def test_the_janitor_cleans_a_repository_whose_commit_failed(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    r.save_meta(name="x")
    put(r, **{"a.py": "a\n"})
    orphan = r._object(sha("orphan"))
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("orphan")
    with r._db().tx() as conn:
        store.ManifestDB.set_meta(conn, "commit_epoch", 3)
        store.ManifestDB.set_meta(conn, "commit_state", "failed")
    done = r.janitor()
    assert done["objects"] == 1 and not orphan.exists() and r._object(sha("a\n")).exists()  # the failed epoch does not stop the cleanup; staged bytes stay


def test_a_start_up_revalidation_that_could_not_take_the_store_lock_is_reported_to_be_asked_for_again(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    real = store._store_lock
    busy = {"on": True}

    def lock(base, *a, **k):  # noqa: ANN202
        if busy["on"]:
            raise store.StoreError("repository_busy")
        return real(base, *a, **k)

    monkeypatch.setattr(store, "_store_lock", lock)
    assert store.janitor_all(tmp_path, revalidate=True).get("unvalidated") == 1  # the caller keeps asking
    busy["on"] = False
    assert "unvalidated" not in store.janitor_all(tmp_path, revalidate=True)  # and stops once it has run
