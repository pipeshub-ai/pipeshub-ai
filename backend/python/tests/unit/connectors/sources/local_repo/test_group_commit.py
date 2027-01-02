"""A batch is made durable once, before its rows commit; a process killed before that point leaves objects no row names, and no committed row."""

# ruff: noqa: ANN201
from __future__ import annotations

import hashlib
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

from app.connectors.sources.local_repo import store

KEY = "repo-key-0001"
ROOT = Path(__file__).resolve().parents[5]  # backend/python


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_a_batch_is_made_durable_once_not_once_per_file(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    repo.save_meta(name="x")
    calls, fsyncs, before_durable = [], [], []
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_SYNCFS", "1")  # the one-call form, as on a store with a file system of its own
    real = store.Repo._make_durable
    monkeypatch.setattr(store.Repo, "_make_durable", lambda self, written: (calls.append(len(written)), before_durable.append(len(fsyncs)), real(self, written))[2])
    monkeypatch.setattr(store.os, "fsync", lambda fd: fsyncs.append(fd))
    repo.store([{"path": f"f{i}.py", "sha256": sha(f"{i}\n"), "content": f"{i}\n"} for i in range(40)])
    assert calls == [40]  # one durability point for the batch
    assert before_durable == [0]  # no file was synced on its own before the batch reached its one durability point
    assert len(fsyncs) <= 50  # at most the fallback's folder syncs, never one per file written under the lock


def test_a_process_killed_before_the_durability_point_leaves_no_committed_row(tmp_path):
    child = textwrap.dedent(f"""
        import os, signal, sys
        sys.path.insert(0, {str(ROOT)!r})
        os.environ["PIPESHUB_LOCAL_REPO_STORE"] = {str(tmp_path)!r}
        from app.connectors.sources.local_repo import store
        repo = store.Repo("org1", "user1", {KEY!r}, base=__import__("pathlib").Path({str(tmp_path)!r}))
        repo.save_meta(name="x")
        import hashlib
        files = [{{"path": f"f{{i}}.py", "sha256": hashlib.sha256(f"{{i}}\\n".encode()).hexdigest(), "content": f"{{i}}\\n"}} for i in range(20)]
        repo.store(files[:5])  # a first batch that completes
        def die(self, written):
            os.kill(os.getpid(), signal.SIGKILL)  # the process is gone before the batch is durable
        store.Repo._make_durable = die
        repo.store(files[5:])
        """)
    proc = subprocess.run([sys.executable, "-I", "-c", child], capture_output=True, timeout=120, check=False)
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()[-500:]
    repo = store.Repo("org1", "user1", KEY, base=tmp_path)
    assert sorted(repo.manifest()) == [f"f{i}.py" for i in range(5)]  # only the batch that completed has rows
    with repo._db().read() as conn:
        assert store.ManifestDB.counters(conn) == store.ManifestDB.recount(conn) == (5, sum(len(f"{i}\n") for i in range(5)))
    objects = {p.name for p in repo.objects.rglob("*") if p.is_file()}
    assert objects >= {sha(f"{i}\n") for i in range(5)}  # the completed batch's bytes
    orphans = objects - {sha(f"{i}\n") for i in range(5)}
    assert orphans  # the killed batch left its objects, which no row names
    repo.commit()  # the next commit publishes the five and removes what no staged row names
    assert sorted(p.name for p in repo.current_tree().iterdir()) == [f"f{i}.py" for i in range(5)]
    assert {sha(f"{i}\n") for i in range(5)} <= {p.name for p in repo.objects.rglob("*") if p.is_file()}  # the committed files keep their objects
    # commit() returns once the files are published, before its worker lets go of the build lock; a janitor that finds it held leaves the sweep to its next pass
    if (build := store._builds.get(str(repo.dir))) is not None:
        assert build.done.wait(20)
    repo.janitor()  # the commit does not scan the object folders; the slow sweep removes what no row names
    assert {p.name for p in repo.objects.rglob("*") if p.is_file()} == {sha(f"{i}\n") for i in range(5)}
