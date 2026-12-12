"""Versioned rows: what a snapshot reads, the rows a superseded version leaves, leases, collection, query plans, and the rollback to the
earlier release (a frozen copy of it) with its detection and re-derivation."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import random
import sys
import time
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import manifest_db, store
from app.connectors.sources.local_repo.manifest_db import ManifestDB
from tests.support.release_before_versioned_rows import store as old

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def e(path, text):
    return {"path": path, "sha256": sha(text), "content": text}


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    return tmp_path


def mk(base):
    repo = store.Repo("org1", "user1", KEY, base=base)
    repo.save_meta(name="x")
    return repo


def read_at(repo, g):
    return {p: (s, size) for p, s, size, _m in repo.snapshot_entries(g, page=2)}


# ---- what a snapshot reads (TC-1, TC-2, TC-3) --------------------------------------------------------------------------------------------
def test_a_snapshot_reads_what_was_committed_at_its_generation(base):
    repo = mk(base)
    repo.store([e("a.py", "a1\n"), e("b.py", "b1\n"), e("c.py", "c1\n")])
    repo.commit()
    lease, g1 = repo.pin_lease(3600)  # a reader of g1: without a lease or a cursor nothing holds the old versions once they are superseded
    repo.store([e("a.py", "a2\n"), e("n.py", "n1\n")])  # a replacement and a new file, staged
    repo.diff([], False, ["b.py"])  # a removal
    assert read_at(repo, g1) == {"a.py": (sha("a1\n"), 3), "b.py": (sha("b1\n"), 3), "c.py": (sha("c1\n"), 3)}  # unpublished work changes nothing
    repo.commit()
    g2 = repo.generation()
    assert g2 == g1 + 1
    assert read_at(repo, g1) == {"a.py": (sha("a1\n"), 3), "b.py": (sha("b1\n"), 3), "c.py": (sha("c1\n"), 3)}
    assert read_at(repo, g2) == {"a.py": (sha("a2\n"), 3), "c.py": (sha("c1\n"), 3), "n.py": (sha("n1\n"), 3)}


@pytest.mark.parametrize("seed", [8086, 1979, 424242, 77])
def test_staging_and_removal_do_not_change_a_pinned_snapshot_whatever_the_page_position(base, seed):
    rng = random.Random(seed)
    repo = mk(base)
    names = [f"d{i % 5}/f{i:03d}.py" for i in range(40)]
    repo.store([e(n, f"v1 {n}\n") for n in names])
    repo.commit()
    lease, g = repo.pin_lease(3600)
    expected = {n: (sha(f"v1 {n}\n"), len(f"v1 {n}\n")) for n in names}
    P, Q = rng.sample(names, 2)
    steps = [lambda: repo.store([e(P, "replacement of P\n")]), lambda: repo.diff([], False, [Q]), lambda: repo.store([e(Q, "Q is back, other bytes\n")]),
             lambda: repo.commit()]
    seen = {}
    it = repo.snapshot_entries(g, page=3)
    pending = list(steps)
    for _n, (path, s, size, _m) in enumerate(it):
        assert path not in seen, f"{path} was listed twice (a page boundary repeated it)"
        seen[path] = (s, size)
        if pending and rng.random() < 0.4:
            pending.pop(0)()  # in order: stage P, remove Q, re-upload Q, commit; the seed decides where between pages each lands  # a push lands between pages, at a position the seed chose
    for step in pending:
        step()
    assert seen == expected  # the pinned generation read every path once, at its bytes, whatever landed between the pages
    repo.commit()
    after = read_at(repo, repo.generation())
    assert after[P] == (sha("replacement of P\n"), 17) and after[Q][0] == sha("Q is back, other bytes\n")


def test_every_statement_judges_the_current_row_when_a_path_has_two_versions(base):
    repo = mk(base)
    repo.store([e("a.py", "one\n")])
    repo.commit()
    repo.store([e("a.py", "two2\n")])  # the committed version moves to history; files keeps today's meaning (one current row)
    with repo._db().read() as conn:
        assert ManifestDB.row(conn, "a.py")[:2] == (sha("two2\n"), 5)
        assert ManifestDB.counters(conn) == ManifestDB.recount(conn) == (1, 5)
        assert conn.execute("SELECT sha, died FROM history WHERE path = 'a.py'").fetchall() == [(sha("one\n"), None)]
    assert repo.manifest() == {"a.py": [sha("two2\n"), 5]} and repo.staged_bytes("a.py") == b"two2\n"
    repo.store([e("a.py", "three\n")])  # a second upload before the commit leaves the history row alone
    with repo._db().read() as conn:
        assert conn.execute("SELECT sha, died FROM history WHERE path = 'a.py'").fetchall() == [(sha("one\n"), None)]


def test_a_removal_then_a_re_upload_keeps_the_committed_version_for_the_snapshot(base):
    repo = mk(base)
    repo.store([e("q.py", "q1\n")])
    repo.commit()
    lease, g = repo.pin_lease(3600)
    repo.diff([], False, ["q.py"])
    repo.store([e("q.py", "q2\n")])
    assert read_at(repo, g) == {"q.py": (sha("q1\n"), 3)}
    repo.commit()
    assert read_at(repo, g) == {"q.py": (sha("q1\n"), 3)} and read_at(repo, repo.generation()) == {"q.py": (sha("q2\n"), 3)}


def test_a_snapshot_page_with_two_rows_for_one_path_stops_the_reader(base):
    repo = mk(base)
    repo.store([e("a.py", "a\n")])
    repo.commit()
    with repo._db().tx() as conn:  # rows that are wrong: the same path live twice at one generation
        conn.execute("INSERT INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES ('a.py', ?, 1, 0, 0, 0, NULL)", (sha("x"),))
    with pytest.raises(store.StoreError) as exc:
        list(repo.snapshot_entries(repo.generation()))
    assert exc.value.reason == "snapshot_duplicate"


def test_a_missing_row_is_not_part_of_a_snapshot_as_its_file_is_not_in_the_tree(base):
    repo = mk(base)
    repo.store([e("a.py", "a\n"), e("b.py", "b\n")])
    repo.commit()
    (repo.current_tree() / "b.py").unlink()
    repo.commit()  # the build finds the file gone: the row becomes missing
    assert set(read_at(repo, repo.generation())) == {"a.py"}


# ---- the commit is one transaction -------------------------------------------------------------------------------------------------
def test_the_commit_writes_generation_epoch_and_rows_together_and_meta_comes_from_the_database(base):
    repo = mk(base)
    repo.store([e("a.py", "def f():\n    return 1\n")])
    repo.commit()
    meta = repo.meta()
    assert meta["generation"] == 1 and meta["codeChangedAt"] > 0 and meta["pendingCodeChange"] is False
    assert store.read_json_object(repo.dir / "repo.json").get("generation", 0) == 0  # repo.json no longer carries it
    with repo._db().read() as conn:
        assert ManifestDB.get_meta(conn, "e1_epoch") == ManifestDB.get_meta(conn, "committed_epoch") == "1"


# ---- leases, horizon, collection (TC-6, TC-7) ---------------------------------------------------------------------------------------------
def test_a_lease_cannot_be_renewed_after_it_expired_and_a_live_one_holds_history(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.py", "1\n")])
    repo.commit()
    lease, g = repo.pin_lease(60)
    repo.store([e("a.py", "2\n")])
    repo.commit()
    repo.store([e("a.py", "3\n")])
    repo.commit()
    with repo._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 2 and repo.horizon(conn) == g  # the lease holds every version it may read
    assert read_at(repo, g) == {"a.py": (sha("1\n"), 2)}
    assert repo.renew_lease(lease, 60) is True
    clock = [time.time() + 3600]
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    assert repo.renew_lease(lease, 60) is False  # expired: what it read may be collected
    repo.release_lease(lease)
    repo.commit()
    with store._builds_guard:
        worker = store._builds.get(str(repo.dir))
    assert worker is None or worker.done.wait(30)  # the commit returns once its epoch is published; the worker then collects the history and the objects
    with repo._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0  # nothing holds the old versions now
        assert conn.execute("SELECT COUNT(*) FROM gc_candidates").fetchone()[0] == 0  # and their objects were removed


def test_history_the_next_delta_needs_is_kept_by_a_sync_cursor(base):
    repo = mk(base)
    repo.store([e("a.py", "1\n")])
    repo.commit()
    repo.set_cursor("conn-1", repo.generation(), "fp")
    for text in ("2\n", "3\n", "4\n"):
        repo.store([e("a.py", text)])
        repo.commit()
    with repo._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 3 and repo.horizon(conn) == 1
    repo.drop_cursor("conn-1")
    repo.janitor()
    with repo._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0


def test_committed_objects_are_kept_after_a_commit_and_collected_when_the_last_version_goes(base):
    repo = mk(base)
    repo.store([e("a.py", "keep me\n")])
    repo.commit()
    assert repo._object(sha("keep me\n")).is_file()  # the snapshot reads it
    repo.store([e("a.py", "new\n")])
    repo.commit()
    assert repo._object(sha("new\n")).is_file() and not repo._object(sha("keep me\n")).exists()  # no lease, no cursor: the old version was collected


def test_the_commit_does_not_scan_the_object_folders(base, monkeypatch):
    repo = mk(base)
    repo.store([e(f"f{i}.py", f"{i}\n") for i in range(20)])
    repo.commit()
    repo.store([e("f0.py", "changed\n")])
    scans = []
    real = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda self: (scans.append(self), real(self))[1] if "objects" in str(self) else real(self))
    repo.commit()
    assert not [p for p in scans if "objects" in str(p)]


def test_repair_makes_an_object_that_is_gone_from_the_tree_file(base):
    repo = mk(base)
    repo.store([e("a.py", "bytes\n")])
    repo.commit()
    repo._object(sha("bytes\n")).unlink()
    assert repo.repair_objects() == 1 and repo._object(sha("bytes\n")).read_bytes() == b"bytes\n"
    (repo.current_tree() / "a.py").write_text("other!\n")  # a tree file that no longer matches its row is not copied over
    repo._object(sha("bytes\n")).unlink()
    repo.repair_objects()
    with repo._db().read() as conn:
        assert ManifestDB.row(conn, "a.py")[3] == manifest_db.COMMITTED and ManifestDB.is_damaged(conn, "a.py")  # kept in its generations; the client is asked


# ---- query plans (TC-26) -------------------------------------------------------------------------------------------------------------
def test_no_statement_of_the_versioned_rows_scans_a_table(base):
    repo = mk(base)
    repo.store([e(f"d{i % 7}/f{i}.py", f"{i}\n") for i in range(300)])
    repo.commit()
    repo.store([e(f"d{i % 7}/f{i}.py", f"changed {i}\n") for i in range(0, 300, 3)])
    repo.commit()
    statements = {
        "delta read of rows": ("SELECT path FROM files WHERE born > ? AND born <= ?", (1, 2)),
        "delta read of removals": ("SELECT path FROM history WHERE died > ? AND died <= ?", (1, 2)),
        "history collection": ("DELETE FROM history WHERE died IS NOT NULL AND died <= ?", (1,)),
        "closing pending versions": ("UPDATE history SET died = ? WHERE died IS NULL", (3,)),
        "candidate check, current rows": ("SELECT 1 FROM files WHERE sha = ? LIMIT 1", ("x",)),
        "candidate check, history": ("SELECT 1 FROM history WHERE sha = ? LIMIT 1", ("x",)),
        "a folder's .gitignore": ("SELECT sha FROM files WHERE path = ? AND state = 0 UNION ALL SELECT sha FROM history WHERE path = ? AND born <= 1", ("a/.gitignore", "a/.gitignore")),
        "snapshot page": ("SELECT path FROM files WHERE state = 0 AND born <= :g AND path > :after UNION ALL SELECT path FROM history WHERE born <= :g AND (died IS NULL OR died > :g) AND path > :after ORDER BY path LIMIT 10", {"g": 1, "after": ""}),
    }
    with repo._db().tx() as conn:  # ANALYZE writes its statistics: not on a read connection
        conn.execute("ANALYZE")
        for name, (sql, args) in statements.items():
            plan = " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args))
            assert "SCAN" not in plan.replace("SCAN CONSTANT ROW", ""), f"{name}: {plan}"


# ---- rollback to the earlier release (TC-4, TC-21) ------------------------------------------------------------------------------------------
def reopen(base):
    return store.Repo("org1", "user1", KEY, base=base)


def earlier(base):
    return old.Repo("org1", "user1", KEY, base=base)


def all_generations_read_once(repo):
    for g in range(0, repo.generation() + 1):
        try:
            list(repo.snapshot_entries(g))  # raises on two rows for one path
        except store.StoreError as exc:
            assert exc.reason == "generation_collected"  # a generation nothing holds is refused, not read wrongly


def test_a_commit_queued_by_the_new_code_and_finished_by_the_earlier_one_is_detected_and_rederived(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.cc", "v1\n"), e("b.cc", "b\n"), e("c.cc", "c\n")])
    repo.commit()
    g_before = repo.generation()
    repo.store([e("a.cc", "v2\n")])  # history: a v1, died NULL
    monkeypatch.setattr(store.Repo, "_start_build", lambda self: store._Build())  # queued, not built (a run no thread works on)
    status = repo.request_commit()
    monkeypatch.undo()
    # the roll-back: the earlier code's janitor finishes the build the new code queued
    prior = earlier(base)
    prior.commit_status()
    assert prior.wait_commit(status["epoch"], 60)
    with ManifestDB(repo.dir / "manifest.db").read() as conn:  # what the detection must catch: change_seq did not move (read directly: any call of the repository checks)
        assert ManifestDB.get_meta(conn, "change_seq") == ManifestDB.get_meta(conn, "e1_seq")
        assert ManifestDB.get_meta(conn, "committed_epoch") != ManifestDB.get_meta(conn, "e1_epoch")
    again = reopen(base)
    again.manifest()  # first open of the new process
    g_after = again.generation()
    assert g_after > g_before + 0 and g_after > int(store.read_json_object(again.dir / "repo.json").get("generation", 0))
    all_generations_read_once(again)  # no path is ever read twice
    assert read_at(again, g_after) == {"a.cc": (sha("v2\n"), 3), "b.cc": (sha("b\n"), 2), "c.cc": (sha("c\n"), 2)}
    with again._db().read() as conn:
        assert ManifestDB.get_meta(conn, "full_sync_reason") == "earlier_writer"
        assert conn.execute("SELECT COUNT(*) FROM history WHERE died IS NULL").fetchone()[0] == 0
    assert (again.current_tree() / "a.cc").read_text() == "v2\n"


def test_a_rollback_with_a_removal_pending_publishes_nothing_again_and_generations_never_repeat(base):
    repo = mk(base)
    repo.store([e("a.cc", "a1\n"), e("b.cc", "b1\n"), e("c.cc", "c1\n")])
    repo.commit()
    for text in ("a2\n", "a3\n", "a4\n"):
        repo.store([e("a.cc", text)])
        repo.commit()
    repo.diff([], False, ["b.cc"])  # a removal the new code has not committed
    seen = repo.generation()
    repo.set_cursor("conn-1", seen, "fp")
    lease, _ = repo.pin_lease(3600)
    prior = earlier(base)  # the rollback: the earlier code re-uploads a file and commits once
    prior.store([{"path": "a.cc", "sha256": sha("a5\n"), "content": "a5\n"}])
    prior.commit()
    again = reopen(base)
    again.manifest()
    assert again.generation() > seen  # a new generation: the number the cursor read does not name another content
    assert set(read_at(again, again.generation())) == {"a.cc", "c.cc"}  # the removed file is not published again
    all_generations_read_once(again)
    with again._db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0] == 0 and conn.execute("SELECT COUNT(*) FROM sync_cursor").fetchone()[0] == 0
        assert ManifestDB.counters(conn) == ManifestDB.recount(conn)
    assert again.renew_lease(lease, 60) is False  # a lease from before the re-derivation is refused
    before_final = again.generation()
    again.store([e("a.cc", "a6\n")])
    again.commit()
    assert again.generation() == before_final + 1  # the final commit made a generation of its own, not the one the re-derivation made


def test_an_open_with_no_earlier_writer_changes_nothing(base):
    repo = mk(base)
    repo.store([e("a.py", "a\n")])
    repo.commit()
    g = repo.generation()
    again = reopen(base)
    again.manifest()
    assert again.generation() == g
    with again._db().read() as conn:
        assert ManifestDB.get_meta(conn, "full_sync_reason") is None


def test_a_database_the_earlier_release_made_is_adopted(base):
    prior = earlier(base)
    prior.save_meta(name="x")
    prior.store([{"path": "a.py", "sha256": sha("a\n"), "content": "a\n"}])
    prior.commit()
    repo = reopen(base)
    assert repo.generation() == 1 and repo.meta()["generation"] == 1
    assert read_at(repo, 1) == {"a.py": (sha("a\n"), 2)}  # the committed rows are born at the current generation
    repo.repair_objects()
    assert repo._object(sha("a\n")).is_file()  # and the objects the earlier release removed are made again
    with repo._db().read() as conn:
        assert ManifestDB.get_meta(conn, "full_sync_reason") is None


def test_a_database_of_a_newer_release_is_not_touched(base):
    repo = mk(base)
    repo.store([e("a.py", "a\n")])
    with repo._db().tx() as conn:
        ManifestDB.set_meta(conn, "schema_version", 99)
    with pytest.raises(store.StoreError) as exc:
        reopen(base).manifest()
    assert exc.value.reason == "state_newer_release"


@pytest.mark.parametrize("dropped", ["gc_candidates", "files_sha_all", "files_refs_ins"])
def test_a_database_of_a_newer_release_that_lacks_an_object_is_not_written_to(base, dropped):
    import sqlite3

    repo = mk(base)
    repo.store([e("a.py", "a\n")])
    with repo._db().tx() as conn:
        ManifestDB.set_meta(conn, "schema_version", 99)
    path = repo.dir / "manifest.db"
    conn = sqlite3.connect(path)
    kind = conn.execute("SELECT type FROM sqlite_master WHERE name = ?", (dropped,)).fetchone()[0]
    conn.execute(f"DROP {kind.upper()} {dropped}")
    conn.commit()
    conn.close()
    from app.connectors.sources.local_repo import manifest_db

    manifest_db._PREPARED.clear()
    with pytest.raises(store.StoreError) as exc:
        reopen(base).manifest()
    assert exc.value.reason == "state_newer_release"
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (dropped,)).fetchone() is None, f"{dropped} was made in a newer release's database"
    finally:
        conn.close()


# ---- repairs after the first review -----------------------------------------------------------------------------------------------------------------
def tree_of(repo):
    t = repo.current_tree()
    return {str(f.relative_to(t)): hashlib.sha256(f.read_bytes()).hexdigest() for f in t.rglob("*") if f.is_file()}


def snapshot_of(repo, g):
    return {p: s for p, s, _size, _m in repo.snapshot_entries(g, page=3)}


def test_a_push_that_lands_while_a_commit_builds_leaves_the_new_generations_snapshot_equal_to_its_tree(base, monkeypatch):
    import threading

    repo = mk(base)
    repo.store([e("a.py", "a1\n"), e("b.py", "b1\n"), e("c.py", "c1\n")])
    repo.commit()
    repo.store([e("b.py", "b2\n")])
    real = store.Repo._build_generation
    built, release = threading.Event(), threading.Event()

    def hold_after_the_rows_were_read(self, db, progress=None):
        out = real(self, db, progress)
        built.set()
        assert release.wait(60)
        return out

    monkeypatch.setattr(store.Repo, "_build_generation", hold_after_the_rows_were_read)
    status = repo.request_commit()
    assert built.wait(30)
    repo.store([e("a.py", "a2\n")])  # a push that lands after the build read its rows: a.py is replaced, c.py removed
    repo.diff([], False, ["c.py"])
    release.set()
    assert repo.wait_commit(status["epoch"], 60)
    monkeypatch.undo()
    g = repo.generation()
    assert tree_of(repo) == {"a.py": sha("a1\n"), "b.py": sha("b2\n"), "c.py": sha("c1\n")}  # what the build placed
    assert snapshot_of(repo, g) == tree_of(repo)  # and the snapshot of that generation says the same: a.py and c.py are not dropped
    repo.commit()  # the next commit publishes the push
    assert snapshot_of(repo, repo.generation()) == tree_of(repo) == {"a.py": sha("a2\n"), "b.py": sha("b2\n")}


def test_a_path_uploaded_again_during_its_own_build_is_read_at_the_version_the_build_served(base, monkeypatch):
    import threading

    repo = mk(base)
    repo.store([e("a.py", "a1\n")])
    repo.commit()
    repo.store([e("a.py", "a2\n")])
    real = store.Repo._build_generation
    built, release = threading.Event(), threading.Event()

    def hold(self, db, progress=None):
        out = real(self, db, progress)
        built.set()
        assert release.wait(60)
        return out

    monkeypatch.setattr(store.Repo, "_build_generation", hold)
    status = repo.request_commit()
    assert built.wait(30)
    repo.store([e("a.py", "a3\n")])  # the row the build placed (a2) is replaced before it is marked
    release.set()
    assert repo.wait_commit(status["epoch"], 60)
    monkeypatch.undo()
    assert tree_of(repo) == {"a.py": sha("a2\n")} and snapshot_of(repo, repo.generation()) == {"a.py": sha("a2\n")}
    repo.commit()
    assert snapshot_of(repo, repo.generation()) == tree_of(repo) == {"a.py": sha("a3\n")}


def test_a_path_the_earlier_release_uploaded_and_did_not_commit_is_in_the_rederived_generation_as_the_tree_serves_it(base):
    repo = mk(base)
    repo.store([e(f"f{i}.py", f"v1 {i}\n") for i in range(6)])
    repo.commit()
    prior = earlier(base)
    prior.store([{"path": "f1.py", "sha256": sha("v2 1\n"), "content": "v2 1\n"}])  # staged by the earlier release, not committed
    again = reopen(base)
    again.manifest()
    assert snapshot_of(again, again.generation()) == tree_of(again)  # the re-derived generation equals what is served
    assert snapshot_of(again, again.generation())["f1.py"] == sha("v1 1\n")
    again.commit()
    assert snapshot_of(again, again.generation())["f1.py"] == sha("v2 1\n") == tree_of(again)["f1.py"]


def test_two_rows_for_one_path_are_refused_across_a_page_boundary(base):
    repo = mk(base)
    repo.store([e(f"p{i}.py", f"{i}\n") for i in range(4)])
    repo.commit()
    with repo._db().tx() as conn:
        conn.execute("INSERT INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES ('p2.py', ?, 1, 0, 0, 0, NULL)", (sha("x"),))
    for page in (1, 2, 3, 5):
        with pytest.raises(store.StoreError):
            list(repo.snapshot_entries(repo.generation(), page=page))


def test_the_repair_pass_looks_at_a_bounded_number_of_rows_from_a_cursor(base):
    repo = mk(base)
    repo.store([e(f"f{i}.py", f"{i}\n") for i in range(5)])
    repo.commit()
    for i in range(5):
        repo._object(sha(f"{i}\n")).unlink()
    assert [repo.repair_objects(scan=2), repo.repair_objects(scan=2), repo.repair_objects(scan=2)] == [2, 2, 1]  # 2 + 2 + 1, then it wraps
    assert repo.repair_objects(scan=2) == 0


def test_the_object_sweep_moves_on_from_a_cursor_and_holds_no_lock_between_folders(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.py", "keep\n")])
    repo.commit()
    orphans = [f"orphan {i}\n" for i in range(12)]
    for text in orphans:  # objects no batch ever named, in different folders
        obj = repo._object(sha(text))
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_text(text)
    locks = []
    real = store.Repo._take_build_lock
    monkeypatch.setattr(store.Repo, "_take_build_lock", lambda self: (locks.append(1), real(self))[1])
    ticks = iter(range(10_000))
    monkeypatch.setattr(store, "_monotonic", lambda: next(ticks))
    first = repo._sweep_objects(until=4)  # time for about three folders
    with repo._db().read() as conn:
        cursor = ManifestDB.get_meta(conn, "sweep_cursor")
    assert 0 < first < 12 and cursor
    fd = real(repo)  # no lock is held between passes (or folders)
    assert fd is not None
    import os

    os.close(fd)
    total = first
    for _ in range(40):
        total += repo._sweep_objects(until=next(ticks) + 4)
    assert total == 12 and repo._object(sha("keep\n")).is_file()  # every orphan went, the committed object stayed


def test_a_generation_whose_history_was_collected_is_refused_not_read_with_holes(base):
    repo = mk(base)
    repo.store([e("a.py", "a1\n"), e("b.py", "b1\n")])
    repo.commit()
    g1 = repo.generation()
    repo.store([e("a.py", "a2\n")])
    repo.commit()  # nothing holds g1: the version of a.py that was live at it is collected
    with pytest.raises(store.StoreError) as exc:
        list(repo.snapshot_entries(g1))
    assert exc.value.reason == "generation_collected"
    assert set(read_at(repo, repo.generation())) == {"a.py", "b.py"}  # the current generation is always readable


def test_a_lease_that_ran_out_does_not_keep_a_generation_readable(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.py", "a1\n")])
    repo.commit()
    lease, g = repo.pin_lease(60)
    repo.store([e("a.py", "a2\n")])
    repo.commit()
    assert read_at(repo, g) == {"a.py": (sha("a1\n"), 3)}  # held
    clock = [time.time() + 3600]
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    repo.store([e("a.py", "a3\n")])
    repo.commit()  # the lease is past its end: collected at this commit
    with pytest.raises(store.StoreError) as exc:
        list(repo.snapshot_entries(g))
    assert exc.value.reason == "generation_collected"


def test_the_horizon_is_recorded_after_a_rederivation_too(base):
    repo = mk(base)
    repo.store([e("a.py", "a1\n")])
    repo.commit()
    g_old = repo.generation()
    prior = earlier(base)
    prior.store([{"path": "a.py", "sha256": sha("a2\n"), "content": "a2\n"}])
    prior.commit()
    again = reopen(base)
    again.manifest()
    with pytest.raises(store.StoreError):
        list(again.snapshot_entries(g_old))  # what the earlier release changed cannot be reproduced at an older generation
    assert read_at(again, again.generation()) == {"a.py": (sha("a2\n"), 3)}


def test_repair_has_a_share_of_the_janitor_slice_of_its_own(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.py", "keep\n")])
    repo.commit()
    repo._object(sha("keep\n")).unlink()  # a committed object that is gone
    monkeypatch.setattr(store, "JANITOR_MIN_SLICE_SECONDS", 0.01)
    monkeypatch.setattr(store.Repo, "_sweep_objects", lambda self, until: (time.sleep(0.05), 0)[1])  # a sweep that uses more than its share
    repo.janitor()
    assert repo._object(sha("keep\n")).is_file()  # repair still ran: it does not wait for what the sweep leaves of the slice


def test_a_repair_pass_that_runs_out_of_its_share_resumes_where_it_stopped(base, monkeypatch):
    repo = mk(base)
    repo.store([e(f"f{i}.py", f"{i}\n") for i in range(6)])
    repo.commit()
    for i in range(6):
        repo._object(sha(f"{i}\n")).unlink()

    def clock():
        if sys._getframe(1).f_code.co_name == "_take":  # taking the repository lock is not the pass's own work
            return 0
        return 5  # the share is gone after the first row each pass

    monkeypatch.setattr(store, "_monotonic", clock)
    fixed = [repo.repair_objects(until=1) for _ in range(8)]
    assert sum(fixed) == 6 and all(n <= 1 for n in fixed)


def test_a_collection_that_lands_between_the_horizon_and_the_page_does_not_leave_holes(base, monkeypatch):
    repo = mk(base)
    repo.store([e("a.py", "a1\n"), e("b.py", "b1\n")])
    repo.commit()
    lease, g1 = repo.pin_lease(3600)
    repo.store([e("a.py", "a2\n")])
    repo.commit()
    real = ManifestDB.snapshot_page

    def collect_first(conn, g, after, page):
        monkeypatch.setattr(ManifestDB, "snapshot_page", real)
        repo.release_lease(lease)  # nothing holds g1 now: the collection takes the version of a.py that was live at it
        repo.gc_history(repo._db())  # lands after the reader looked at the horizon
        return real(conn, g, after, page)

    monkeypatch.setattr(ManifestDB, "snapshot_page", staticmethod(collect_first))
    got = {}
    try:
        for p, s, _size, _m in repo.snapshot_entries(g1):
            got[p] = s  # noqa: PERF403 - what was yielded before the refusal is kept
    except store.StoreError as exc:
        assert exc.reason == "generation_collected"  # refused later is fine
    assert got == {"a.py": sha("a1\n"), "b.py": sha("b1\n")}  # what was yielded is the whole generation, never a page with a hole


def test_a_repository_made_again_at_the_same_path_gets_its_own_generations(base):
    repo = mk(base)
    repo.store([e("a.py", "a1\n")])
    repo.commit()
    assert repo.destroy()
    again = mk(base)
    again.store([e("a.py", "a1\n")])
    again.commit()
    again.store([e("a.py", "a2\n")])
    again.commit()
    assert again.generation() == again.meta().get("generation") == 2


def test_an_earlier_release_that_writes_while_this_process_is_running_is_noticed_by_the_next_call(base):
    """A rolling restart: this process opened the repository, and an earlier release (still serving) writes to it afterwards. The check for an
    earlier writer is made on every call, not once per process, so the leased generation is never read as another content."""
    repo = mk(base)
    repo.store([e("a.cc", "a1\n"), e("b.cc", "b1\n")])
    repo.commit()
    g1 = repo.generation()
    lease, _ = repo.pin_lease(3600)
    assert {p: s for p, (s, _) in read_at(repo, g1).items()}["a.cc"] == sha("a1\n")
    old = earlier(base)
    old.store([e("a.cc", "a2\n")])
    old.commit()
    with pytest.raises(store.StoreError, match="generation_collected"):  # not a silent read of a2 as generation g1
        read_at(repo, g1)
    assert repo.renew_lease(lease, 60) is False  # the lease on it is gone: a sync that held it deletes nothing
    repo.store([e("b.cc", "b2\n")])
    repo.commit()
    snap = read_at(repo, repo.generation())
    assert snap["a.cc"][0] == sha("a2\n") and snap["b.cc"][0] == sha("b2\n") and repo.generation() > g1


def test_an_earlier_release_that_writes_between_the_check_and_the_write_is_noticed_inside_the_write(base, monkeypatch):
    """The check is also made in the write transaction itself, on the connection that holds the write lock, so an earlier writer that lands after the
    call's own check and before its write cannot be written over silently."""
    repo = mk(base)
    repo.store([e("a.cc", "a1\n"), e("b.cc", "b1\n")])
    repo.commit()
    g1 = repo.generation()
    lease, _ = repo.pin_lease(3600)
    real_db = store.Repo._db
    fired = []

    def db_then_old_writer(self, **kw):
        db = real_db(self, **kw)  # this call's own check has passed
        if not fired:
            fired.append(1)
            old = earlier(base)  # the earlier release, still serving, writes now
            old.store([e("a.cc", "a2\n")])
            old.commit()
        return db

    monkeypatch.setattr(store.Repo, "_db", db_then_old_writer)
    renewed = repo.renew_lease(lease, 60)  # a write made outside the repository's file lock (a sync's timer): the older writer lands after the check
    monkeypatch.undo()
    assert fired and renewed is False  # the lease was deleted by the re-derivation inside the write: the sync that holds it deletes nothing
    with pytest.raises(store.StoreError, match="generation_collected"):
        read_at(repo, g1)
    repo.store([e("b.cc", "b2\n")])
    repo.commit()
    snap = read_at(repo, repo.generation())
    assert snap["a.cc"][0] == sha("a2\n") and snap["b.cc"][0] == sha("b2\n")


def test_a_snapshot_page_raises_no_deprecation_warning(base):
    """Numbered placeholders with a tuple are an error from Python 3.14 and a warning on every page before it."""
    import warnings

    repo = mk(base)
    repo.store([e("a.py", "a\n"), e("b.py", "b\n")])
    repo.commit()
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert [p for p, *_ in repo.snapshot_entries(repo.generation())] == ["a.py", "b.py"]
