"""The manifest database, its migration from ``files.json``, and what an older release does with a migrated directory.

The older release is a frozen copy (tests/support/old_release), not today's code: a downgrade must fail closed, never publish an empty tree, and
a re-upgrade must take in what the older release pushed meanwhile, classifying each entry by where its bytes are.
"""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from tests.support.old_release import store as old

KEY = "repo-key-0001"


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

    def spied(name):
        real = getattr(manifest_db.ManifestDB, name)

        def spy(self, *args, **kwargs):
            opened.append(self.path)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(manifest_db.ManifestDB, name, spy)

    spied("_connect")
    spied("read")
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


def test_a_taken_in_legacy_repository_has_an_incarnation_a_build_can_be_bound_to(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    assert repo.manifest()
    assert repo._incarnation(repo._db())  # a repository removed and registered again under its key must not be taken for this one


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


def test_a_staged_replacement_the_older_release_took_keeps_the_served_version_in_the_generation_snapshot(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    legacy.store([{"path": "a.py", "sha256": sha("v = 2 and longer\n"), "content": "v = 2 and longer\n"}])  # staged under the older release, never committed
    repo = new_repo(base)
    g = repo.generation()
    assert [(e[0], e[1]) for e in repo.snapshot_entries(g)] == [("a.py", sha("v = 1\n"))]  # the tree still serves v1: the snapshot of its generation must too, not omit it as a deletion
    repo.commit()
    assert [(e[0], e[1]) for e in repo.snapshot_entries(repo.generation())] == [("a.py", sha("v = 2 and longer\n"))]


def test_a_reimport_ends_the_leases_and_cursors_that_named_what_it_rewrote(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    repo = new_repo(base)
    assert list(repo.manifest()) == ["a.py"]
    lease_id, _ = repo.pin_lease(600, "sync")  # a sync that leased the generation before the downgrade
    assert repo.export_for_downgrade()["exported"] == 1
    old.Repo("org1", "user1", KEY, base=base).store([{"path": "a.py", "sha256": sha("v = 2 longer\n"), "content": "v = 2 longer\n"}])
    again = new_repo(base)
    assert list(again.manifest()) == ["a.py"]  # taken in again
    assert not again.renew_lease(lease_id, 600)  # the lease named a generation whose rows were rewritten: it is refused, not renewed


def test_a_staged_deletion_the_older_release_took_keeps_the_served_file_in_the_generation_snapshot(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}, {"path": "b.py", "sha256": sha("b = 1\n"), "content": "b = 1\n"}])
    legacy.commit()
    legacy.diff([], False, ["b.py"])  # removed under the older release and never committed: the tree still serves it
    repo = new_repo(base)
    assert sorted(e[0] for e in repo.snapshot_entries(repo.generation())) == ["a.py", "b.py"]  # not read as a deletion
    repo.commit()
    assert sorted(e[0] for e in repo.snapshot_entries(repo.generation())) == ["a.py"]  # until the commit publishes it


def test_a_staged_replacement_whose_bytes_were_lost_keeps_the_served_file_in_the_generation_snapshot(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("v = 1\n"), "content": "v = 1\n"}])
    legacy.commit()
    legacy.store([{"path": "a.py", "sha256": sha("v = 2 longer\n"), "content": "v = 2 longer\n"}])
    (legacy.staging / "a.py").unlink()  # the replacement's bytes are gone: the row is missing, and the tree still serves v1
    repo = new_repo(base)
    assert [(e[0], e[1]) for e in repo.snapshot_entries(repo.generation())] == [("a.py", sha("v = 1\n"))]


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


# Named, not read from the schema: an object dropped from the schema must make this fail, not shrink the cases. Only what holds nothing of its own.
@pytest.mark.parametrize(
    "missing",
    ["pins", "sync_cursor", "gc_candidates", "resend", "damaged", "refs", "files_sha", "files_born", "files_sha_all", "history_died", "history_sha",
     "files_refs_ins", "history_refs_del"],
)
def test_a_database_missing_something_that_holds_no_state_is_brought_up_to_date_with_its_rows_kept(base, missing):
    import sqlite3

    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "x = 1\n", "c.py": "z = 3\n"})
    repo.commit()
    path = repo.dir / "manifest.db"
    conn = sqlite3.connect(path)
    try:
        kind = conn.execute("SELECT type FROM sqlite_master WHERE name = ?", (missing,)).fetchone()
        assert kind is not None, f"{missing} is not an object of the schema"
        conn.execute(f"DROP {kind[0].upper()} {missing}")
        conn.commit()
    finally:
        conn.close()
    manifest_db._PREPARED.clear()  # a process that has not opened this database yet
    fresh = new_repo(base)
    assert fresh.file_count() == 2
    put(fresh, **{"b.py": "y = 2\n"})  # the first write after the open must not meet a missing table
    with fresh._db().read() as c:
        assert not manifest_db.ManifestDB.missing_objects(c), missing
        assert c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3  # the rows are the rows that were there
        assert manifest_db.ManifestDB.refs_recount(c)[1] == int(manifest_db.ManifestDB.get_meta(c, "physical_bytes"))  # the derived counts agree


def test_a_refs_table_made_again_by_the_first_write_is_counted_from_the_rows(base, monkeypatch):
    import sqlite3

    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "x = 1\n", "c.py": "z = 3\n"})
    repo.commit()
    conn = sqlite3.connect(repo.dir / "manifest.db")
    try:
        for trig in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]:
            conn.execute(f"DROP TRIGGER {trig}")
        conn.execute("DROP TABLE refs")
        conn.commit()
    finally:
        conn.close()
    manifest_db._PREPARED.clear()  # a process that has not opened this database yet
    monkeypatch.setattr(manifest_db.ManifestDB, "prepare_nowait", lambda self: False)  # another writer holds the lock: the first write makes the table
    fresh = new_repo(base)
    put(fresh, **{"b.py": "y = 2\n"})
    with fresh._db().read() as c:
        assert manifest_db.ManifestDB.refs_recount(c) == (c.execute("SELECT COUNT(*) FROM refs").fetchone()[0], int(manifest_db.ManifestDB.get_meta(c, "physical_bytes")))
        assert c.execute("SELECT COUNT(*) FROM refs").fetchone()[0] == 3  # the rows that were there are counted, not only the new one


@pytest.mark.parametrize("lost", ["files", "meta", "history"])
def test_a_database_missing_its_rows_is_refused_not_rebuilt_empty(base, lost):
    import sqlite3

    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "x = 1\n"})
    repo.commit()
    put(repo, **{"a.py": "x = 2\n"})
    repo.commit()  # a superseded version is in history
    path = repo.dir / "manifest.db"
    conn = sqlite3.connect(path)
    try:
        for trig in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]:
            conn.execute(f"DROP TRIGGER {trig}")  # so dropping the table does not meet its own triggers
        conn.execute(f"DROP TABLE {lost}")
        conn.commit()
    finally:
        conn.close()
    manifest_db._PREPARED.clear()
    with pytest.raises(store.StoreError) as exc:
        new_repo(base).file_count()
    assert exc.value.reason == "state_unreadable"
    conn = sqlite3.connect(path)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert lost not in names, f"{lost} was made again empty"
    finally:
        conn.close()


def test_a_read_only_database_file_that_lacks_an_index_is_still_read(base):
    import os
    import sqlite3

    repo = new_repo(base)
    repo.save_meta(name="shop")
    put(repo, **{"a.py": "x = 1\n"})
    path = repo.dir / "manifest.db"
    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX files_sha_all")
    conn.commit()
    conn.close()
    for suffix in ("-wal", "-shm"):
        (repo.dir / f"manifest.db{suffix}").unlink(missing_ok=True)
    os.chmod(path, 0o444)
    manifest_db._PREPARED.clear()
    try:
        assert new_repo(base).file_count() == 1
    finally:
        os.chmod(path, 0o644)


def test_a_file_whose_bytes_the_import_could_not_vouch_for_and_that_the_commit_leaves_out_is_a_code_removal(base, monkeypatch):
    """The row is ``missing`` (its bytes do not match), so the next commit does not place it: the new tree drops a code file, and the graph owes a build."""
    import itertools
    import time

    ticks = itertools.count(1_000_000, 10)
    monkeypatch.setattr(time, "time", lambda: next(ticks))  # every reading of the clock is later than the one before: no two commits share a millisecond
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
    assert meta["codeChangedAt"] > before and meta["codeChangedAt"] == meta["committedAt"]  # the removal is seen from what was placed, not from the rows' names


def test_a_missing_legacy_file_takes_no_physical_bytes_but_keeps_its_logical_size(base):
    legacy = legacy_repo(base)
    legacy.store([{"path": "a.py", "sha256": sha("a = 1\n"), "content": "a = 1\n"}])
    (legacy.staging / "a.py").unlink()  # named by the manifest, held nowhere
    repo = new_repo(base)
    with repo._db().read() as conn:
        assert manifest_db.ManifestDB.get_meta(conn, "physical_bytes") == "0" and manifest_db.ManifestDB.counters(conn)[1] == 6


def test_a_registered_repository_that_never_received_a_push_can_be_exported_for_a_downgrade(base):
    repo = new_repo(base)
    repo.save_meta(name="shop")
    assert repo.export_for_downgrade() == {"exported": 0, "leftOutMissing": []}


def test_a_database_that_could_not_be_made_leaves_no_temporary_file(base, monkeypatch):
    repo = new_repo(base)
    repo.save_meta(name="shop")

    def full(conn):
        raise manifest_db.sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(manifest_db.ManifestDB, "_prepare", staticmethod(full))
    with pytest.raises(manifest_db.sqlite3.OperationalError):
        manifest_db.ManifestDB(repo.dir / "manifest.db", create=True)._create()
    assert [p.name for p in repo.dir.iterdir() if p.name.endswith(".new") or ".new-" in p.name] == []
