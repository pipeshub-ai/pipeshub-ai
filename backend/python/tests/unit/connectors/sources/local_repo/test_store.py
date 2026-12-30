"""Manifest and diff logic of the server-side mirror of a pushed repository (no server, no database)."""

# ruff: noqa: ANN201
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import time
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.local_repo import store

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def entry(path: str, text: str) -> dict:
    return {"path": path, "sha256": sha(text), "size": len(text.encode())}


def push(repo: store.Repo, **files: str):
    """Upload files given as path=text (underscores stand for slashes only in the test's dict keys)."""
    return repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


def commit_and_retire(repo: store.Repo) -> None:
    """``commit`` returns once its epoch is published; the worker then removes the old generations. For a test that looks at what is left."""
    repo.commit()
    with store._builds_guard:
        worker = store._builds.get(str(repo.dir))
    assert worker is None or worker.done.wait(30)


@pytest.fixture
def repo(tmp_path):
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="shop")
    return r


def test_the_first_manifest_asks_for_everything_and_a_replay_asks_for_nothing(repo):
    files = [entry("a.py", "a = 1\n"), entry("pkg/b.py", "b = 1\n")]
    first = repo.diff(files, True, [])
    assert sorted(first.upload) == ["a.py", "pkg/b.py"] and first.unchanged == 0
    stored, rejected = push(repo, **{"a.py": "a = 1\n", "pkg/b.py": "b = 1\n"})
    assert sorted(stored) == ["a.py", "pkg/b.py"] and rejected == []
    again = repo.diff(files, True, [])
    assert again.upload == [] and again.unchanged == 2 and again.deleted == []


def test_only_a_changed_file_is_asked_for_again(repo):
    push(repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    d = repo.diff([entry("a.py", "a = 2\n"), entry("b.py", "b = 1\n")], True, [])
    assert d.upload == ["a.py"] and d.unchanged == 1


def test_a_complete_manifest_deletes_what_it_leaves_out_and_an_incomplete_one_does_not(repo):
    push(repo, **{"keep.py": "k\n", "gone.py": "g\n", "dir/x.py": "x\n"})
    repo.commit()
    d = repo.diff([entry("keep.py", "k\n")], False, [])
    assert d.deleted == [] and (repo.tree / "gone.py").is_file()
    d = repo.diff([entry("keep.py", "k\n")], True, [])
    assert sorted(d.deleted) == ["dir/x.py", "gone.py"]
    assert list(repo.manifest()) == ["keep.py"]
    assert (repo.tree / "gone.py").is_file()  # the committed copy stays, and stays indexed, until the commit publishes the deletion
    repo.commit()
    assert not (repo.tree / "gone.py").exists() and not (repo.tree / "dir").exists()  # the emptied directory goes too


def test_explicit_deletes_and_a_rename_leave_no_old_path(repo):
    push(repo, **{"old.py": "def f(): pass\n"})
    d = repo.diff([entry("new.py", "def f(): pass\n")], False, ["old.py"])
    assert d.deleted == ["old.py"] and d.upload == ["new.py"]
    push(repo, **{"new.py": "def f(): pass\n"})
    assert sorted(repo.manifest()) == ["new.py"] and not (repo.tree / "old.py").exists()


def test_a_file_that_goes_missing_on_disk_is_asked_for_again(repo):
    push(repo, **{"a.py": "a\n"})
    repo.commit()
    (repo.tree / "a.py").unlink()
    assert repo.diff([entry("a.py", "a\n")], True, []).upload == ["a.py"]


@pytest.mark.parametrize("path", ["../x.py", "a/../../x.py", "/etc/passwd", "a//b.py", "./a.py", ".git/config", "src/.git/x", "a\\b.py", "", "a/", "x\x00y", "tab\tname.py", "a" * 300 + ".py", "dir/" + "文" * 100 + ".py", "<b>x</b>.py", "pkg/<script>alert(1)</script>.js"])
def test_unsafe_paths_are_refused_everywhere(repo, path):
    d = repo.diff([{"path": path, "sha256": sha("x"), "size": 1}], True, [path])
    assert d.upload == [] and d.deleted == [] and d.rejected and {r["reason"] for r in d.rejected} == {"invalid_path"}
    stored, rejected = repo.store([{"path": path, "sha256": sha("x"), "content": "x"}])
    assert stored == [] and rejected[0]["reason"] == "invalid_path"
    assert not any(p for d in (repo.tree, repo.objects) for p in d.rglob("*") if p.is_file())


def test_a_path_is_stored_in_nfc_form(repo):
    nfd = "café.py"
    stored, _ = push(repo, **{nfd: "x\n"})
    repo.commit()
    assert stored == ["café.py"] and (repo.tree / "café.py").is_file()


def test_the_default_ignore_list_applies_to_files_and_to_their_directories(repo):
    d = repo.diff([entry("node_modules/x/index.js", "x"), entry("src/app.py", "x"), entry("package-lock.json", "x"), entry("img.png", "x"),
                   entry("vendor/x.go", "x")], True, [])
    assert d.upload == ["src/app.py"]
    assert {r["path"]: r["reason"] for r in d.rejected} == {"node_modules/x/index.js": "ignored", "package-lock.json": "ignored", "img.png": "ignored", "vendor/x.go": "ignored"}
    _, rejected = push(repo, **{"node_modules/x/index.js": "x"})
    assert rejected == [{"path": "node_modules/x/index.js", "reason": "ignored"}]


def test_size_hash_and_binary_checks_reject_without_storing(repo, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES", "10")
    r = store.Repo("org1", "user1", KEY, base=repo.dir.parent.parent.parent)
    d = r.diff([{"path": "big.py", "sha256": sha("x" * 11), "size": 11}], True, [])
    assert d.upload == [] and d.rejected == [{"path": "big.py", "reason": "too_large"}]
    stored, rejected = r.store([
        {"path": "big.py", "sha256": sha("y" * 11), "content": "y" * 11},
        {"path": "lie.py", "sha256": sha("one"), "content": "two"},
        {"path": "bin.py", "sha256": sha("a\x00b"), "content": "a\x00b"},
        {"path": "ok.py", "sha256": sha("ok"), "content": "ok"},
    ])
    assert stored == ["ok.py"]
    assert {x["path"]: x["reason"] for x in rejected} == {"big.py": "too_large", "lie.py": "hash_mismatch", "bin.py": "binary"}


def test_the_file_limit_refuses_new_paths_not_changed_ones(repo, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_FILES", "2")
    r = store.Repo("org1", "user1", KEY, base=repo.dir.parent.parent.parent)
    push(r, **{"a.py": "a", "b.py": "b"})
    d = r.diff([entry("a.py", "a2"), entry("c.py", "c")], False, [])
    assert d.upload == ["a.py"] and d.rejected == [{"path": "c.py", "reason": "too_many_files"}]
    _, rejected = push(r, **{"c.py": "c"})
    assert rejected == [{"path": "c.py", "reason": "too_many_files"}]


def test_a_file_and_a_directory_can_swap_places(repo):
    push(repo, **{"a": "file\n"})
    stored, _ = push(repo, **{"a/b.py": "x\n"})  # the file `a` makes way for the directory
    assert stored == ["a/b.py"] and list(repo.manifest()) == ["a/b.py"]
    _, rejected = push(repo, **{"a": "file again\n"})  # a directory with files in it is not overwritten
    assert rejected == [{"path": "a", "reason": "invalid_path"}] and repo.staged_bytes("a/b.py") == b"x\n"
    repo.commit()
    assert (repo.tree / "a" / "b.py").is_file()  # the committed file `a` made way for the directory


def test_a_symlink_in_the_tree_cannot_redirect_a_write(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    repo.objects.mkdir(parents=True, exist_ok=True)
    (repo.objects / sha("x\n")[:2]).symlink_to(outside, target_is_directory=True)  # the folder the bytes would be written into is a link
    _, rejected = push(repo, **{"link/x.py": "x\n"})
    assert rejected == [{"path": "link/x.py", "reason": "invalid_path"}] and not any(outside.iterdir())


def test_a_write_is_all_or_nothing_per_file_and_leaves_no_temporary_in_the_tree(repo):
    push(repo, **{"a.py": "one\n"})
    push(repo, **{"a.py": "two\n"})
    assert repo.staged_bytes("a.py") == b"two\n"
    repo.commit()
    assert {p.name for p in repo.objects.rglob("*") if p.is_file()} == {sha("two\n")}  # published: the committed bytes are kept, the replaced staged bytes are gone
    assert (repo.tree / "a.py").read_text() == "two\n" and [p.name for p in repo.tree.iterdir()] == ["a.py"]


def test_identity_comes_from_org_user_and_key_only(tmp_path):
    a = store.repo_dir("org1", "user1", KEY, base=tmp_path)
    assert a == store.repo_dir("org1", "user1", KEY, base=tmp_path)
    assert len({a, store.repo_dir("org1", "user2", KEY, base=tmp_path), store.repo_dir("org2", "user1", KEY, base=tmp_path),
                store.repo_dir("org1", "user1", "other-key-0002", base=tmp_path)}) == 4
    assert tmp_path in a.parents
    for bad in ("short", "../../etc/passwd-aaaa", "a/b/c/d/e/f/g/h", "x" * 65, "with space aaaa", ""):
        with pytest.raises(store.StoreError):
            store.repo_dir("org1", "user1", bad, base=tmp_path)
    for bad_id in ("..", "a/b", "", "x" * 200):
        with pytest.raises(store.StoreError):
            store.repo_dir(bad_id, "user1", KEY, base=tmp_path)
        with pytest.raises(store.StoreError):
            store.repo_dir("org1", bad_id, KEY, base=tmp_path)


def test_commit_counts_generations_and_keeps_the_name(repo):
    assert repo.commit()["generation"] == 1
    m = repo.commit()
    assert m["generation"] == 2 and m["name"] == "shop" and m["committedAt"] > 0


@pytest.mark.parametrize("path", ["internal/build/gen.go", "cmd/out/main.go", "lib/env/loader.py", "pkg/dist/bundle.py", "src/target/Main.java", "app/coverage/report.py", "mod/x.go",
                                  "build/config/BUILD.gn", "build/util/lastchange.py", "out/README.md", "dist/app.js", "target/Cargo.toml"])
def test_source_folders_that_share_a_build_output_name_are_kept(repo, path):
    # A pushed repository is already what git lists (its .gitignore applied by the client); only the junk git would not know is left out.
    stored, rejected = repo.store([{"path": path, "sha256": sha("x = 1\n"), "content": "x = 1\n"}])
    assert stored == [path] and rejected == []


@pytest.mark.parametrize("path", ["node_modules/a/index.js", "web/node_modules/a/index.js", "__pycache__/x.py", "src/.venv/lib/x.py", "vendor/mod/x.go",
                                  "yarn.lock", "logo.png", "app.min.js"])
def test_the_junk_git_does_not_know_and_dependency_folders_are_still_left_out(repo, path):
    stored, rejected = repo.store([{"path": path, "sha256": sha("x"), "content": "x"}])
    assert stored == [] and rejected[0]["reason"] == "ignored"


def test_a_repository_cannot_hold_more_than_its_total_byte_limit_but_a_changed_file_may_replace_itself(repo, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_TOTAL_BYTES", "10")
    r = store.Repo("org1", "user1", KEY, base=repo.dir.parent.parent.parent)
    assert push(r, **{"a.py": "x" * 6})[0] == ["a.py"]
    stored, rejected = push(r, **{"b.py": "y" * 6})
    assert stored == [] and rejected == [{"path": "b.py", "reason": "too_large"}]
    assert push(r, **{"a.py": "z" * 9})[0] == ["a.py"]  # 9 bytes replacing 6 stays inside 10
    assert r.limits["maxTotalBytes"] == 10


@pytest.mark.parametrize("key", [KEY + "\n", "\n" + KEY, KEY[:7]])
def test_a_key_is_matched_whole_so_a_trailing_newline_is_no_key(key):
    with pytest.raises(store.StoreError):
        store.repo_dir("org1", "user1", key)


def test_a_hash_with_a_trailing_newline_is_not_a_hash(repo):
    d = repo.diff([{"path": "a.py", "sha256": sha("a") + "\n", "size": 1}], False, [])
    assert d.upload == [] and d.rejected == [{"path": "a.py", "reason": "invalid_path"}]


def test_nothing_reaches_the_tree_before_a_commit_and_an_interrupted_upload_leaves_nothing_in_it(repo):
    push(repo, **{"keep.py": "k = 1\n", "half1.py": "h = 1\n", "deep/dir/half3.py": "h = 3\n"})  # an upload that "crashed" before its commit
    assert not any(p.is_file() for p in repo.tree.rglob("*"))  # the sync walks the tree: it sees none of it
    # the client starts over: its manifest, complete, lists only what the repository holds now
    d = repo.diff([entry("keep.py", "k = 1\n")], True, [])
    assert sorted(d.deleted) == ["deep/dir/half3.py", "half1.py"]
    # a link and a stray the manifest never knew (written, but its row was lost) are in the tree: the commit makes the tree what the manifest lists
    (repo.tree / "link").symlink_to("/etc")
    (repo.tree / "stray.py").write_text("s = 1\n")
    repo.commit()
    assert sorted(str(p.relative_to(repo.tree)) for p in repo.tree.rglob("*")) == ["keep.py"]
    assert {p.name for p in repo.objects.rglob("*") if p.is_file()} == {sha("k = 1\n")}  # what is committed keeps its object (the versioned rows read it); what was dropped lost its object


def test_a_replacement_or_deletion_changes_the_committed_tree_only_at_the_commit(repo):
    push(repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n"})
    repo.commit()
    push(repo, **{"a.py": "v = 2\n"})
    repo.diff([], False, ["b.py"])
    assert (repo.tree / "a.py").read_text() == "v = 1\n" and (repo.tree / "b.py").is_file()
    repo.commit()
    assert (repo.tree / "a.py").read_text() == "v = 2\n" and not (repo.tree / "b.py").exists()


def _fail_link_on(monkeypatch, name):  # noqa: ANN202
    """Make linking of the file called ``name`` into a new generation fail, once the others have been linked."""
    real, real_copy = os.link, store.shutil.copy2

    def link(src, dst, *a, **k):  # noqa: ANN202
        if str(dst).endswith("/" + name):
            raise OSError("disk went away")
        return real(src, dst, *a, **k)

    def copy(src, dst, *a, **k):  # noqa: ANN202 - the copy that stands in for a link must fail too
        if str(dst).endswith("/" + name):
            raise OSError("disk went away")
        return real_copy(src, dst, *a, **k)

    real_clone = store._clone_or_copy

    def clone(src, dst):  # noqa: ANN202 - a new inode made by clone or copy instead of a link must fail too
        if str(dst).endswith("/" + name):
            raise OSError("disk went away")
        return real_clone(src, dst)

    monkeypatch.setattr(store, "_clone_or_copy", clone)
    monkeypatch.setattr(store.os, "link", link)
    monkeypatch.setattr(store.shutil, "copy2", copy)

    def restore() -> None:
        monkeypatch.setattr(store.os, "link", real)
        monkeypatch.setattr(store.shutil, "copy2", real_copy)
        monkeypatch.setattr(store, "_clone_or_copy", real_clone)  # the third place the failure was installed

    return restore


def test_a_commit_that_fails_midway_leaves_the_old_generation_serving_and_can_be_repeated(repo, monkeypatch):
    push(repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n"})
    repo.commit()
    old = repo.current_tree()
    push(repo, **{"a.py": "v = 2\n", "c.py": "n = 1\n", "z.md": "# x\n"})
    restore = _fail_link_on(monkeypatch, "z.md")  # the build places paths in order: a.py and c.py are already linked into the new generation when this one fails
    with pytest.raises(OSError):
        repo.commit()
    assert repo.current_tree() == old  # the old generation still serves, untouched
    assert sorted(p.name for p in old.iterdir()) == ["a.py", "b.py"] and (old / "a.py").read_text() == "v = 1\n"
    assert not any(p.name.startswith(".build") for p in repo.generations.iterdir())  # nothing of the failed build is left to be read
    assert repo.staged_bytes("a.py") == b"v = 2\n"  # the staged files wait for the repeat
    restore()
    repo.commit()
    new = repo.current_tree()
    assert new != old and sorted(p.name for p in new.iterdir()) == ["a.py", "b.py", "c.py", "z.md"] and (new / "a.py").read_text() == "v = 2\n"


def test_a_retried_commit_after_a_failed_move_still_asks_for_a_graph_build(repo, monkeypatch):
    import types

    ticks = iter(range(2_000_000_000, 3_000_000_000, 5))  # a clock that moves a whole few seconds between any two readings
    monkeypatch.setattr(store, "time", types.SimpleNamespace(time=lambda: next(ticks)))
    push(repo, **{"a.py": "v = 1\n", "README.md": "# one\n"})
    repo.commit()
    before = repo.meta()["codeChangedAt"]
    repo.diff([], False, ["a.py"])  # a deleted code file...
    push(repo, **{"README.md": "# two\n"})  # ...and a replaced document
    restore = _fail_link_on(monkeypatch, "README.md")
    with pytest.raises(OSError):
        repo.commit()
    assert repo.meta()["codeChangedAt"] == before  # nothing was published
    restore()
    meta = repo.commit()  # the repeat moves only the document, and must still know the code changed
    assert meta["codeChangedAt"] == meta["committedAt"] > before and meta["pendingCodeChange"] is False


def test_a_commit_whose_metadata_write_fails_after_the_switch_still_asks_for_a_graph_build_when_repeated(repo, monkeypatch):
    push(repo, **{"a.py": "v = 1\n"})
    real = store.Repo._mark_committed
    calls = []

    def mark(self, *a, **k):  # noqa: ANN202
        if not calls:
            calls.append(1)
            raise OSError("no space")  # the generation has been switched; the transaction that records it is what fails
        return real(self, *a, **k)

    monkeypatch.setattr(store.Repo, "_mark_committed", mark)
    with pytest.raises(OSError):
        repo.commit()
    assert repo.meta()["pendingCodeChange"] == repo.current_tree().name and not repo.meta().get("codeChangedAt")  # switched, not finished
    meta = repo.commit()
    assert meta["codeChangedAt"] == meta["committedAt"] and meta["pendingCodeChange"] is False


def test_a_generation_that_a_sync_is_reading_is_kept_and_the_others_go(repo):
    push(repo, **{"a.py": "v = 1\n"})
    repo.commit()
    pinned, release = repo.pin()  # a sync starts reading this generation
    push(repo, **{"a.py": "v = 2\n"})
    repo.commit()
    push(repo, **{"a.py": "v = 3\n"})
    commit_and_retire(repo)
    names = sorted(p.name for p in repo.generations.iterdir())
    assert pinned.name in names and (pinned / "a.py").read_text() == "v = 1\n"  # still readable after two newer commits
    assert names == [pinned.name, repo.current_tree().name] or len(names) == 2
    release()
    push(repo, **{"a.py": "v = 4\n"})
    commit_and_retire(repo)
    assert [p.name for p in repo.generations.iterdir()] == [repo.current_tree().name]


def test_a_mark_left_by_a_sync_that_died_does_not_keep_a_generation(repo, monkeypatch):
    push(repo, **{"a.py": "v = 1\n"})
    repo.commit()
    pinned, _ = repo.pin()  # never released
    mark = next((repo.dir / "readers").iterdir())
    old = time.time() - store.READER_TTL_SECONDS - 10
    os.utime(mark, (old, old))
    push(repo, **{"a.py": "v = 2\n"})
    commit_and_retire(repo)
    assert not pinned.exists() and not mark.exists()


def test_the_pointer_cannot_lead_out_of_the_generations_folder(repo, tmp_path):
    push(repo, **{"a.py": "v = 1\n"})
    repo.commit()
    for text in ("../../x", "g000001/../../x", "/etc", "", "gabc"):
        (repo.dir / "current").write_text(text)
        with pytest.raises(store.StoreError):
            repo.current_tree()
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo.generations / "g000099").symlink_to(outside, target_is_directory=True)  # a link planted in place of a generation
    (repo.dir / "current").write_text("g000099")
    with pytest.raises(store.StoreError):
        repo.current_tree()


def test_a_commit_that_changes_code_asks_for_a_graph_build_and_one_that_does_not_does_not(repo):
    push(repo, **{"a.py": "a\n"})
    assert not repo.meta().get("codeChangedAt")  # staged, not published
    first = repo.commit()["codeChangedAt"]
    push(repo, **{"README.md": "# x\n"})
    assert repo.commit()["codeChangedAt"] == first  # only a document changed


def test_a_user_cannot_hold_more_than_the_byte_limit_across_repositories(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_USER_BYTES", "10")
    first = store.Repo("org1", "user1", KEY, base=tmp_path)
    second = store.Repo("org1", "user1", "other-key-0002", base=tmp_path)
    third = store.Repo("org1", "user2", KEY, base=tmp_path)
    for r in (first, second, third):
        r.save_meta(name="x")
    assert push(first, **{"a.py": "x" * 6})[0] == ["a.py"]
    stored, rejected = push(second, **{"b.py": "y" * 6})
    assert stored == [] and rejected == [{"path": "b.py", "reason": "user_quota"}]
    assert push(first, **{"a.py": "z" * 9})[0] == ["a.py"]  # replacing its own file stays inside the limit
    assert push(third, **{"c.py": "w" * 9})[0] == ["c.py"]  # another user has a quota of their own
    assert first.user_bytes() == 9 and third.user_bytes() == 9
    assert first.limits["maxUserBytes"] == 10 and first.limits["maxReposPerUser"] == 20


def test_the_repository_count_per_user_is_what_the_user_directory_holds(tmp_path):
    a, b = store.Repo("org1", "user1", KEY, base=tmp_path), store.Repo("org1", "user1", "other-key-0002", base=tmp_path)
    assert a.user_repos() == 0
    a.save_meta(name="a")
    b.save_meta(name="b")
    assert a.user_repos() == 2 and store.Repo("org1", "user2", KEY, base=tmp_path).user_repos() == 0


def test_a_removal_that_fails_is_logged_and_raised_not_ignored(repo, monkeypatch, caplog):
    monkeypatch.setattr(store.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    with caplog.at_level("ERROR"), pytest.raises(store.StoreError) as exc:
        repo.destroy()
    assert exc.value.reason == "remove_failed" and "local_repo.remove_failed" in caplog.text


def test_a_repository_that_is_already_gone_is_a_removal_that_succeeded(repo):
    repo.destroy()
    repo.destroy()
    assert not repo.dir.exists()


@pytest.mark.parametrize("path", ["a‮b.py", "a‪b.py", "pkg/⁦x⁩.py", "x‎.py", "x‏y.py", "z​w.py", "﻿bom.py"])
def test_names_with_bidi_and_other_format_characters_are_refused(repo, path):
    d = repo.diff([{"path": path, "sha256": sha("x"), "size": 1}], False, [])
    assert d.upload == [] and d.rejected == [{"path": path, "reason": "invalid_path"}]
    assert repo.store([{"path": path, "sha256": sha("x"), "content": "x"}])[1][0]["reason"] == "invalid_path"


def test_concurrent_uploads_into_two_repositories_cannot_both_spend_the_last_of_the_user_quota(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_USER_BYTES", "10")
    first = store.Repo("org1", "user1", KEY, base=tmp_path)
    second = store.Repo("org1", "user1", "other-key-0002", base=tmp_path)
    for r in (first, second):
        r.save_meta(name="x")
    real_write = store.Repo._put_object
    inside, release, second_waits = threading.Event(), threading.Event(), threading.Event()

    def held_write(self, *a, **k):  # noqa: ANN202 - the first upload has read the quota and is held before it lands
        if self is first:
            inside.set()
            assert release.wait(30)
        return real_write(self, *a, **k)

    class Watched:  # the user's lock of the second repository, told to say when the second upload comes to take it
        def __init__(self, inner) -> None:
            self.inner = inner

        def __enter__(self):  # noqa: ANN204
            second_waits.set()
            return self.inner.__enter__()

        def __exit__(self, *exc):  # noqa: ANN204
            return self.inner.__exit__(*exc)

    second._user_lock = Watched(second._user_lock)  # the same lock as the first repository's (one per user)
    monkeypatch.setattr(store.Repo, "_put_object", held_write)
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(push, first, **{"a.py": "x" * 6})
        assert inside.wait(30)
        two = pool.submit(push, second, **{"b.py": "x" * 6})
        assert second_waits.wait(30)  # only now is the first let go: the second can have read the quota only after it
        release.set()
        results = [one.result(30), two.result(30)]
    assert sorted(len(stored) for stored, _ in results) == [0, 1]
    assert first.user_bytes() == 6


@pytest.mark.parametrize("name", ["files.json", "repo.json"])
def test_an_unreadable_state_file_is_an_error_not_an_empty_repository(repo, name):
    push(repo, **{"a.py": "a\n", "b.py": "b\n"})
    repo.commit()
    (repo.dir / name).write_text("{not json")
    with pytest.raises(store.StoreError) as exc:
        {"files.json": repo.manifest, "repo.json": repo.meta}[name]()
    assert exc.value.reason == "state_unreadable"
    # nothing is replaced or swept on top of the damaged file
    if name == "files.json":
        with pytest.raises(store.StoreError):
            push(repo, **{"c.py": "c\n"})
        with pytest.raises(store.StoreError):
            repo.commit()
        assert (repo.dir / name).read_text() == "{not json"
        assert sorted(p.name for p in repo.tree.iterdir()) == ["a.py", "b.py"]


def test_a_state_file_that_does_not_exist_yet_is_an_empty_one(tmp_path):
    fresh = store.Repo("org1", "user1", KEY, base=tmp_path)
    assert fresh.manifest() == {} and fresh.meta() == {}


def test_a_delayed_delete_leaves_a_repository_that_was_registered_again_under_the_same_key(repo):
    repo.save_meta(connectorId="new-connector")  # the key now belongs to a connector made after the old one was deleted
    assert repo.destroy("old-connector") is False and repo.exists()
    assert repo.destroy("new-connector") is True and not repo.dir.exists()


def _clock(monkeypatch) -> None:
    import types

    ticks = iter(range(2_000_000_000, 3_000_000_000, 5))
    monkeypatch.setattr(store, "time", types.SimpleNamespace(time=lambda: next(ticks)))


def test_staging_a_code_file_and_dropping_it_before_the_commit_changes_nothing(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n"})
    first = repo.commit()["codeChangedAt"]
    push(repo, **{"b.py": "b = 1\n"})  # staged...
    repo.diff([entry("a.py", "a = 1\n")], True, [])  # ...and the client's next manifest does not list it
    assert repo.commit()["codeChangedAt"] == first  # the published code is what it was: no build is owed, so none is waited for
    assert sorted(p.name for p in repo.current_tree().iterdir()) == ["a.py"]


def test_sending_the_bytes_that_are_already_published_changes_nothing_but_other_bytes_do(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n"})
    first = repo.commit()["codeChangedAt"]
    repo.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])  # staged again with identical bytes (a client that re-sent the file)
    assert repo.commit()["codeChangedAt"] == first
    push(repo, **{"a.py": "a = 2\n"})
    assert repo.commit()["codeChangedAt"] > first


def test_a_code_file_removed_by_the_manifest_changes_the_code_even_with_no_other_note_of_it(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n", "README.md": "# x\n"})
    first = repo.commit()["codeChangedAt"]
    repo.diff([entry("README.md", "# x\n")], True, [])  # a.py is gone from the manifest; nothing else was written about it
    assert repo.commit()["codeChangedAt"] > first
    assert not (repo.current_tree() / "a.py").exists()


def test_a_commit_that_changes_only_documents_leaves_code_changed_at_alone_and_a_stale_pending_mark_is_ignored(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n"})
    first = repo.commit()["codeChangedAt"]
    repo.save_meta(pendingCodeChange="g000099")  # left by an attempt whose generation never became current
    push(repo, **{"README.md": "# x\n"})
    meta = repo.commit()
    assert meta["codeChangedAt"] == first and meta["pendingCodeChange"] is False


@pytest.mark.parametrize("rel, text", [
    ("web/node_modules/app.js", "var a = 1;\n"),
    ("app.min.js", "var a=1;\n"),
    ("third_party/lib.py", "def f():\n    return 1\n"),
    ("sdk/files.py", "# @generated by the SDK generator\nclass Files:\n    pass\n"),
])
def test_a_change_to_a_file_the_sync_leaves_out_does_not_move_code_changed_at(repo, monkeypatch, rel, text):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n"})
    first = repo.commit()["codeChangedAt"]
    push(repo, **{rel: text})
    assert repo.commit()["codeChangedAt"] == first  # no code record changes, so no graph build would be requested
    push(repo, **{rel: text + "# more\n"})  # changed bytes of such a file: still nothing
    assert repo.commit()["codeChangedAt"] == first
    repo.diff([entry("a.py", "a = 1\n")], True, [])  # and removing it
    assert repo.commit()["codeChangedAt"] == first


def test_a_real_code_file_moves_code_changed_at_and_so_does_one_that_stops_or_starts_being_code(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"a.py": "a = 1\n"})
    first = repo.commit()["codeChangedAt"]
    push(repo, **{"b.py": "b = 1\n"})
    second = repo.commit()["codeChangedAt"]
    assert second > first
    push(repo, **{"b.py": "# @generated by a tool\nb = 1\n"})  # was a code record, now left out: its record goes
    third = repo.commit()["codeChangedAt"]
    assert third > second
    push(repo, **{"b.py": "b = 2\n"})  # and back
    assert repo.commit()["codeChangedAt"] > third


def test_a_diff_resolves_the_current_generation_once_not_once_per_entry(repo, monkeypatch):
    files = {f"src/f{i}.py": f"x = {i}\n" for i in range(50)}
    push(repo, **files)
    repo.commit()
    calls = []
    real = store.Repo.current_tree
    monkeypatch.setattr(store.Repo, "current_tree", lambda self: calls.append(1) or real(self))
    d = repo.diff([entry(p, t) for p, t in files.items()], False, [])
    assert d.unchanged == 50 and d.upload == []
    assert len(calls) <= 1  # was one pointer read, resolve() and two stats per unchanged entry


# --- the manifest diff: removals are written before the staged bytes go, and a page can stop at a deadline and be sent again ---------------

def _agree(repo) -> None:
    """Every manifest row has the bytes it names, in staging (staged rows) or in the current generation (committed rows)."""
    tree = repo.current_tree()
    with repo._db().read() as conn:
        rows = conn.execute("SELECT path, sha, state FROM files").fetchall()
    for path, sha_, state in rows:
        if state == 1:
            ok = repo.staged_bytes(path) is not None and hashlib.sha256(repo.staged_bytes(path)).hexdigest() == sha_
        else:
            ok = tree is not None and (tree / path).is_file() and hashlib.sha256((tree / path).read_bytes()).hexdigest() == sha_
        assert ok or state == 2, f"{path}: the manifest names bytes that are nowhere"


def test_a_failed_manifest_write_during_a_removal_leaves_the_staged_bytes_the_manifest_names(repo, monkeypatch):
    push(repo, **{"a.py": "v1\n"})
    repo.commit()
    repo.store([{"path": "a.py", "sha256": sha("v2\n"), "content": "v2\n"}])  # staged v2, committed v1

    def boom(conn, files, size) -> NoReturn:
        raise OSError("disk full")

    monkeypatch.setattr(store.ManifestDB, "bump", staticmethod(boom))
    with pytest.raises(OSError):
        repo.diff([], False, ["a.py"])
    monkeypatch.undo()
    assert repo.manifest()["a.py"][0] == sha("v2\n") and repo.staged_bytes("a.py") == b"v2\n"  # the row and its bytes are still there
    _agree(repo)


@pytest.mark.parametrize("stop_after", range(0, 7))
def test_a_page_stopped_at_the_deadline_is_resent_and_ends_with_manifest_and_bytes_in_agreement(repo, monkeypatch, stop_after):
    monkeypatch.setattr(store, "_DEADLINE_EVERY", 1)
    names = [f"d/f{i}.py" for i in range(6)]
    gone = names[5]
    push(repo, **dict.fromkeys(names, "v1\n"))
    repo.commit()
    repo.store([{"path": names[2], "sha256": sha("v2\n"), "content": "v2\n"}])  # an uncommitted change
    page = [entry(n, "v2\n" if n == names[2] else "v1\n") for n in names if n != gone]  # the deleted file is not in the page
    calls = iter(range(10**6))
    monkeypatch.setattr(store.time, "monotonic", lambda: 100.0 if next(calls) >= stop_after else 0.0)
    d = repo.diff(page, False, [gone], deadline=50.0)
    monkeypatch.undo()
    _agree(repo)
    assert 0 <= d.processed <= 5
    rest = repo.diff(page[d.processed:], False, [gone][d.deleted_processed:])  # the client sends what was not judged, and the deletions not applied
    assert rest.processed == len(page) - d.processed
    assert gone not in repo.manifest()  # the deletion was applied by one page or the other
    judged = d.unchanged + rest.unchanged + len(d.upload) + len(rest.upload) + len(d.rejected) + len(rest.rejected)
    assert judged == 5 or (d.deleted_processed == 0 and d.processed == 0)  # a stop inside the deletions judged no entry yet
    _agree(repo)


def test_a_page_that_is_complete_is_never_cut_short(repo, monkeypatch):
    monkeypatch.setattr(store, "_DEADLINE_EVERY", 1)
    push(repo, **{"a.py": "x\n", "b.py": "y\n"})
    repo.commit()
    monkeypatch.setattr(store.time, "monotonic", lambda: 100.0)
    d = repo.diff([entry("a.py", "x\n")], True, [], deadline=1.0)
    assert d.processed == 1 and d.deleted == ["b.py"]


def test_a_diff_without_a_deadline_judges_the_whole_page(repo):
    push(repo, **{"a.py": "x\n"})
    repo.commit()
    d = repo.diff([entry("a.py", "x\n"), entry("n.py", "z\n")], False, [])
    assert d.processed == 2 and d.deleted_processed == 0 and d.upload == ["n.py"]


def test_an_object_that_a_generation_path_already_holds_is_copied_not_linked_again(repo, tmp_path):
    obj = tmp_path / "obj"
    obj.write_text("same\n")
    first, second, third = tmp_path / "first", tmp_path / "second", tmp_path / "third"
    repo._place(obj, first, own_inode=True)  # nothing holds the object yet: linked
    assert first.stat().st_ino == obj.stat().st_ino
    repo._place(obj, second, own_inode=True)  # now a generation path holds it: a new inode
    repo._place(obj, third, own_inode=True)
    assert len({p.stat().st_ino for p in (obj, second, third)}) == 3 and second.read_text() == third.read_text() == "same\n"
    assert obj.stat().st_nlink == 2  # the object and the first path, however many paths use the content


def test_a_commit_that_only_marks_code_in_gitattributes_is_a_code_change(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"gen/api.py": "def call(x):\n    return x\n", "src/app.py": "x = 1\n"})
    before = repo.commit()["codeChangedAt"]
    push(repo, **{".gitattributes": "gen/** linguist-generated\n"})  # gen/api.py stops being a code record without a byte of it changing
    meta = repo.commit()
    assert meta["codeChangedAt"] == meta["committedAt"] > before


def test_a_commit_that_only_marks_markdown_in_gitattributes_is_not_a_code_change(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"docs/inventory.md": "# inventory\n", "src/app.py": "x = 1\n"})
    before = repo.commit()["codeChangedAt"]
    push(repo, **{".gitattributes": "docs/** linguist-generated\n"})
    assert repo.commit()["codeChangedAt"] == before  # no code record moves: a build owed here would never come


def test_editing_a_marked_code_file_is_not_a_code_change(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{".gitattributes": "gen/** linguist-generated\n", "gen/api.py": "def call(x):\n    return x\n", "src/app.py": "x = 1\n"})
    before = repo.commit()["codeChangedAt"]
    push(repo, **{"gen/api.py": "def call(x):\n    return x + 1\n"})  # the sync gives it no record, so no build would ever be asked for
    assert repo.commit()["codeChangedAt"] == before


def test_a_commit_that_keeps_the_rules_does_not_judge_the_files_it_carries_over_again(repo, monkeypatch):
    from app.modules.parsers.code_parser.gitattributes import LinguistExclusions

    _clock(monkeypatch)
    push(repo, **{".gitattributes": "gen/** linguist-generated\n", "gen/api.py": "def f():\n    return 1\n", "a.py": "a = 1\n", "b.py": "b = 1\n"})
    repo.commit()
    asked: list[str] = []
    real = LinguistExclusions.excludes
    monkeypatch.setattr(LinguistExclusions, "excludes", lambda self, rel: asked.append(rel) or real(self, rel))
    push(repo, **{"a.py": "a = 2\n"})
    assert repo.commit()["codeChangedAt"]
    assert set(asked) == {"a.py"}  # the staged file only: under the same rules every carried file is what it was


def test_a_commit_that_removes_the_gitattributes_brings_marked_code_back_as_a_change(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{".gitattributes": "gen/** linguist-generated\n", "gen/api.py": "def call(x):\n    return x\n", "src/app.py": "x = 1\n"})
    before = repo.commit()["codeChangedAt"]
    repo.diff([], False, [".gitattributes"])
    meta = repo.commit()
    assert meta["codeChangedAt"] == meta["committedAt"] > before


def test_unsetting_a_mark_on_code_the_path_rule_leaves_out_is_a_code_change(repo, monkeypatch):
    _clock(monkeypatch)
    push(repo, **{"third_party/lib.py": "def helper():\n    return 1\n", "src/app.py": "x = 1\n"})
    before = repo.commit()["codeChangedAt"]
    push(repo, **{".gitattributes": "third_party/** -linguist-vendored\n"})  # the repository says it is source
    meta = repo.commit()
    assert meta["codeChangedAt"] == meta["committedAt"] > before


def test_a_batch_of_the_same_user_waits_for_the_user_lock_another_process_holds_and_other_users_do_not(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    mine = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    mine.save_meta(name="x")
    other_user = store.Repo("org1", "user2", "repo-key-0001", base=tmp_path)
    other_user.save_meta(name="y")
    fd = os.open(mine.dir.parent.parent / f".{mine.dir.parent.name}.quota.lock", os.O_RDWR | os.O_CREAT, 0o600)  # what another process's batch of this user holds
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(store.StoreError) as exc:
            push(mine, **{"a.py": "a = 1\n"})
        assert exc.value.reason == "repository_busy"
        assert push(other_user, **{"a.py": "a = 1\n"})[0] == ["a.py"]
    finally:
        os.close(fd)
    assert push(mine, **{"a.py": "a = 1\n"})[0] == ["a.py"]  # released: the batch goes through


def test_a_downgrade_export_is_refused_while_a_deletion_is_not_committed(repo):
    push(repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    repo.commit()
    repo.diff([{"path": "b.py", "sha256": sha("b = 1\n"), "size": 6}], True, [])  # a.py is gone from the rows; the tree still serves it
    with pytest.raises(store.StoreError) as exc:
        repo.export_for_downgrade()
    assert exc.value.reason == "unpublished_deletions"
    repo.commit()
    assert repo.export_for_downgrade()["exported"] == 1


def test_a_repository_made_on_this_release_has_the_guard_the_older_release_refuses_at(tmp_path, monkeypatch):
    from tests.support.old_release import store as old

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    assert (repo.dir / "files.json").read_bytes().strip() == store.TOMBSTONE
    with pytest.raises(old.StoreError):  # a missing manifest would read as an empty repository and its commit would publish nothing
        old.Repo("org1", "user1", "repo-key-0001", base=tmp_path).commit()
    assert (repo.current_tree() / "a.py").exists()


def test_a_repo_json_that_is_not_an_object_is_skipped_by_the_janitor_pass(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repos = []
    for key in ("repo-key-0001", "repo-key-0002"):
        r = store.Repo("org1", "user1", key, base=tmp_path)
        r.save_meta(name=key)
        push(r, **{"a.py": "a\n"})
        repos.append(r)
    sorted(repos, key=lambda r: str(r.dir))[0].dir.joinpath("repo.json").write_text("[]")
    totals = store.janitor_all(tmp_path)
    assert totals["repositories"] == 1


def test_a_user_repository_whose_manifest_cannot_be_read_does_not_stop_pushes_to_the_others(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    good = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    bad = store.Repo("org1", "user1", "repo-key-0002", base=tmp_path)
    for r in (good, bad):
        r.save_meta(name="x")
        push(r, **{"a.py": "a = 1\n"})
    (bad.dir / "manifest.db").write_bytes(b"this is not a database" * 500)
    for suffix in ("-wal", "-shm"):
        (bad.dir / f"manifest.db{suffix}").unlink(missing_ok=True)
    assert push(good, **{"b.py": "b = 1\n"})[0] == ["b.py"]  # the damaged one is that repository's own problem
    with pytest.raises(store.StoreError) as exc:
        push(bad, **{"b.py": "b = 1\n"})  # refused in its own push, as the refusal the routes answer
    assert exc.value.reason == "state_unreadable"
    with pytest.raises(store.StoreError):
        bad.commit_status()


def test_removing_a_users_folder_takes_the_quota_lock_first(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    repo = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    fd = os.open(repo.dir.parent.parent / f".{repo.dir.parent.name}.quota.lock", os.O_RDWR | os.O_CREAT, 0o600)  # a batch of another process is in the middle of a push
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(store.StoreError) as exc:
            store.remove_user_dir("org1", "user1", base=tmp_path)
        assert exc.value.reason == "repository_busy" and repo.dir.exists()  # the lock is not deleted from under its holder
    finally:
        os.close(fd)
    assert store.remove_user_dir("org1", "user1", base=tmp_path) is True and not repo.dir.exists()


def test_the_legacy_import_reads_a_committed_file_in_chunks_and_not_at_all_when_the_size_differs(tmp_path, monkeypatch):
    """The import hashes the committed copies under the repository lock, once per repository: it streams, and a size that differs is decided from
    the file's size alone."""
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (3 * 1024 * 1024))
    reads: list[int] = []
    real_open = type(big).open

    def spying_open(self, *a, **k):  # noqa: ANN202
        fh = real_open(self, *a, **k)
        real_read = fh.read

        def read(n=-1):  # noqa: ANN202
            reads.append(n)
            return real_read(n)

        return type("Spy", (), {"read": staticmethod(read), "__enter__": lambda s_: s_, "__exit__": lambda s_, *x: fh.close()})()

    monkeypatch.setattr(type(big), "open", spying_open)
    digest = hashlib.sha256(big.read_bytes() if False else b"x" * (3 * 1024 * 1024)).hexdigest()
    assert store.Repo._is_committed_copy(big, digest, big.stat().st_size) is True
    assert reads and max(reads) <= 1 << 20  # never the whole file in memory
    reads.clear()
    assert store.Repo._is_committed_copy(big, digest, big.stat().st_size + 1) is False
    assert reads == []  # a different size is not read


def test_the_pending_bytes_of_a_decomposed_file_name_are_counted_under_its_normalized_path(repo):
    name = "cafe\u0301.py"  # as a client on another file system may spell it
    text = "x = 1\n" * 20
    d = repo.diff([{"path": name, "sha256": sha(text), "size": len(text)}], False, [])
    assert d.upload == ["caf\u00e9.py"]
    with repo._db().read() as conn:
        assert int(store.ManifestDB.get_meta(conn, "pending_upload_bytes", "0")) == len(text)


def test_the_store_summary_follows_a_diff_that_removes_staged_bytes(repo, tmp_path):
    from app.connectors.sources.local_repo import budget

    push(repo, **{"a.py": "a" * 3000, "b.py": "b" * 3000})
    name = str(repo.dir.relative_to(tmp_path))
    assert budget.read_summary(tmp_path, store._physical_of)[name] == 2 * 4096
    repo.diff([], False, ["a.py"])  # the staged object of a.py is named by no other row: it goes
    assert budget.read_summary(tmp_path, store._physical_of)[name] == 4096  # and the summary does not keep saying it is held


def test_the_downgrade_export_is_made_durable_before_it_is_reported(repo, monkeypatch):
    push(repo, **{"a.py": "a\n"})
    repo.commit()
    synced: list[str] = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append("file"), real_fsync(fd))[1])
    real_folders = store._sync_folders
    monkeypatch.setattr(store, "_sync_folders", lambda folders: (synced.append("folder"), real_folders(folders))[1])
    assert repo.export_for_downgrade()["exported"] == 1
    assert synced[-2:] == ["file", "folder"] or ("file" in synced and "folder" in synced[synced.index("file"):])  # the bytes, then the name


def test_a_batch_that_waited_for_a_purge_of_the_users_folder_does_not_make_the_repository_again(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    user_dir = repo.dir.parent

    ctx = store._user_flock(user_dir)
    ctx.__enter__()  # a purge (another process) holds the quota lock
    results: list[BaseException | None] = []

    def batch() -> None:
        try:
            push(repo, **{"b.py": "b = 1\n"})
            results.append(None)
        except BaseException as exc:
            results.append(exc)

    t = threading.Thread(target=batch)
    t.start()
    import shutil
    shutil.rmtree(user_dir)  # the purge removes the folder while the batch waits
    ctx.__exit__(None, None, None)
    t.join(30)
    assert isinstance(results[0], FileNotFoundError)
    assert not repo.dir.exists()  # no manifest or objects folder made again


def test_a_sibling_legacy_manifest_with_a_malformed_entry_does_not_block_the_others(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    good = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    sib = store.Repo("org1", "user1", "repo-key-0002", base=tmp_path)
    for r in (good, sib):
        r.save_meta(name="x")
    (sib.dir / "files.json").write_text('{"a.py": {}}')
    assert push(good, **{"b.py": "b = 1\n"})[0] == ["b.py"]


def test_a_diff_whose_object_cleanup_fails_still_returns_the_deletion(repo, monkeypatch):
    import errno
    from pathlib import Path

    push(repo, **{"a.py": "a = 1\n"})
    obj = repo._object(sha("a = 1\n"))
    real = Path.unlink

    def refuse(self, *a, **k):  # noqa: ANN202
        if self == obj:
            raise OSError(errno.EACCES, "Permission denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    d = repo.diff([], False, ["a.py"])
    assert d.deleted == ["a.py"] and d.deleted_processed == 1 and "a.py" not in repo.manifest()


def test_a_purge_of_a_users_folder_takes_its_repositories_out_of_the_volume_summary(tmp_path, monkeypatch):
    from app.connectors.sources.local_repo import budget

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    mine = store.Repo("org1", "user1", "repo-key-0001", base=tmp_path)
    other = store.Repo("org1", "user2", "repo-key-0001", base=tmp_path)
    for r in (mine, other):
        r.save_meta(name="x")
        push(r, **{"a.py": "a" * 3000})
    assert len(budget.read_summary(tmp_path, store._physical_of)) == 2
    assert store.remove_user_dir("org1", "user1", base=tmp_path) is True
    assert list(budget.read_summary(tmp_path, store._physical_of)) == [str(other.dir.relative_to(tmp_path))]


def test_a_retired_generation_is_never_seen_half_removed(repo, monkeypatch):
    push(repo, **{"a.py": "a\n", "d/b.py": "b\n"})
    repo.commit()
    old = repo.current_tree()
    seen: list[bool] = []
    real = shutil.rmtree

    def watching(path, *a, **k):  # noqa: ANN202
        if str(path).startswith(str(old.parent / ".gone-")) and os.path.exists(path):
            seen.append(old.exists())  # by the time its files go, its name does not exist
        return real(path, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", watching)
    for i in range(store.MAX_RETAINED_GENERATIONS + 1):
        push(repo, **{f"n{i}.py": f"n = {i}\n"})
        commit_and_retire(repo)
    assert not old.exists() and seen and not any(seen)


def test_a_cleanup_that_fails_after_an_upload_or_a_diff_committed_does_not_lose_their_results(tmp_path, monkeypatch):
    import sqlite3

    repo = store.Repo("org1", "u1", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="shop")
    repo.store([{"path": "a.py", "sha256": hashlib.sha256(b"a = 1\n").hexdigest(), "content": "a = 1\n"}])
    real, calls = store.Repo._process_candidates, []

    def process(self, db, **kw):  # noqa: ANN202
        calls.append(1)
        if len(calls) % 2 == 0:  # the second call of a batch is the one after its rows committed (the first makes room before it is admitted)
            raise sqlite3.OperationalError("database or disk is full")
        return real(self, db, **kw)

    monkeypatch.setattr(store.Repo, "_process_candidates", process)
    stored, rejected = repo.store([{"path": "a.py", "sha256": hashlib.sha256(b"a = 2\n").hexdigest(), "content": "a = 2\n"}])
    assert stored == ["a.py"] and rejected == []  # committed, and reported as committed
    calls.clear()
    calls.append(1)  # the diff's cleanup is its only call
    repo.diff([], True, ["a.py"])
    assert repo.manifest() == {}  # the removal happened and its result was returned, not a 507 that says nothing changed


def test_failures_the_store_handles_log_no_driver_text_path_or_org_and_user_id(tmp_path, monkeypatch, caplog):
    import sqlite3

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-secret-id", "user-secret-id", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    boom = sqlite3.OperationalError("SELECT secret-query FROM files: disk I/O error at /org-secret-id/user-secret-id")
    real = store.Repo._process_candidates

    def process(self, db, **kw):  # noqa: ANN202
        if sys._getframe(1).f_code.co_name in ("_remove_candidates", "janitor"):  # after the rows were committed: best effort
            raise boom
        return real(self, db, **kw)

    monkeypatch.setattr(store.Repo, "_process_candidates", process)
    monkeypatch.setattr(store.budget, "set_repo_bytes", lambda *a, **k: (_ for _ in ()).throw(boom))
    monkeypatch.setattr(store.budget, "rebuild_summary", lambda *a, **k: (_ for _ in ()).throw(boom))
    with caplog.at_level("DEBUG"):
        push(repo, **{"a.py": "a = 2\n"})  # a cleanup and a summary update fail after the rows are committed
        repo.diff([], True, ["a.py"])
        store.janitor_all(tmp_path, revalidate=True)  # the revalidation fails
    assert caplog.records, "the failures were not logged at all"
    for text in (caplog.text, *(str(r.exc_text) for r in caplog.records)):
        assert "secret-query" not in text and "org-secret-id" not in text and "user-secret-id" not in text, text


def test_a_failed_removal_logs_no_path_driver_text_or_org_and_user_id(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    from app.connectors.sources.local_repo import cleanup

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-secret-id", "user-secret-id", "repo-key-0001", base=tmp_path)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    repo.commit()
    text = f"[Errno 5] Input/output error: '{repo.dir}' (secret-query)"
    failure = OSError(text)

    def refuse(*a, **k):  # noqa: ANN202
        raise failure

    with caplog.at_level("DEBUG"):
        monkeypatch.setattr(store.shutil, "rmtree", refuse)
        push(repo, **{"a.py": "a = 2\n"})
        repo.commit()  # the old generation cannot be removed: logged, not raised
        with pytest.raises(store.StoreError):
            repo.destroy()  # the folder cannot be removed
        config = SimpleNamespace(get_config=AsyncMock(return_value={"sync": {store.REPO_KEY: "repo-key-0001"}}))
        asyncio.run(cleanup.remove_mirror(config, logging.getLogger("cleanup-test"), "org-secret-id", "user-secret-id", "c1"))  # logged, not raised
    assert any("local_repo" in r.getMessage() for r in caplog.records)
    for t in (caplog.text, *(str(r.exc_text) for r in caplog.records)):
        assert "secret-query" not in t and "org-secret-id" not in t and "user-secret-id" not in t, t
