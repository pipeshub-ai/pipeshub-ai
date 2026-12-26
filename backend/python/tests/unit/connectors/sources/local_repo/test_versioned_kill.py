"""Real SIGKILLs (a child process kills itself) in the middle of the versioned rows' own transactions: the commit, the re-derivation after a
rollback, and the collection of objects. The checks run in a new process afterwards."""

# ruff: noqa: ANN201
from __future__ import annotations

import hashlib
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import store
from app.connectors.sources.local_repo.manifest_db import ManifestDB
from tests.support.release_before_versioned_rows import store as old

KEY = "repo-key-0001"
ROOT = Path(__file__).resolve().parents[5]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def e(path, text):
    return {"path": path, "sha256": sha(text), "content": text}


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    return tmp_path


def child(base: Path, body: str) -> int:
    code = textwrap.dedent(f"""
        import os, signal, sys
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        os.environ["PIPESHUB_LOCAL_REPO_STORE"] = {str(base)!r}
        from app.connectors.sources.local_repo import store
        from app.connectors.sources.local_repo.manifest_db import ManifestDB
        repo = store.Repo("org1", "user1", {KEY!r}, base=Path({str(base)!r}))
        def die():
            os.kill(os.getpid(), signal.SIGKILL)
        """) + textwrap.dedent(body)
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=120, check=False).returncode


def seeded(base: Path) -> store.Repo:
    repo = store.Repo("org1", "user1", KEY, base=base)
    repo.save_meta(name="x")
    repo.store([e("a.py", "def f():\n    return 1\n"), e("b.py", "b = 1\n")])
    repo.commit()
    return repo


def snapshot(repo, g):
    return {p: s for p, s, _size, _m in repo.snapshot_entries(g)}


def test_a_kill_inside_the_commit_transaction_leaves_the_old_generation_whole_and_the_retry_publishes(base):
    repo = seeded(base)
    g1 = repo.generation()
    marker = int(repo.meta()["codeChangedAt"])  # what the seed commit left; only the retry may move it
    lease, _ = repo.pin_lease(3600)
    repo.store([e("a.py", "def f():\n    return 2\n")])
    rc = child(base, """
        real = ManifestDB.set_meta
        def kill_inside(conn, key, value):
            if key == "c_committed_at":  # in the middle of the commit transaction, rows already updated in it
                die()
            return real(conn, key, value)
        ManifestDB.set_meta = staticmethod(kill_inside)
        repo.commit()
        """)
    assert rc == -signal.SIGKILL
    after = store.Repo("org1", "user1", KEY, base=base)
    assert int(after.meta()["codeChangedAt"]) == marker  # the killed commit changed no marker
    assert after.generation() == g1  # nothing of the transaction survived: not the generation, not a committed row
    with after._db().read() as conn:
        assert conn.execute("SELECT state FROM files WHERE path = 'a.py'").fetchone()[0] == 1  # still staged
        assert conn.execute("SELECT COUNT(*) FROM history WHERE died IS NULL").fetchone()[0] == 1  # and the committed version still pending
        assert ManifestDB.counters(conn) == ManifestDB.recount(conn)
    assert snapshot(after, g1)["a.py"] == sha("def f():\n    return 1\n")
    # The pointer is switched before the transaction that records the generation: the tree already serves the new generation (what the retry
    # publishes), while the rows and snapshots still say g1. The retry makes the two agree.
    assert (after.current_tree() / "a.py").read_text() == "def f():\n    return 2\n"
    after.commit()  # the retry
    assert (after.current_tree() / "a.py").read_text() == "def f():\n    return 2\n"
    assert after.generation() == g1 + 1
    assert snapshot(after, g1 + 1)["a.py"] == sha("def f():\n    return 2\n") and snapshot(after, g1)["a.py"] == sha("def f():\n    return 1\n")
    assert int(after.meta()["codeChangedAt"]) > marker  # the code graph is owed a build: the trigger was in the same transaction, and the marker moved
    after.release_lease(lease)


def test_a_kill_inside_the_rederivation_leaves_it_to_be_done_again(base):
    repo = seeded(base)
    repo.store([e("a.py", "def f():\n    return 2\n")])
    prior = old.Repo("org1", "user1", KEY, base=base)
    prior.store([{"path": "c.py", "sha256": sha("c = 1\n"), "content": "c = 1\n"}])
    prior.commit()  # the earlier release wrote after the new one
    rc = child(base, """
        real = ManifestDB.set_meta
        def kill_inside(conn, key, value):
            if key == "full_sync_reason":  # in the middle of the one transaction that re-derives
                die()
            return real(conn, key, value)
        ManifestDB.set_meta = staticmethod(kill_inside)
        repo.manifest()
        """)
    assert rc == -signal.SIGKILL
    # the database still shows the earlier writer, and the next open re-derives in full
    again = store.Repo("org1", "user1", KEY, base=base)
    assert set(again.manifest()) == {"a.py", "b.py", "c.py"}
    with again._db().read() as conn:
        assert ManifestDB.get_meta(conn, "full_sync_reason") == "earlier_writer"
        assert conn.execute("SELECT COUNT(*) FROM history WHERE died IS NULL").fetchone()[0] == 0
    assert set(snapshot(again, again.generation())) == {"a.py", "b.py", "c.py"}


def test_a_kill_between_unlinking_an_object_and_forgetting_its_candidate_leaves_a_candidate_the_next_pass_drops(base):
    repo = seeded(base)
    repo.store([e("a.py", "def f():\n    return 4\n")])
    stale = repo._object(sha("def f():\n    return 3\n"))  # bytes a replaced upload left, named by no row, queued for removal
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("def f():\n    return 3\n")
    with repo._db().tx() as conn:
        conn.execute("INSERT OR IGNORE INTO gc_candidates (sha) VALUES (?)", (sha("def f():\n    return 3\n"),))
    orphan = repo._object(sha("def f():\n    return 3\n"))
    assert orphan.is_file()
    rc = child(base, """
        real = Path.unlink
        def unlink_then_die(self, *a, **k):
            real(self, *a, **k)
            if "objects" in str(self):
                die()
        Path.unlink = unlink_then_die
        repo._process_candidates(repo._db())
        """)
    assert rc == -signal.SIGKILL
    again = store.Repo("org1", "user1", KEY, base=base)
    assert not orphan.exists()
    with again._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gc_candidates").fetchone()[0] == 1  # the deletion of the candidate died with the process
    again._process_candidates(again._db())
    with again._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gc_candidates").fetchone()[0] == 0
    again.commit()
    assert snapshot(again, again.generation())["a.py"] == sha("def f():\n    return 4\n")
