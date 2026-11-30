"""What a repository holds is counted in inodes: staged copies of bytes share one object, and once committed each path has an inode of its own (the
first takes over the object's); superseded versions count until collected; the counter equals a recount, and the disk, after every kind of change."""

# ruff: noqa: ANN201, ANN202, ANN001
from __future__ import annotations

import hashlib
import random

import pytest

from app.connectors.sources.local_repo import budget, store
from app.connectors.sources.local_repo.manifest_db import ManifestDB

KEY = "repo-key-0001"


def sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def e(p, t):
    return {"path": p, "sha256": sha(t), "content": t}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def held(repo):
    with repo._db().read() as conn:
        counter = int(ManifestDB.get_meta(conn, "physical_bytes", "0"))
        shas, recount = ManifestDB.refs_recount(conn)
        refs = conn.execute("SELECT COUNT(*), COALESCE(SUM(blocks * MAX(1, n_ch)), 0) FROM refs").fetchone()
    assert counter == recount == refs[1] and shas == refs[0], (counter, recount, refs)
    return counter


def inode_bytes(repo):
    """What the disk holds for the repository: every distinct inode under its objects and its generations (a hard link is one inode), block-rounded."""
    seen: dict[tuple[int, int], int] = {}
    for root in (repo.objects, repo.generations):
        for p in root.rglob("*"):
            if p.is_file() and not p.is_symlink() and ".build-" not in str(p):
                st = p.stat()
                seen[(st.st_dev, st.st_ino)] = budget.physical(st.st_size)
    return sum(seen.values())


def test_identical_files_on_many_paths_share_one_object_until_they_are_committed(repo):
    repo.store([e(f"d{i}/OWNERS", "someone@example.com\n") for i in range(40)])
    assert held(repo) == budget.physical(len("someone@example.com\n")) == inode_bytes(repo)  # one object, not forty
    repo.commit()
    assert held(repo) == 40 * 4096  # the first path took over the object's inode, and each of the other 39 has one of its own
    repo.diff([], False, [f"d{i}/OWNERS" for i in range(39)])  # removed from the current rows, kept as versions for the readers of the generation
    assert held(repo) == 40 * 4096
    repo.diff([], False, ["d39/OWNERS"])
    repo.commit()  # nothing names the bytes now; the history of the removed versions is collected at the commit
    assert held(repo) == 0


@pytest.mark.parametrize("reflink", [False, True], ids=["copy", "reflink"])
def test_the_counter_equals_the_disk_after_a_commit_of_many_paths_to_the_same_bytes(repo, monkeypatch, reflink):
    """A clone is an inode of its own as a copy is (it only shares the extents): the counter is in inodes either way, so it equals what the generation
    holds. The file system here has no reflinks; ``reflink`` makes the clone call succeed by writing the bytes itself."""
    import os

    if reflink:
        def clone(dst_fd, _request, src_fd):
            os.sendfile(dst_fd, src_fd, 0, os.fstat(src_fd).st_size)

        monkeypatch.setattr(store.fcntl, "ioctl", clone)
    repo.store([e(f"d{i}/OWNERS", "someone@example.com\n") for i in range(40)] + [e("a.py", "x = 1\n" * 900), e("b.py", "x = 1\n" * 900)])
    repo.commit()
    assert held(repo) == inode_bytes(repo) == 40 * 4096 + 2 * 8192
    repo.store([e("c.py", "x = 1\n" * 900)])  # a third path to bytes that are committed: the object is shared until it is committed too
    assert held(repo) == inode_bytes(repo) == 40 * 4096 + 2 * 8192
    repo.commit()
    assert held(repo) == inode_bytes(repo) == 40 * 4096 + 3 * 8192


def test_a_commit_that_would_make_copies_the_volume_cannot_take_is_refused_before_it_writes_any(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e(f"d{i}/OWNERS", "someone@example.com\n") for i in range(40)])
    monkeypatch.setattr(budget, "statvfs", lambda path: (4 * 4096, 10 * 1024**3, 100 * 1024**3))  # room for four inodes, 39 are needed
    with pytest.raises(store.StoreError, match="insufficient_space"):
        repo.commit()
    assert not [p for p in repo.generations.rglob("*") if p.is_file()] and repo.commit_status()["state"] == "failed"
    assert held(repo) == 4096 == inode_bytes(repo)  # nothing was written, nothing is counted
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.commit()  # once there is room the same commit goes through
    assert held(repo) == 40 * 4096 == inode_bytes(repo)


def test_a_superseded_version_counts_until_it_is_collected(repo):
    repo.store([e("a.py", "one\n")])
    repo.commit()
    lease, g = repo.pin_lease(3600)
    repo.store([e("a.py", "two\n")])
    repo.commit()
    assert held(repo) == 2 * 4096  # the version a reader of g still sees, and the current one
    repo.release_lease(lease)
    repo.commit()
    repo.janitor()
    assert held(repo) == 4096


def test_a_second_path_to_bytes_the_repository_already_holds_costs_no_space_even_when_the_volume_is_full(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e("a.py", "same bytes\n")])
    monkeypatch.setattr(budget, "statvfs", lambda path: (1024, 10 * 1024**3, 100 * 1024**3))  # no room at all
    stored, rejected = repo.store([e("b.py", "same bytes\n"), e("c.py", "new bytes\n")])
    assert stored == ["b.py"] and rejected == [{"path": "c.py", "reason": "insufficient_space"}]


@pytest.mark.parametrize("seed", [3, 14, 159, "fresh"])
def test_the_counter_equals_a_recount_after_random_pushes_commits_removals_and_collection(repo, seed):
    seed = random.SystemRandom().randrange(2**31) if seed == "fresh" else seed
    print("seed", seed)
    rng = random.Random(seed)
    texts = [f"content {i}\n" * rng.randint(1, 600) for i in range(8)]  # few contents, so paths share them
    leases = []
    repo.store([e("d0/f0.py", texts[0])])
    for step in range(60):
        op = rng.choice(["push", "push", "remove", "commit", "lease", "release", "janitor", "folder"])
        if op == "push":
            repo.store([e(f"d{rng.randint(0, 4)}/f{rng.randint(0, 9)}.py", rng.choice(texts)) for _ in range(rng.randint(1, 4))])
        elif op == "remove":
            repo.diff([], False, [f"d{rng.randint(0, 4)}/f{rng.randint(0, 9)}.py"])
        elif op == "commit":
            repo.commit()
        elif op == "lease":
            leases.append(repo.pin_lease(3600)[0])
        elif op == "release" and leases:
            repo.release_lease(leases.pop())
        elif op == "janitor":
            repo.janitor()
        elif op == "folder":
            repo.store([e(f"d{rng.randint(0, 4)}", rng.choice(texts))])  # a file where a folder was, or the reverse: ancestors superseded
        held(repo)


def disk_bytes(repo):
    return sum(budget.physical(p.stat().st_size) for p in repo.objects.rglob("*") if p.is_file())


def test_an_older_writers_figure_is_replaced_by_the_recount_after_a_rollback(repo, tmp_path):
    """The older release counts per row: two staged paths to one new content make its figure differ from the recount (they share one object)."""
    from tests.support.old_release_e1 import store as old

    repo.store([e("a.py", "a\n"), e("b.py", "a\n")])
    repo.commit()
    prior = old.Repo("org1", "user1", KEY, base=tmp_path)
    prior.store([{"path": "c.py", "sha256": sha("c\n"), "content": "c\n"}, {"path": "d.py", "sha256": sha("c\n"), "content": "c\n"}])
    again = store.Repo("org1", "user1", KEY, base=tmp_path)
    again.manifest()
    assert held(again) == 2 * 4096 + 4096  # a.py and b.py committed (an inode each), c.py and d.py staged (one object)


@pytest.mark.parametrize("what", ["shared_upload", "removal", "both"])
def test_a_rollback_to_the_release_just_before_the_counts_is_noticed_and_the_counter_set_from_the_rows(repo, tmp_path, what):
    """That release is not an earlier writer to the versioned rows (it keeps their trackers in step), but it writes its own per-row figure over the
    counter and subtracts on removals on top of the triggers."""
    from tests.support.release_before_counts import store as prev

    repo.store([e("a.py", "A\n"), e("b.py", "A\n"), e("x.py", "X\n")])
    repo.commit()
    prev._e1_checked.clear()
    p = prev.Repo("org1", "user1", KEY, base=tmp_path)
    if what in ("shared_upload", "both"):
        p.store([{"path": "c.py", "sha256": sha("C\n"), "content": "C\n"}, {"path": "d.py", "sha256": sha("C\n"), "content": "C\n"}])
    if what in ("removal", "both"):
        p.diff([], False, ["x.py"])
    again = store.Repo("org1", "user1", KEY, base=tmp_path)
    again.manifest()
    assert held(again) >= 0  # equal to the recount (held() asserts it)


def test_replacing_a_staged_file_again_and_again_on_a_full_volume_leaves_nothing_behind(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e("a.txt", "v000\n" * 40000)])
    monkeypatch.setattr(budget, "statvfs", lambda path: (0, 10 * 1024**3, 100 * 1024**3))
    for i in range(1, 8):
        repo.store([e("a.txt", f"v{i:03d}\n" * 40000)])
        assert disk_bytes(repo) <= held(repo) + 4096  # what the counter says is what is on the disk


def test_a_replacement_is_not_credited_for_bytes_another_row_still_names(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e("a.py", "shared\n"), e("b.py", "shared\n")])
    monkeypatch.setattr(budget, "statvfs", lambda path: (0, 10 * 1024**3, 100 * 1024**3))  # nothing free
    stored, rejected = repo.store([e("a.py", "brand new bytes\n")])  # a's old bytes stay (b names them): no credit
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]


def test_an_object_folder_removed_by_another_sweep_does_not_fail_the_pass(repo, monkeypatch):
    repo.store([e("a.py", "keep\n")])
    repo.commit()
    shard = repo._object(sha("orphan\n")).parent
    shard.mkdir(parents=True, exist_ok=True)
    real = type(shard).iterdir
    monkeypatch.setattr(type(shard), "iterdir", lambda self: (_ for _ in ()).throw(FileNotFoundError(self)) if self == shard else real(self))
    repo._sweep_objects(until=store._monotonic() + 5)  # does not raise


def test_the_first_open_count_waits_for_a_busy_database_and_says_when_it_gives_up(tmp_path, monkeypatch, caplog):
    import sqlite3
    import threading

    from app.connectors.sources.local_repo import manifest_db

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    r.store([e("a.py", "x\n")])
    with r._db().tx() as conn:
        conn.execute("DELETE FROM meta WHERE k = 'refs_built'")
        conn.execute("DELETE FROM refs")
        conn.execute("UPDATE meta SET v = '0' WHERE k = 'physical_bytes'")
    manifest_db._PREPARED.clear()  # as in a process that has not opened this database yet
    holder = sqlite3.connect(r.dir / "manifest.db", isolation_level=None, timeout=30, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    threading.Timer(0.6, lambda: (holder.execute("COMMIT"), holder.close())).start()
    store.Repo("org1", "user1", KEY, base=tmp_path)._db()  # waits for the holder rather than reading an empty refs
    assert held(store.Repo("org1", "user1", KEY, base=tmp_path)) == 4096
    calls = []

    class Busy:
        """A connection on which the write lock never comes."""

        def execute(self, sql, *args):
            calls.append(sql)
            if sql.startswith("BEGIN"):
                raise sqlite3.OperationalError("database is locked")
            if "refs_built" in sql:
                return type("C", (), {"fetchone": staticmethod(lambda: None)})()
            if "database_list" in sql:
                return type("C", (), {"fetchone": staticmethod(lambda: (0, "main", "/x/manifest.db"))})()
            return type("C", (), {"fetchone": staticmethod(lambda: None)})()

    monkeypatch.setattr(manifest_db.time, "sleep", lambda s: None)
    with caplog.at_level("WARNING"):
        assert manifest_db.ManifestDB._backfill_refs(Busy()) is False  # not done: the next open tries again
    assert sum(1 for c in calls if c.startswith("BEGIN")) == 100 and "could not count" in caplog.text  # it tried for a while, then said so


def test_a_database_made_before_the_counts_is_counted_on_first_open(tmp_path, monkeypatch):
    from app.connectors.sources.local_repo import manifest_db

    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    r.store([e("a.py", "x\n"), e("b.py", "x\n"), e("c.py", "y\n")])
    with r._db().tx() as conn:  # as the earlier version left it: no refs, no built marker, a per-row figure
        conn.execute("DROP TRIGGER files_refs_ins")
        conn.execute("DROP TRIGGER files_refs_del")
        conn.execute("DROP TRIGGER files_refs_upd")
        conn.execute("DELETE FROM refs")
        conn.execute("DELETE FROM meta WHERE k = 'refs_built'")
        conn.execute("UPDATE meta SET v = '12288' WHERE k = 'physical_bytes'")
    manifest_db._PREPARED.clear()  # as in a process that has not opened this database yet
    assert held(store.Repo("org1", "user1", KEY, base=tmp_path)) == 2 * 4096


def test_a_replacement_during_a_build_is_not_credited_while_the_old_bytes_cannot_be_removed(repo, monkeypatch):
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**3, 10 * 1024**3, 100 * 1024**3))
    repo.store([e("a.txt", "v000\n" * 40000)])
    monkeypatch.setattr(budget, "statvfs", lambda path: (0, 10 * 1024**3, 100 * 1024**3))  # nothing free at all
    monkeypatch.setattr(store.Repo, "_build_running", lambda self: True)  # a commit is building: the replaced object may be named by its snapshot
    admitted = sum(len(repo.store([e("a.txt", f"v{i:03d}\n" * 40000)])[0]) for i in range(1, 6))
    assert admitted == 0  # nothing is admitted without room
    assert disk_bytes(repo) <= held(repo) + 4096


def test_what_a_diff_or_a_crash_left_in_the_candidates_is_removed_before_a_batch_is_admitted(repo, monkeypatch):
    repo.store([e("a.py", "keep\n")])
    stale = repo._object(sha("left behind\n"))
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("left behind\n")
    with repo._db().tx() as conn:
        conn.execute("INSERT INTO gc_candidates (sha) VALUES (?)", (sha("left behind\n"),))
    order = []
    real_process, real_budget = store.Repo._process_candidates, store.Repo.budget
    monkeypatch.setattr(store.Repo, "_process_candidates", lambda self, *a, **k: (order.append("process"), real_process(self, *a, **k))[1])
    monkeypatch.setattr(store.Repo, "budget", lambda self: (order.append("budget"), real_budget(self))[1])
    repo.store([e("b.py", "new\n")])
    assert order[:2] == ["process", "budget"] and not stale.exists()


def test_a_database_of_a_newer_release_is_not_written_by_the_counts_detector(repo, tmp_path):
    repo.store([e("a.py", "a\n")])
    with repo._db().tx() as conn:
        ManifestDB.set_meta(conn, "schema_version", 99)
        ManifestDB.set_meta(conn, "change_seq", 50)  # beyond refs_seq: the detector would recount and write
        ManifestDB.set_meta(conn, "physical_bytes", 12345)
    with pytest.raises(store.StoreError):
        store.Repo("org1", "user1", KEY, base=tmp_path).manifest()
    from app.connectors.sources.local_repo.manifest_db import ManifestDB as DB

    with DB(repo.dir / "manifest.db").read() as conn:  # read directly: opening the repository again is what is refused
        assert DB.get_meta(conn, "physical_bytes") == "12345" and DB.get_meta(conn, "refs_seq") != "50"
