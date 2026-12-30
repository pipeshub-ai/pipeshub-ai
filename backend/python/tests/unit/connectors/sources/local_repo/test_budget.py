"""What a push may take from the volume: live free space, the bytes the store already holds, and a reserve derived from the other writers."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib

import pytest

from app.connectors.sources.local_repo import budget, store

KEY = "repo-key-0001"
GIB = 1024**3


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    r = store.Repo("org1", "user1", KEY, base=tmp_path)
    r.save_meta(name="x")
    return r


def volume(monkeypatch, *, available: int, used: int, total: int = 100 * GIB):
    state = {"available": available, "used": used}
    monkeypatch.setattr(budget, "statvfs", lambda path: (state["available"], state["used"], total))
    return state


def put(repo, **files):
    return repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


def test_a_push_the_volume_cannot_take_without_eating_the_reserve_is_refused_with_a_reason(repo, monkeypatch):
    volume(monkeypatch, available=3 * 1024 * 1024, used=50 * GIB)  # 3 MiB free; the largest step alone (1 MiB file + 4 MiB checkpoint) is more
    stored, rejected = put(repo, **{"a.py": "a = 1\n"})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]
    assert repo.manifest() == {}  # nothing was recorded for it


def test_a_nearly_full_volume_takes_a_swap_of_an_unshared_staged_object_but_not_a_new_file(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n"})
    state["available"] = 1024  # the volume is now full, below even the reserve
    stored, rejected = put(repo, **{"a.py": "v = 1\n"})  # the same bytes again: its object is held, nothing new is written
    assert stored == ["a.py"] and rejected == []
    stored, rejected = put(repo, **{"a.py": "v = 2\n"})  # a swap of an object no other row names: the old one goes, so it needs no more room
    assert stored == ["a.py"] and rejected == []
    _, rejected = put(repo, **{"c.py": "new file\n"})  # a new file does need one
    assert rejected == [{"path": "c.py", "reason": "insufficient_space"}]


def test_the_free_space_is_read_under_the_store_lock_with_the_promises_of_the_others(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    held = {"now": False}
    real_lock = budget.store_lock
    real_budget = store.Repo._budget_now

    from contextlib import contextmanager

    @contextmanager
    def tracked(base, wait=60.0):
        with real_lock(base, wait):
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    seen: list[bool] = []
    monkeypatch.setattr(budget, "store_lock", tracked)
    monkeypatch.setattr(store.Repo, "_budget_now", lambda self: seen.append(held["now"]) or real_budget(self))
    put(repo, **{"a.py": "a = 1\n"})
    assert seen and all(seen)  # a batch that finished between the read and the lock would otherwise be counted twice


def test_the_budget_does_not_shrink_as_the_repository_grows(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    before = repo.budget().budget
    put(repo, **{f"f{i}.py": f"{i}" + "x" * 5000 for i in range(20)})
    state["available"] -= 20 * 8192  # what the files took from the volume
    after = repo.budget()
    assert after.terms["ownHeld"] == 20 * 8192 and after.budget >= before - 4096  # held bytes are added back: the repository's size is not charged twice


def test_a_push_does_not_move_the_others_estimate_because_held_bytes_are_counted_physically(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    repo.budget()
    put(repo, **{f"f{i}.py": f"{i}" + "x" * 100 for i in range(50)})  # 50 small files: 4 KiB each on disk, 100 bytes logically
    state["used"] += 50 * 4096
    state["available"] -= 50 * 4096
    terms = repo.budget().terms
    assert terms["others"] == 10 * GIB  # the store's own block overhead is not "other writers growing"


def test_the_reserve_follows_the_growth_of_the_other_writers_and_the_largest_step(tmp_path, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    kw = {"base": tmp_path, "repo_dir_name": "o/u/r", "own_physical": 0, "pending_bytes": 1000, "ingest_rate": 10.0, "largest_file": 1024 * 1024,
          "dir_count": 0, "physical_of": lambda p: 0}
    first = budget.compute(now=1000.0, **kw)
    assert first.terms["source"] == "bootstrap" and first.reserve == 1024 * 1024 + budget.CHECKPOINT_BYTES  # only the largest step is known
    state["used"] += 100 * 1024 * 1024  # another writer took 100 MiB in 60 s
    second = budget.compute(now=1060.0, **kw)
    assert second.terms["source"] == "observed" and second.terms["swing"] == 100 * 1024 * 1024
    rate = 100 * 1024 * 1024 / 60
    assert second.reserve == int(max(100 * 1024 * 1024, rate * 100) + 1024 * 1024 + budget.CHECKPOINT_BYTES)  # swing beats rate x (1000 B at 10 B/s)


def test_a_dedicated_volume_reserves_only_the_largest_step(tmp_path, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    kw = {"base": tmp_path, "repo_dir_name": "o/u/r", "own_physical": 0, "pending_bytes": 10**9, "ingest_rate": 1.0, "largest_file": 1024 * 1024,
          "dir_count": 0, "physical_of": lambda p: 0}
    budget.compute(now=1000.0, **kw)
    stable = budget.compute(now=2000.0, **kw)  # others did not move
    assert stable.terms["swing"] == 0 and stable.reserve == 1024 * 1024 + budget.CHECKPOINT_BYTES


def test_the_summary_is_a_cache_that_is_rebuilt_from_the_repositories_when_it_is_damaged(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{f"f{i}.py": f"{i}" + "x" * 10 for i in range(5)})
    base = repo.dir.parents[2]
    name = str(repo.dir.relative_to(base))
    assert budget.read_summary(base, store._physical_of)[name] == 5 * 4096
    (base / budget.SUMMARY).write_text("{not json")
    assert budget.read_summary(base, store._physical_of)[name] == 5 * 4096  # rebuilt from the database
    (base / budget.SUMMARY).write_text('{"repos": {"%s": 1}, "total": 1, "sum": "wrong"}' % name)
    assert budget.read_summary(base, store._physical_of)[name] == 5 * 4096  # a checksum that does not match is not believed


def test_a_removed_repository_leaves_the_summary(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "a\n"})
    base = repo.dir.parents[2]
    name = str(repo.dir.relative_to(base))
    repo.destroy()
    assert name not in budget.read_summary(base, store._physical_of)


def test_the_stock_byte_quotas_are_a_share_of_the_volumes_capacity_and_an_operator_can_raise_them(monkeypatch, tmp_path):
    for env in ("PIPESHUB_LOCAL_REPO_MAX_FILES", "PIPESHUB_LOCAL_REPO_MAX_TOTAL_BYTES", "PIPESHUB_LOCAL_REPO_MAX_USER_BYTES"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path / "one"))
    monkeypatch.setattr(budget, "statvfs", lambda path: (10 * 1024**4, 0, 1024 * GIB))  # a volume of 1 TiB
    lim = store.limits()
    assert lim["maxUserBytes"] == 256 * GIB and lim["maxTotalBytes"] == 1024 * GIB // 10 and lim["maxFiles"] == store.UNLIMITED
    assert lim["maxUserBytes"] < 1024 * GIB  # one token cannot take the volume
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_MAX_USER_BYTES", str(900 * GIB))
    assert store.limits()["maxUserBytes"] == 900 * GIB


def test_the_derived_quotas_are_taken_once_at_startup_for_a_store(monkeypatch, tmp_path):
    for env in ("PIPESHUB_LOCAL_REPO_MAX_TOTAL_BYTES", "PIPESHUB_LOCAL_REPO_MAX_USER_BYTES"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path / "two"))
    monkeypatch.setattr(budget, "statvfs", lambda path: (0, 0, 100 * GIB))
    first = store.limits()["maxUserBytes"]
    monkeypatch.setattr(budget, "statvfs", lambda path: (0, 0, 200 * GIB))  # the volume grows: the figure does not change under a running process
    assert store.limits()["maxUserBytes"] == first == 25 * GIB


def test_pending_bytes_come_from_the_diff_and_are_cleared_at_the_commit(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    repo.diff([{"path": "a.py", "sha256": sha("a" * 100), "size": 100}, {"path": "b.py", "sha256": sha("b" * 50), "size": 50}], False, [])
    assert repo.budget().terms["remainingSeconds"] == 0.0  # no ingest rate yet: nothing to divide by
    with repo._db().read() as conn:
        assert store.ManifestDB.get_meta(conn, "pending_upload_bytes") == "150"
    put(repo, **{"a.py": "a" * 100})
    with repo._db().read() as conn:
        assert store.ManifestDB.get_meta(conn, "pending_upload_bytes") == "50"
    status = repo.request_commit()
    repo.wait_commit(status["epoch"], 30)
    with repo._db().read() as conn:
        assert store.ManifestDB.get_meta(conn, "pending_upload_bytes") == "0"


def test_the_registration_budget_is_read_under_the_store_lock(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    held = {"now": False}
    real_lock = budget.store_lock

    from contextlib import contextmanager

    @contextmanager
    def tracked(base, wait=60.0):
        with real_lock(base, wait):
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    seen: list[bool] = []
    real_compute = budget.compute
    monkeypatch.setattr(budget, "store_lock", tracked)
    monkeypatch.setattr(budget, "compute", lambda **kw: seen.append(held["now"]) or real_compute(**kw))
    repo.budget()  # what the registration reply and the status call
    assert seen == [True]  # it samples into files every writer shares


def test_writers_of_the_shared_budget_files_do_not_collide_on_a_temporary_file(tmp_path):
    import threading

    errors: list[BaseException] = []

    def hammer(n):
        try:
            for i in range(60):
                budget.write_summary(tmp_path, {f"o/u/r{n}": i})
                budget.sample_others(tmp_path, i, 1000.0 + i * 100 + n)
                budget.write_reservation(tmp_path, f"o/u/r{n}", i, now=1000.0)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []  # one fixed temporary name made a rename lose the file another writer had just renamed


def test_a_grant_is_kept_alive_by_a_slow_batch_and_expires_for_a_dead_one(tmp_path):
    budget.write_reservation(tmp_path, "o/u/slow", 5000, now=1000.0)
    budget.write_reservation(tmp_path, "o/u/dead", 7000, now=1000.0)
    budget.renew_reservation(tmp_path, "o/u/slow", now=1000.0 + budget.RESERVATION_TTL_SECONDS - 10)
    later = 1000.0 + budget.RESERVATION_TTL_SECONDS + 20
    assert budget.reserved_by_others(tmp_path, "o/u/other", now=later) == 5000  # the dead one stopped counting, the slow one did not


def test_a_batch_whose_rows_are_committed_is_not_reported_failed_when_the_summary_cannot_be_updated(repo, monkeypatch):
    import errno

    volume(monkeypatch, available=40 * GIB, used=10 * GIB)

    def full(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(budget, "set_repo_bytes", full)
    stored, rejected = put(repo, **{"a.py": "a = 1\n"})
    assert stored == ["a.py"] and rejected == []  # the rows were committed: the client must not be told "not changed"
    assert "a.py" in repo.manifest()


def test_a_file_that_replaces_an_ancestor_file_does_not_hand_its_bytes_to_the_batch(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a": "x = 1\n"})
    reserve = repo.budget().reserve
    state["available"] = reserve + 4096  # room for exactly one more block
    stored, rejected = put(repo, **{"a/b.py": "b = 1\n", "c.py": "c = 1\n"})
    # a/b.py takes the one block; the block of the file "a" is still on the disk, so it is not room for c.py
    assert stored == ["a/b.py"] and rejected == [{"path": "c.py", "reason": "insufficient_space"}]


def test_the_same_bytes_again_for_a_committed_file_cost_nothing_because_a_committed_row_keeps_its_object(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    big = "x = 1\n" * 200_000  # about 1.2 MB
    put(repo, **{"a.py": big})
    repo.commit()
    state["available"] = 1024
    stored, rejected = put(repo, **{"a.py": big})
    assert stored == ["a.py"] and rejected == []  # its object is held: no new object is written on a full volume


def test_a_ledger_of_grants_that_cannot_be_read_admits_nothing_until_it_can(repo, monkeypatch, tmp_path):
    import os
    import time

    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    ledger = tmp_path / budget.RESERVATIONS
    ledger.write_text("{not json")  # damaged, and recent: the grants it held may still be in force
    with pytest.raises(store.StoreError) as exc:
        put(repo, **{"a.py": "a = 1\n"})
    assert exc.value.reason == "repository_busy" and repo.manifest() == {}
    old = time.time() - budget.RESERVATION_TTL_SECONDS - 10
    os.utime(ledger, (old, old))  # every grant it could have held has expired: it is safe to start again
    assert put(repo, **{"a.py": "a = 1\n"})[0] == ["a.py"]
    ledger.unlink()
    assert put(repo, **{"b.py": "b = 1\n"})[0] == ["b.py"]  # a missing ledger is empty


def test_a_replacement_by_bytes_already_held_adds_no_room_for_the_rest_of_the_batch(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "a" * 8000, "b.py": "b" * 100})  # a.py holds two blocks; b.py's object is one
    state["available"] = repo.budget().reserve  # no room at all above the reserve
    stored, rejected = put(repo, **{"a.py": "b" * 100, "c.py": "c" * 100})
    assert stored == ["a.py"] and rejected == [{"path": "c.py", "reason": "insufficient_space"}]  # a.py's old object is still on the disk


def test_the_registration_budget_reads_the_repository_before_it_takes_the_store_lock(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    held = {"now": False}
    real_lock = budget.store_lock

    from contextlib import contextmanager

    @contextmanager
    def tracked(base, wait=60.0):
        with real_lock(base, wait):
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    seen: list[bool] = []
    real_inputs = store.Repo._budget_inputs
    monkeypatch.setattr(budget, "store_lock", tracked)
    monkeypatch.setattr(store.Repo, "_budget_inputs", lambda self: seen.append(held["now"]) or real_inputs(self))
    repo.budget()
    assert seen == [False]  # the repository lock comes before the store lock: an upload holds the one and waits for the other


def test_a_sample_cache_with_a_count_that_cannot_be_one_is_rebuilt(tmp_path):
    (tmp_path / budget.SAMPLES).write_text("[[1000.0, 1e999]]")
    assert budget.sample_others(tmp_path, 5, 1000.0) == [(1000.0, 5)]


def test_a_grant_record_that_is_not_a_pair_is_a_retryable_refusal_not_a_crash(tmp_path):
    (tmp_path / budget.RESERVATIONS).write_text('{"o/u/r": {"a": 1}}')
    with pytest.raises(budget.LedgerUnreadable):
        budget.reserved_by_others(tmp_path, "o/u/other")


def test_a_committed_row_whose_object_is_gone_is_not_admitted_free_on_a_full_volume(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    big = "x = 1\n" * 200_000
    put(repo, **{"a.py": big})
    repo.commit()
    repo._object(sha(big)).unlink()  # lost to damage or an operator: the row still names it
    state["available"] = 1024
    stored, rejected = put(repo, **{"a.py": big})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]  # it would write the whole object again


def test_the_copies_a_build_admits_are_those_of_its_snapshot_not_of_rows_changed_since(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    big = "x = 1\n" * 200_000
    put(repo, **{"a.py": big, "b.py": big, "c.py": big})  # three paths share one object: committing them makes two more files of it
    real = store.Repo._admit_copies

    def admit(self, snap):
        repo.diff([], False, ["b.py", "c.py"])  # lands after the snapshot: the build still copies all three
        state["available"] = 1024
        return real(self, snap)

    monkeypatch.setattr(store.Repo, "_admit_copies", admit)
    with pytest.raises(store.StoreError) as exc:
        repo.commit()
    assert exc.value.reason == "insufficient_space"


def test_the_volume_summary_follows_the_counter_after_a_commit(repo, monkeypatch):
    volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    big = "x = 1\n" * 200_000
    put(repo, **{f"p{i}.py": big for i in range(4)})  # four paths of one object: held once while staged, four files once committed
    repo.commit()
    base = repo.dir.parents[2]
    with repo._db().read() as conn:
        held = int(store.ManifestDB.get_meta(conn, "physical_bytes"))
    assert budget.read_summary(base, store._physical_of)[str(repo.dir.relative_to(base))] == held


def test_two_builds_cannot_both_be_promised_the_room_only_one_of_them_has(repo, tmp_path, monkeypatch):
    from types import SimpleNamespace

    other = store.Repo("org1", "user1", "repo-key-0002", base=tmp_path)
    other.save_meta(name="y")
    monkeypatch.setattr(store.ManifestDB, "commit_growth", staticmethod(lambda conn: 80 * 1024 * 1024))  # each build is about to make 80 MiB of copies
    monkeypatch.setattr(store.Repo, "_budget_now", lambda self: SimpleNamespace(available=100 * 1024 * 1024, reserve=0))  # and the volume has 100 MiB
    assert repo._admit_copies(None) == 80 * 1024 * 1024  # the first is promised its room, and the promise is on the ledger
    with pytest.raises(store.StoreError) as exc:
        other._admit_copies(None)  # the second cannot be: the room is spoken for although nothing is written yet
    assert exc.value.reason == "insufficient_space"
    repo._release_copies()
    assert other._admit_copies(None) == 80 * 1024 * 1024  # once the first has ended, the room is there again
    other._release_copies()


def test_a_summary_count_that_is_not_a_number_is_rebuilt_not_a_crash(tmp_path):
    (tmp_path / budget.SUMMARY).write_text('{"repos": {"o/u/r": 1e999}, "sum": "x", "total": 0}')
    assert budget.read_summary(tmp_path, lambda p: 0) == {}  # rebuilt from the (empty) store


@pytest.mark.parametrize("record", ['{"o/u/r": [1e999, 5.0]}', '{"o/u/r": [5.0, 1e999]}', '{"o/u/r": [-1, 5.0]}'])
def test_a_grant_that_is_not_a_finite_amount_at_a_finite_time_is_a_damaged_ledger(tmp_path, record):
    (tmp_path / budget.RESERVATIONS).write_text(record)
    with pytest.raises(budget.LedgerUnreadable):
        budget.reserved_by_others(tmp_path, "o/u/other")


def test_a_build_is_not_promised_room_its_own_repositorys_upload_grant_already_holds(repo, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(store.ManifestDB, "commit_growth", staticmethod(lambda conn: 80 * 1024 * 1024))
    monkeypatch.setattr(store.Repo, "_budget_now", lambda self: SimpleNamespace(available=100 * 1024 * 1024, reserve=0))
    base = repo.dir.parents[2]
    budget.write_reservation(base, str(repo.dir.relative_to(base)), 80 * 1024 * 1024)  # an upload of this repository is promised 80 MiB
    with pytest.raises(store.StoreError) as exc:
        repo._admit_copies(None)  # 80 + 80 MiB against 100: the upload's promise counts for the build too
    assert exc.value.reason == "insufficient_space"


def test_a_builds_promise_is_lowered_by_the_bytes_copied_not_by_the_share_of_rows_placed(repo, monkeypatch):
    import time

    monkeypatch.setattr(budget, "statvfs", lambda path: (40 * GIB, 10 * GIB, 100 * GIB))
    repo.store([{"path": f"a/{j:05d}.py", "sha256": sha(f"v{j}\n"), "content": f"v{j}\n"} for j in range(40)])  # committed rows sort first: they cost nothing, and placing them must not lower the promise
    repo.commit()
    big = "x" * (1024 * 1024)
    repo.store([{"path": f"z/{k}.py", "sha256": sha(big), "content": big} for k in range(3)])  # three copies, placed last in path order
    base, grant = repo._build_grant()
    held_at_copy = []
    real = store.Repo._place

    def place(self, src, dest, *, own_inode):
        before = budget._read_reservations(base, time.time()).get(grant, [0])[0]
        made = real(self, src, dest, own_inode=own_inode)
        if made:
            held_at_copy.append(before)
        return made

    monkeypatch.setattr(store.Repo, "_place", place)
    clock = iter(range(0, 10**9, 11))  # eleven seconds between any two readings: no progress report is throttled away
    monkeypatch.setattr(store, "_monotonic", lambda: next(clock))
    repo.commit()
    assert held_at_copy == [2 * 1024 * 1024, 1024 * 1024], held_at_copy  # two copies: promised in full at the first, lowered by exactly the bytes the first took
    assert held_at_copy and all(held >= (len(held_at_copy) - k) * 1024 * 1024 for k, held in enumerate(held_at_copy)), held_at_copy  # what is still to be copied stays promised
    assert budget.reserved_by_others(base, "someone-else") == 0  # and the promise is cleared when the build ends


def test_a_crashed_builds_promise_is_cleared_when_the_next_build_needs_no_copies(repo, monkeypatch):
    base, grant = repo._build_grant()
    budget.write_reservation(base, grant, 80 * 1024 * 1024)  # left by a build whose process died
    monkeypatch.setattr(store.ManifestDB, "commit_growth", staticmethod(lambda conn: 0))
    assert repo._admit_copies(None) == 0
    assert budget.reserved_by_others(base, "someone-else") == 0
