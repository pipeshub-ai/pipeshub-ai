"""The manifest database, its migration from ``files.json``, and what an older release does with a migrated directory.

The older release is a frozen copy (tests/support/old_release), not today's code: a downgrade must fail closed, never publish an empty tree, and
a re-upgrade must take in what the older release pushed meanwhile, classifying each entry by where its bytes are.
"""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from tests.support.ast_pin import ast_digest
from tests.support.old_release import store as old

KEY = "repo-key-0001"
SUPPORT = Path(__file__).resolve().parents[5] / "tests" / "support" / "old_release"
PINNED = {
    "store.py": "626119989d4560292a4f8e10bd85363d2039728d81a92173f867b5ca680c132c",
    "scan.py": "06de3bfb0b1d2837245d20bbeed4e2f636c1e7075927b5263585ab6340aca15f",
    "code_rule.py": "ac02b63bffeef2e28e4f2aa5091f1b38df678c374ab321b6e399ecbc3e0e7079",
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def put(repo, **files: str):
    return repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    return tmp_path


def legacy_repo(base):
    """A repository as the release before the database leaves it: files.json, staging/<path>, a committed generation."""
    repo = old.Repo("org1", "user1", KEY, base=base)
    repo.save_meta(name="shop")
    return repo


def new_repo(base):
    return store.Repo("org1", "user1", KEY, base=base)


def test_the_fixture_is_the_old_release():
    for name, digest in PINNED.items():
        assert ast_digest(SUPPORT / name) == digest, f"{name} changed: the frozen release must not be edited"


def test_counters_equal_a_recount_after_pushes_replacements_and_removals(base):
    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "a = 1\n", "d/b.py": "b = 1\n", "c.py": "c = 1\n"})
    put(repo, **{"a.py": "a = 22\n"})  # replaced: size changes
    put(repo, **{"d": "now a file\n"})  # a directory with files in it is not overwritten
    repo.diff([], False, ["c.py"])
    put(repo, **{"c.py/x.py": "x\n"})  # a path that was a file becomes a folder: the file goes
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.counters(conn) == manifest_db.ManifestDB.recount(conn)
    assert repo.user_bytes() == sum(v[1] for v in repo.manifest().values())


def test_a_batch_does_not_read_or_write_another_repositorys_rows(base, monkeypatch):
    first, second = new_repo(base), store.Repo("org1", "user1", "other-key-0002", base=base)
    for r in (first, second):
        r.save_meta(name="x")
    put(second, **{f"f{i}.py": f"x = {i}\n" for i in range(50)})
    opened = []
    real = manifest_db.ManifestDB._connect

    def spy(self):
        opened.append(self.path)
        return real(self)

    monkeypatch.setattr(manifest_db.ManifestDB, "_connect", spy)
    put(first, **{"a.py": "a = 1\n"})
    rows_read = [p for p in opened if p == second.dir / "manifest.db"]
    assert len(rows_read) == 1  # the user's byte total reads the other repository's counter, once, and none of its rows


def test_a_legacy_repository_is_taken_in_and_an_older_release_then_fails_closed(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}, {"path": "b.py", "sha256": sha("b = 1\n"), "content": "b = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    assert sorted(repo.manifest()) == ["a.py", "b.py"]
    assert (repo.dir / "files.json.migrated").is_file() and (repo.dir / "manifest.db").is_file()
    # the older release reads the tombstone as an unreadable manifest: it refuses to push or commit, and publishes nothing
    with pytest.raises(old.StoreError) as exc:
        old.Repo("org1", "user1", KEY, base=base).manifest()
    assert exc.value.reason == "state_unreadable"
    before = sorted(p.name for p in repo.current_tree().iterdir())
    with pytest.raises(old.StoreError):
        old.Repo("org1", "user1", KEY, base=base).commit()
    assert sorted(p.name for p in repo.current_tree().iterdir()) == before == ["a.py", "b.py"]
    assert not (repo.dir / "files.json").read_text().startswith("{")


def test_a_same_size_change_the_older_release_had_not_committed_is_staged_not_committed(base):
    """The first migration: v2 of a.py was uploaded under the older release, never committed, and has v1's size."""
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    legacy.store([{"path": "a.py", "sha256": sha("v = 2\n"), "content": "v = 2\n"}])
    repo = new_repo(base)
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.row(conn, "a.py")[3] == manifest_db.STAGED
    assert repo.staged_bytes("a.py") == b"v = 2\n"
    assert (repo.tree / "a.py").read_text() == "v = 1\n"  # still what is served until the commit
    repo.commit()
    assert (repo.current_tree() / "a.py").read_text() == "v = 2\n"


def test_an_entry_whose_bytes_are_nowhere_is_missing_and_the_diff_asks_for_it(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])  # never committed, and its staged file is lost
    (legacy.staging / "a.py").unlink()
    repo = new_repo(base)
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.row(conn, "a.py")[3] == manifest_db.MISSING
    assert repo.diff([{"path": "a.py", "sha256": sha("a = 1\n"), "size": 6}], False, []).upload == ["a.py"]


def test_upgrade_downgrade_push_upgrade_loses_nothing(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    assert list(repo.manifest()) == ["a.py"]  # upgraded
    put(repo, **{"a.py": "v = 2\n"})
    with pytest.raises(store.StoreError) as exc:
        repo.export_for_downgrade()  # a staged row would reach the older release with its bytes where it does not look
    assert exc.value.reason == "staged_rows"
    repo.commit()
    out = repo.export_for_downgrade()  # downgraded: committed rows only, at their committed sha
    assert out == {"exported": 1, "leftOutMissing": []}
    # the older release pushes a same-size change that it has not committed, and a new file, then the operator upgrades again
    legacy2 = old.Repo("org1", "user1", KEY, base=base)
    assert legacy2.manifest()["a.py"][0] == sha("v = 2\n")
    legacy2.store([{"path": "a.py", "sha256": sha("v = 3\n"), "content": "v = 3\n"}, {"path": "n.py", "sha256": sha("n = 1\n"), "content": "n = 1\n"}])
    again = new_repo(base)
    assert sorted(again.manifest()) == ["a.py", "n.py"] and again.manifest()["a.py"][0] == sha("v = 3\n")  # the older release's push was taken in
    again.commit()
    tree = again.current_tree()
    assert (tree / "a.py").read_text() == "v = 3\n" and (tree / "n.py").read_text() == "n = 1\n"


def test_a_manifest_the_older_release_writes_after_a_downgrade_is_imported_even_when_it_equals_an_earlier_import(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    assert repo.manifest()["a.py"][0] == sha("v = 1\n")  # imported once
    put(repo, **{"a.py": "v = 2\n"})
    repo.commit()
    repo.export_for_downgrade()
    legacy2 = old.Repo("org1", "user1", KEY, base=base)
    legacy2.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])  # the older release stages the first import's bytes again
    again = new_repo(base)
    assert again.manifest()["a.py"][0] == sha("v = 1\n")  # not skipped as "already imported", which would leave the database describing v = 2
    assert again.staged_bytes("a.py") == b"v = 1\n"


def test_an_entry_whose_committed_file_has_the_size_but_not_the_hash_is_missing_not_committed(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    legacy.store([{"path": "a.py", "sha256": sha("v = 2\n"), "content": "v = 2\n"}])  # the manifest names v = 2 ...
    (legacy.staging / "a.py").unlink()  # ... and its staged bytes went when a deletion's manifest write failed; the tree serves v = 1
    repo = new_repo(base)
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.row(conn, "a.py")[3] == manifest_db.MISSING
    assert repo.diff([{"path": "a.py", "sha256": sha("v = 2\n"), "size": 6}], False, []).upload == ["a.py"]


def test_the_downgrade_export_names_the_rows_it_leaves_out(base):
    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    repo.commit()
    (repo.current_tree() / "b.py").unlink()
    repo.commit()  # b.py has a committed row and no file: it becomes missing
    out = repo.export_for_downgrade()
    assert out["exported"] == 1 and out["leftOutMissing"] == ["b.py"]


def test_the_database_is_authoritative_only_for_the_file_it_imported(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    repo.manifest()
    marker = repo.dir / "files.json"
    assert marker.read_bytes().strip() == store.TOMBSTONE
    marker.write_text('{"zz.py": ["' + sha("z") + '", 1]}')  # another release wrote a manifest the database has not seen
    assert list(new_repo(base).manifest()) == ["zz.py"]  # imported again (nothing in the tree or staging holds it: a missing row)


def test_a_tombstone_with_no_database_is_unreadable_not_empty(base):
    repo = new_repo(base)
    repo.save_meta(name="shop")
    (repo.dir / "files.json").write_bytes(store.TOMBSTONE)
    with pytest.raises(store.StoreError) as exc:
        repo.manifest()
    assert exc.value.reason == "state_unreadable"


def test_a_migration_cut_off_after_its_rows_left_the_older_staging_is_cleaned_at_the_next_open(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])
    repo = new_repo(base)
    repo.manifest()  # migrated
    (repo.staging / "left").mkdir(parents=True, exist_ok=True)  # what a kill after the row transaction and before the removal leaves
    (repo.staging / "left" / "a.py").write_text("old")
    new_repo(base).manifest()
    assert not repo.staging.exists()
    new_repo(base).manifest()  # and again: nothing to do


def test_a_file_whose_bytes_the_import_could_not_vouch_for_and_that_the_commit_leaves_out_is_a_code_removal(base):
    """The row is ``missing`` (its bytes do not match), so the next commit does not place it: the new tree drops a code file, and the graph owes a build."""
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}, {"path": "b.py", "sha256": sha("b = 1\n"), "content": "b = 1\n"}])
    legacy.commit()
    legacy.store([{"path": "a.py", "sha256": sha("v = 2\n"), "content": "v = 2\n"}])
    (legacy.staging / "a.py").unlink()
    repo = new_repo(base)
    repo.manifest()  # a.py is missing; the tree still serves it
    before = repo.meta()["codeChangedAt"]
    meta = repo.commit()
    assert not (repo.current_tree() / "a.py").exists() and (repo.current_tree() / "b.py").exists()
    assert meta["codeChangedAt"] > before  # the removal is seen from what was placed, not from the rows' names
