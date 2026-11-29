"""The durability points: every object a batch names, the new generation, and the switch, before any row says they are committed."""

# ruff: noqa: ANN201, ANN202, ANN001
from __future__ import annotations

import hashlib

import pytest

from app.connectors.sources.local_repo import manifest_db, store

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def e(path, text):
    return {"path": path, "sha256": sha(text), "content": text}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.delenv("PIPESHUB_LOCAL_REPO_SYNCFS", raising=False)
    store._OWN_FS.clear()
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def tree_map(repo):
    tree = repo.current_tree()
    return {str(p.relative_to(tree)): p.read_bytes() for p in tree.rglob("*") if p.is_file()}


def test_a_retried_batch_makes_the_objects_that_survived_a_crash_durable_too(repo, monkeypatch):
    batch = [e(f"f{i}.py", f"{i}\n") for i in range(10)]
    for item in batch:  # what a process killed after the renames and before the durability point leaves
        obj = repo._object(item["sha256"])
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_text(item["content"])
    synced = []
    real = store._sync_files
    monkeypatch.setattr(store, "_sync_files", lambda paths: (synced.extend(paths), real(paths))[1])
    stored, _ = repo.store(batch)
    assert len(stored) == 10 and len(set(synced)) == 10  # every object the batch names passed through the durability point


def test_an_object_that_is_short_or_damaged_is_written_again_not_trusted(repo):
    item = e("a.py", "right bytes\n")
    obj = repo._object(item["sha256"])
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_text("right")  # a torn write that kept the name
    repo.store([item])
    assert obj.read_text() == "right bytes\n"
    obj.write_text("wrong bytes!\n")  # same size, other bytes
    repo.store([item])
    assert obj.read_text() == "right bytes\n"


def test_the_default_durability_point_is_the_batchs_own_files_and_not_a_syncfs_of_the_volume(repo, monkeypatch):
    calls = {"syncfs": 0, "files": 0}
    monkeypatch.setattr(store, "_syncfs", lambda path: calls.__setitem__("syncfs", calls["syncfs"] + 1) or True)
    real = store._sync_files
    monkeypatch.setattr(store, "_sync_files", lambda paths: (calls.__setitem__("files", calls["files"] + len(paths)), real(paths))[1])
    repo.store([e(f"f{i}.py", f"{i}\n") for i in range(12)])
    assert calls == {"syncfs": 0, "files": 12}


def test_syncfs_is_used_only_where_the_store_has_a_file_system_of_its_own(repo, monkeypatch):
    calls = {"syncfs": 0, "files": 0}
    monkeypatch.setattr(store, "_syncfs", lambda path: calls.__setitem__("syncfs", calls["syncfs"] + 1) or True)
    real = store._sync_files
    monkeypatch.setattr(store, "_sync_files", lambda paths: (calls.__setitem__("files", calls["files"] + len(paths)), real(paths))[1])
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_SYNCFS", "1")
    repo.store([e("a.py", "a\n")])
    assert calls == {"syncfs": 1, "files": 0}


def test_the_folders_that_gained_an_entry_are_synced_with_the_batch(repo, monkeypatch):
    folders = []
    real = store._sync_folders
    monkeypatch.setattr(store, "_sync_folders", lambda f: (folders.append(set(f)), real(f))[1])
    batch = [e(f"f{i}.py", f"{i}\n") for i in range(5)]
    repo.store(batch)
    synced = set().union(*folders)
    assert {repo._object(item["sha256"]).parent for item in batch} | {repo.objects, repo.dir} <= synced


def test_a_commit_puts_the_generation_and_the_switch_on_disk_before_any_row_is_committed(repo, monkeypatch):
    repo.store([e("a/x.py", "x\n"), e("b.py", "b\n")])
    events = []
    real_folders, real_rename = store._sync_folders, store.os.rename
    monkeypatch.setattr(store, "_sync_folders", lambda f: (events.append(("folders", frozenset(p.name for p in f))), real_folders(f))[1])
    monkeypatch.setattr(store.os, "rename", lambda a, b, *k: (events.append(("rename", str(b).rsplit("/", 1)[-1])), real_rename(a, b, *k))[1])
    real_point, real_mark = store.Repo._point_at, store.Repo._mark_committed
    monkeypatch.setattr(store.Repo, "_point_at", lambda self, name: (events.append(("switch", name)), real_point(self, name))[1])
    monkeypatch.setattr(store.Repo, "_mark_committed", lambda self, *a, **k: (events.append(("mark",)), real_mark(self, *a, **k))[1])
    repo.commit()
    order = [ev[0] for ev in events]
    folders_before_rename = next(i for i, ev in enumerate(events) if ev[0] == "folders" and any(n.startswith(".build-") for n in ev[1]))
    assert order.index("rename") > folders_before_rename  # the build's own folders are synced before it takes its name
    after_rename = events[order.index("rename") + 1]
    assert after_rename[0] == "folders" and "generations" in after_rename[1]  # then the entry in generations/
    switch = order.index("switch")
    assert order.index("rename") < switch < order.index("mark")
    assert any(ev[0] == "folders" and repo.dir.name in ev[1] for ev in events[switch:order.index("mark")])  # and the switch itself, before the rows


def test_rows_are_marked_committed_only_for_the_bytes_that_were_built(repo):
    """Compare-and-set: a path re-sent while its older bytes were being built stays staged, with its newer sha."""
    repo.store([e("a.py", "v = 1\n")])
    db = repo._db()
    built = [("a.py", sha("v = 1\n"))]
    repo.store([e("a.py", "v = 3\n")])  # the client re-sent the path while the build of v1 ran
    repo._mark_committed(db, built, [])
    with db.read() as conn:
        row = manifest_db.ManifestDB.row(conn, "a.py")
    assert row[0] == sha("v = 3\n") and row[3] == manifest_db.STAGED
    assert repo.staged_bytes("a.py") == b"v = 3\n"  # and its object was not removed by the cleanup


def test_a_staged_row_whose_object_is_gone_fails_the_commit_and_is_never_served_from_the_older_copy(repo):
    repo.store([e("a.py", "v1\n"), e("b.py", "b\n")])
    repo.commit()
    repo.store([e("a.py", "v2\n")])
    repo._object(sha("v2\n")).unlink()  # the staged bytes are lost (disk fault, janitor bug)
    with pytest.raises(store.StoreError) as exc:
        repo.commit()
    assert exc.value.reason == "staged_bytes_missing"
    assert tree_map(repo) == {"a.py": b"v1\n", "b.py": b"b\n"}  # the old generation still serves, under its own row
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.row(conn, "a.py")[3] == manifest_db.STAGED  # not committed at sha(v2) over v1 bytes
    assert repo.diff([{"path": "a.py", "sha256": sha("v2\n"), "size": 3}], False, []).upload == ["a.py"]  # the client is asked for the bytes again
    repo.store([e("a.py", "v2\n")])
    repo.commit()
    assert tree_map(repo) == {"a.py": b"v2\n", "b.py": b"b\n"}


def test_the_downgrade_export_records_when_it_was_made(repo):
    repo.store([e("a.py", "a\n")])
    repo.commit()
    repo.export_for_downgrade()
    with repo._db().read() as conn:
        assert int(manifest_db.ManifestDB.get_meta(conn, "downgraded_at", "0")) > 0
