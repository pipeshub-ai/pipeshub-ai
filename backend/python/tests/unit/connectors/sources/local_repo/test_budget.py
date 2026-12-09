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


def test_a_nearly_full_volume_takes_the_same_content_again_but_not_a_replacement_that_needs_a_new_object(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n"})
    state["available"] = 1024  # the volume is now full, below even the reserve
    stored, rejected = put(repo, **{"a.py": "v = 1\n"})  # the same bytes again: its object is held, nothing new is written
    assert stored == ["a.py"] and rejected == []
    # a different content of the same size writes a new object, and the old one stays until the janitor reclaims it: it is not free
    stored, rejected = put(repo, **{"a.py": "v = 2\n"})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]
    _, rejected = put(repo, **{"c.py": "new file\n"})  # a new file needs one as well
    assert rejected == [{"path": "c.py", "reason": "insufficient_space"}]
    state["available"] = 40 * GIB
    assert put(repo, **{"a.py": "v = 2\n"})[0] == ["a.py"]  # with room, the replacement goes through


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
    put(repo, **{f"f{i}.py": f"{i:04d}" + "x" * 4996 for i in range(20)})  # twenty different contents: twenty objects of two blocks
    state["available"] -= 20 * 8192  # what the files took from the volume
    after = repo.budget()
    assert after.terms["ownHeld"] == 20 * 8192 and after.budget >= before - 4096  # held bytes are added back: the repository's size is not charged twice


def test_a_push_does_not_move_the_others_estimate_because_held_bytes_are_counted_physically(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    repo.budget()
    put(repo, **{f"f{i}.py": f"{i:02d}" + "x" * 98 for i in range(50)})  # 50 small files, all different: 4 KiB each on disk, 100 bytes logically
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
    put(repo, **{f"f{i}.py": "x" * 10 for i in range(5)})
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


def test_a_committed_row_whose_object_was_removed_gets_no_credit_for_a_full_volume(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "v = 1\n"})
    repo.commit()  # the commit removes the staged object: nothing is held to reuse
    state["available"] = 1024
    stored, rejected = put(repo, **{"a.py": "v = 1\n"})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]  # it would write a new object


def test_a_file_that_replaces_an_ancestor_file_does_not_hand_its_bytes_to_the_batch(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a": "x = 1\n"})
    reserve = repo.budget().reserve
    state["available"] = reserve + 4096  # room for exactly one more block
    stored, rejected = put(repo, **{"a/b.py": "b = 1\n", "c.py": "c = 1\n"})
    # a/b.py takes the one block; the block of the file "a" is still on the disk, so it is not room for c.py
    assert stored == ["a/b.py"] and rejected == [{"path": "c.py", "reason": "insufficient_space"}]


def test_the_same_bytes_again_for_a_committed_1_2_mb_file_are_refused_on_a_full_volume(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    big = "x = 1\n" * 200_000  # about 1.2 MB
    put(repo, **{"a.py": big})
    repo.commit()  # a committed row holds no object of its own
    state["available"] = 1024
    stored, rejected = put(repo, **{"a.py": big})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]  # it would write the whole file again


def test_a_missing_row_s_recovery_upload_is_not_admitted_free_on_a_full_volume(repo, monkeypatch):
    state = volume(monkeypatch, available=40 * GIB, used=10 * GIB)
    put(repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    repo.commit()
    (repo.current_tree() / "a.py").unlink()
    repo.commit()  # a.py has a committed row and no file: it becomes missing
    state["available"] = 1024
    stored, rejected = put(repo, **{"a.py": "a = 1\n"})
    assert stored == [] and rejected == [{"path": "a.py", "reason": "insufficient_space"}]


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
