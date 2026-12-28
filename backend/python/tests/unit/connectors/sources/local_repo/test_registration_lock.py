"""``store.registration_lock`` and the removal made under it (the route's and the deletion cleanup's answers are in the route tests)."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import fcntl
import gc
import logging
import os
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.local_repo import budget, cleanup, store
from tests.support.descriptors import open_under
from tests.support.eventually import until

if TYPE_CHECKING:
    from pathlib import Path

KEY = "repo-key-0001"


@pytest.fixture
def repo(tmp_path, monkeypatch) -> store.Repo:
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    return store.Repo("org1", "u1", KEY)


def _lock_file(repo: store.Repo) -> Path:
    return repo.dir.parent.parent / ".u1.register.lock"


def _free(path: Path) -> bool:
    """Whether another process could take the lock of ``path`` now."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


@contextlib.contextmanager
def _held(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _watch_waits(monkeypatch) -> threading.Event:
    """Set when something meets a held file lock."""
    met, real = threading.Event(), fcntl.flock

    def flock(fd, operation):
        try:
            return real(fd, operation)
        except BlockingIOError:
            met.set()
            raise

    monkeypatch.setattr(fcntl, "flock", flock)
    return met


async def test_a_held_lock_is_repository_busy_when_the_wait_runs_out_and_free_again_after(repo):
    async with store.registration_lock(repo.dir.parent, 1):
        assert not _free(_lock_file(repo))
        with pytest.raises(store.StoreError) as refused:
            async with store.registration_lock(repo.dir.parent, 0.1):
                pass
        assert refused.value.reason == "repository_busy"
    assert _free(_lock_file(repo))


async def test_one_users_lock_does_not_hold_another_users(repo):
    other = store.Repo("org1", "u2", KEY)
    async with store.registration_lock(repo.dir.parent, 1), store.registration_lock(other.dir.parent, 0):
        pass


async def test_a_lock_file_replaced_before_the_flock_is_taken_again(repo, monkeypatch):
    """An org purge removes the file a waiter has just opened: a lock on that file excludes nobody, so the waiter takes the new one."""
    path, real, replaced = _lock_file(repo), fcntl.flock, []

    def flock(fd, operation):
        if operation & fcntl.LOCK_EX and not replaced:
            replaced.append(True)
            path.unlink()
        return real(fd, operation)

    monkeypatch.setattr(fcntl, "flock", flock)
    async with store.registration_lock(repo.dir.parent, 5):
        assert replaced and not _free(path)


async def test_a_waiter_whose_org_folder_is_purged_takes_the_lock_of_the_new_folder(repo, monkeypatch):
    met = _watch_waits(monkeypatch)
    org = repo.dir.parent.parent

    async def wait_for_it() -> bool:
        async with store.registration_lock(repo.dir.parent, 10):
            return not _free(_lock_file(repo))

    with _held(_lock_file(repo)):
        waiter = asyncio.create_task(wait_for_it())
        assert await until(met.is_set)
        shutil.rmtree(org)
    assert await waiter is True


async def test_the_lock_is_unlocked_not_only_closed(repo, monkeypatch):
    """A child forked while it is held shares the open file: closing this process's descriptor alone would leave it locked."""
    real, held = fcntl.flock, []

    def flock(fd, operation):
        out = real(fd, operation)
        if operation & fcntl.LOCK_EX:
            held.append(fd)
        return out

    monkeypatch.setattr(fcntl, "flock", flock)
    async with store.registration_lock(repo.dir.parent, 1):
        copy = os.dup(held[-1])
    try:
        monkeypatch.undo()
        assert _free(_lock_file(repo))
    finally:
        os.close(copy)


async def test_waiting_holds_no_executor_thread(repo, monkeypatch):
    """The holder's own store calls need the default executor: waiters parked in its threads would starve it."""
    met = _watch_waits(monkeypatch)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(pool)

    async def wait_for_it() -> None:
        async with store.registration_lock(repo.dir.parent, 20):
            pass

    with _held(_lock_file(repo)):
        waiters = [asyncio.create_task(wait_for_it()) for _ in range(2)]
        assert await until(met.is_set)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 5) == "ran"
    await asyncio.gather(*waiters)


async def test_the_lock_holds_across_event_loops(repo, monkeypatch):
    """The deletion cleanup may run on another event loop than the routes."""
    met, got = _watch_waits(monkeypatch), []

    async def take() -> None:
        async with store.registration_lock(repo.dir.parent, 10):
            got.append(True)

    async with store.registration_lock(repo.dir.parent, 1):
        other = threading.Thread(target=lambda: asyncio.run(take()))
        other.start()
        assert await until(met.is_set)
        assert got == []
    assert await until(lambda: got == [True])
    other.join(10)


async def test_a_cancelled_removal_keeps_the_lock_until_the_removal_has_finished(repo):
    repo.save_meta(name="x", connectorId="c1")
    inside, finish, done = threading.Event(), threading.Event(), []

    def removal() -> None:
        inside.set()
        assert finish.wait(20)
        done.append(True)

    task = asyncio.create_task(store.remove_under_registration_lock(repo, removal))
    assert await until(inside.is_set)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # a second cancellation does not free it either
    await asyncio.sleep(0)
    assert not task.done() and not _free(_lock_file(repo))
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done == [True] and _free(_lock_file(repo))


async def test_a_removal_of_a_folder_that_is_gone_takes_no_lock_and_still_forgets_the_repository(repo, monkeypatch, tmp_path):
    forgotten, called = [], []
    monkeypatch.setattr(budget, "forget_repo", lambda base, name, physical_of: forgotten.append(name))
    with store._builds_guard:
        store._orphans[str(repo.dir)] = []
    assert await store.remove_under_registration_lock(repo, lambda: called.append(True)) is True
    assert called == []  # a registration that makes the folder a moment later is not removed
    assert list(tmp_path.rglob("*.register.lock")) == [] and not repo.dir.parent.exists()
    assert forgotten == [str(repo.dir.relative_to(tmp_path))] and str(repo.dir) not in store._orphans


async def test_a_folder_that_cannot_be_followed_is_not_taken_for_gone(repo):
    """A link that loops is there but does not "exist": the removal runs, and says it could not remove it."""
    repo.dir.parent.mkdir(parents=True)
    repo.dir.symlink_to(repo.dir)
    with pytest.raises(store.StoreError) as failed:
        await store.remove_under_registration_lock(repo, repo.destroy)
    assert failed.value.reason == "remove_failed" and repo.dir.is_symlink()


async def test_the_deletion_cleanup_gives_up_after_its_own_wait_and_leaves_the_files(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "EVENT_LOCK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(store, "REGISTRATION_LOCK_WAIT_SECONDS", 120)
    config = SimpleNamespace(get_config=AsyncMock(return_value={"sync": {store.REPO_KEY: KEY}}))
    with _held(_lock_file(repo)):
        removed = await asyncio.wait_for(cleanup.remove_mirror(config, logging.getLogger("t"), "org1", "u1", "c1"), 20)
    assert removed is False and repo.exists()
    assert await cleanup.remove_mirror(config, logging.getLogger("t"), "org1", "u1", "c1") is True and not repo.dir.exists()


async def test_a_removal_that_waits_for_its_repository_leaves_the_users_lock_free(repo):
    """A commit of one repository holds its lock: the removal of it waits, and another repository of the user is registered meanwhile."""
    repo.save_meta(name="x", connectorId="c1")
    committing, committed = threading.Event(), threading.Event()

    def commit() -> None:
        with repo._lock:
            committing.set()
            committed.wait(20)

    writer = threading.Thread(target=commit)
    writer.start()
    try:
        assert await asyncio.to_thread(committing.wait, 10)
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        for _ in range(5):
            async with store.registration_lock(repo.dir.parent, 5):
                pass
            await asyncio.sleep(0.02)
        assert not removal.done() and repo.exists()
    finally:
        committed.set()
        await asyncio.to_thread(writer.join)
    assert await asyncio.wait_for(removal, 20) is True and not repo.dir.exists()


@pytest.mark.parametrize("kind", ["thread", "file"])
async def test_a_removal_gives_up_on_a_repository_that_stays_busy(repo, monkeypatch, kind):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    with _writing(repo, kind), pytest.raises(store.StoreError) as failed:
        await asyncio.wait_for(store.remove_under_registration_lock(repo, repo.destroy, "c1"), 20)
    assert failed.value.reason == "repository_busy" and repo.exists() and _free(_lock_file(repo))


async def test_a_removal_is_not_starved_by_writers_that_hand_the_repository_to_each_other(repo, monkeypatch):
    """It waits for the repository as a writer does, so a writer that lets go and comes back cannot keep it out. The lock is not first-come: a
    writer already waiting may take it before the removal does, and writers with no gap at all can keep it out until its wait ends. Here each
    writer lets go only once the removal is waiting, and takes it again only after the removal has had it."""
    repo.save_meta(name="x", connectorId="c1")
    waiting, taken, second = threading.Event(), threading.Event(), threading.Event()
    writers: list[threading.Thread] = []
    real = repo._lock.thread

    class Watched:
        """The repository's thread lock, telling who waits for it and when somebody other than a writer gets it."""

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            writer = threading.current_thread() in writers
            if blocking and not writer:
                waiting.set()
            elif blocking and holders:
                second.set()
            got = real.acquire(blocking, timeout)
            if got and writer:
                holders.append(threading.current_thread())
            elif got and blocking:
                taken.set()
            return got

        def release(self) -> None:
            real.release()

    holders: list[threading.Thread] = []
    monkeypatch.setattr(repo._lock, "thread", Watched())

    def write() -> None:
        with repo._lock:
            waiting.wait(30)
        taken.wait(30)  # not again before the removal has had it
        with repo._lock:
            pass

    writers.extend(threading.Thread(target=write) for _ in range(2))
    removal = None
    try:
        writers[0].start()
        assert await until(lambda: holders)
        writers[1].start()
        assert await until(second.is_set)  # one holds it, the other waits for it
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(waiting.is_set), "the removal did not wait for the repository"
        assert await asyncio.wait_for(removal, 20) is True
        assert not repo.dir.exists()
    finally:
        waiting.set()
        taken.set()
        if removal is not None:
            removal.cancel()
            with contextlib.suppress(asyncio.CancelledError, store.StoreError):
                await removal
        for writer in writers:
            if writer.ident is not None:
                await asyncio.to_thread(writer.join, 20)


@contextlib.contextmanager
def _writing(repo, kind: str, step=None):
    """The repository lock held by another thread (``thread``) or another process (``file``) until the yielded event is set, which also runs
    ``step`` under it."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with repo._lock if kind == "thread" else _held(repo.dir / ".repo.lock"):
            held.set()
            release.wait(20)
            if step:
                step()

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(10)
        yield release
    finally:
        release.set()
        holder.join(20)


def _watch_queued(monkeypatch) -> list[bool]:
    """Gains an item each time a removal goes to wait for its repository as a writer does."""
    queued, real = [], store._remove_as_a_writer

    async def remove(*args):
        queued.append(True)
        return await real(*args)

    monkeypatch.setattr(store, "_remove_as_a_writer", remove)
    return queued


async def _removal_threads_ended() -> bool:
    return await until(lambda: not any(t.name == "local-repo-removal" for t in threading.enumerate()))


@pytest.mark.parametrize("kind", ["thread", "file"])
async def test_a_removal_that_has_gone_to_wait_for_the_repository_holds_no_user_lock(repo, monkeypatch, kind):
    repo.save_meta(name="x", connectorId="c1")
    queued = _watch_queued(monkeypatch)
    with _writing(repo, kind):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(lambda: queued)
        async with store.registration_lock(repo.dir.parent, 5):  # the user's other registrations take their turn
            assert repo.exists() and not removal.done()
    assert await asyncio.wait_for(removal, 20) is True and not repo.dir.exists()


async def test_a_queued_removal_that_finds_a_registration_under_way_lets_the_repository_go(repo, monkeypatch):
    """The queued removal holds the repository lock and only tries the user's: the registration that holds that one may be waiting for this one."""
    repo.save_meta(name="x", connectorId="c1")

    def take() -> bool:
        with repo.lock_if_free() as free:
            return free

    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread") as release:
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1", wait=20))
        assert await until(lambda: queued)
        with _held(_lock_file(repo)):
            release.set()
            assert await _removal_threads_ended()
            assert await asyncio.to_thread(take) and repo.exists() and not removal.done()
    assert await asyncio.wait_for(removal, 20) is True and not repo.dir.exists()


@pytest.mark.parametrize("case", ["destroy", "remove_unclaimed", "made_again"])
async def test_a_repository_registered_again_while_its_removal_queued_is_left(repo, monkeypatch, case):
    repo.save_meta(name="x", connectorId=None if case == "remove_unclaimed" else "c1")

    def register_again() -> None:
        if case == "made_again":
            repo.destroy("c1")
            repo.save_meta(name="y", connectorId="c2")
        else:
            repo.update_meta(connectorId="c2")

    fn, args = (repo.remove_unclaimed, ()) if case == "remove_unclaimed" else (repo.destroy, ("c1",))
    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread", register_again):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, fn, *args))
        assert await until(lambda: queued)
    assert await asyncio.wait_for(removal, 20) is False
    assert repo.exists() and repo.meta()["connectorId"] == "c2"


@pytest.mark.parametrize("kind", ["thread", "file"])
async def test_a_removal_cancelled_while_it_waits_returns_at_once_and_removes_nothing_later(repo, monkeypatch, kind):
    repo.save_meta(name="x", connectorId="c1")
    queued = _watch_queued(monkeypatch)
    with _writing(repo, kind):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(lambda: queued)
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(removal, 5)
    assert await _removal_threads_ended()
    assert repo.exists() and _free(_lock_file(repo)) and _free(repo.dir / ".repo.lock")


async def test_a_removal_cancelled_after_it_started_is_raised_only_once_it_has_ended(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    started, go = threading.Event(), threading.Event()

    def remove() -> bool:
        started.set()
        assert go.wait(10)
        return repo.destroy("c1")

    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread") as release:
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, remove))
        assert await until(lambda: queued)
        release.set()
        assert await until(started.is_set)
        for _ in range(3):  # cancelled again and again: it still does not return early
            removal.cancel()
            await asyncio.sleep(0)
        assert not removal.done()
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await removal
    assert not repo.dir.exists(), "the caller was told while the removal was still running"


async def test_a_removal_cancelled_as_it_gets_the_repository_does_not_run(repo, monkeypatch):
    """The waiting thread has the repository's lock and has not started the removal: the cancellation wins, and nothing is removed afterwards."""
    repo.save_meta(name="x", connectorId="c1")
    handing_over, cancelled, ran = threading.Event(), threading.Event(), []
    real, loop_thread = store._try_lock_file, threading.current_thread()

    def try_lock_file(path, **kwargs):
        if threading.current_thread() is not loop_thread:
            handing_over.set()
            assert cancelled.wait(10)
        return real(path, **kwargs)

    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread") as release:
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, lambda: ran.append(True) or repo.destroy("c1")))
        assert await until(lambda: queued)
        monkeypatch.setattr(store, "_try_lock_file", try_lock_file)
        release.set()
        assert await until(handing_over.is_set)
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(removal, 5)
        cancelled.set()
    assert await _removal_threads_ended()
    with repo._lock:  # an executor thread, had one been used, has let it go by now
        pass
    assert not ran and repo.exists()


async def test_removals_waiting_for_a_busy_repository_leave_the_default_executor_free(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 30)
    workers = 4
    queued = _watch_queued(monkeypatch)
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        asyncio.get_running_loop().set_default_executor(pool)
        with _writing(repo, "thread"):
            removals = [asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1")) for _ in range(workers)]
            assert await until(lambda: len(queued) == workers)
            for removal in removals:
                removal.cancel()
            await asyncio.gather(*removals, return_exceptions=True)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: True), 5)
        assert await _removal_threads_ended()


def _removal_threads() -> int:
    return sum(t.name == "local-repo-removal" for t in threading.enumerate())


async def _refused_busy(repo) -> None:
    with pytest.raises(store.StoreError) as refused:
        await asyncio.wait_for(store.remove_under_registration_lock(repo, repo.destroy, "c1"), 10)
    assert refused.value.reason == "repository_busy"


async def test_only_so_many_removals_wait_at_once_and_a_cancelled_one_counts_until_it_has_ended(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 30)
    waiters = 8  # store.REMOVAL_WAITERS
    assert await _removal_threads_ended()
    with _writing(repo, "thread"):
        removals = [asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1")) for _ in range(waiters + 1)]
        refused, waiting = await asyncio.wait(removals, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        try:
            assert [r.exception().reason for r in refused] == ["repository_busy"]
            assert _removal_threads() == waiters == len(waiting)
        finally:
            for removal in removals:
                removal.cancel()
            await asyncio.gather(*removals, return_exceptions=True)
        assert _removal_threads() == waiters  # their callers are gone, the threads are not
        await _refused_busy(repo)
        assert _removal_threads() == waiters
    assert await _removal_threads_ended()
    assert await store.remove_under_registration_lock(repo, repo.destroy, "c1") is True


async def test_a_removal_whose_thread_cannot_be_started_is_busy(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    real = threading.Thread.start

    def start(thread):
        if thread.name == "local-repo-removal":
            raise RuntimeError("can't start new thread")
        real(thread)

    with _writing(repo, "thread"):
        monkeypatch.setattr(threading.Thread, "start", start)
        await _refused_busy(repo)
    assert repo.exists()


@pytest.mark.parametrize("ending", ["done", "busy", "failed", "cancelled", "not_started"])
async def test_a_removals_place_among_the_waiters_is_free_again_however_it_ended(repo, monkeypatch, ending):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "_removal_slots", threading.BoundedSemaphore(1), raising=False)
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 3 if ending == "busy" else 30)
    queued, real = _watch_queued(monkeypatch), threading.Thread.start

    def remove() -> bool:
        if ending == "failed":
            raise OSError("disk")
        return False

    def start(thread):
        if thread.name == "local-repo-removal":
            raise RuntimeError("can't start new thread")
        real(thread)

    with _writing(repo, "thread") as release:
        if ending == "not_started":
            monkeypatch.setattr(threading.Thread, "start", start)
        first = asyncio.create_task(store.remove_under_registration_lock(repo, remove))
        assert await until(lambda: queued)
        monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 30)  # the first one's deadline is set
        if ending != "not_started":
            await _refused_busy(repo)  # the one place is the first one's
        if ending == "cancelled":
            first.cancel()
        if ending in ("done", "failed"):
            release.set()
        with contextlib.suppress(asyncio.CancelledError, store.StoreError, OSError):
            await asyncio.wait_for(first, 20)
    monkeypatch.setattr(threading.Thread, "start", real)
    assert await _removal_threads_ended()
    queued.clear()
    with _writing(repo, "thread"):
        second = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(lambda: queued)
    assert await asyncio.wait_for(second, 20) is True


async def test_a_wait_longer_than_a_thread_lock_allows_is_still_waited(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 1e300)
    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread"):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(lambda: queued)
    assert await asyncio.wait_for(removal, 20) is True and not repo.dir.exists()


async def test_a_removal_waits_for_the_users_lock_only_as_long_as_its_repositorys_wait_has_left(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 3)
    real, waits = store.registration_lock, []

    def lock(user_dir, wait, **kwargs):
        waits.append(wait)
        return real(user_dir, wait, **kwargs)

    monkeypatch.setattr(store, "registration_lock", lock)
    queued = _watch_queued(monkeypatch)
    with _writing(repo, "thread") as release:
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1", wait=30))
        assert await until(lambda: queued)
        with _held(_lock_file(repo)):
            release.set()  # the queued removal gets the repository, finds the user's lock held, and waits for that one with what is left
            with pytest.raises(store.StoreError):
                await asyncio.wait_for(removal, 20)
    assert waits[0] == 30 and len(waits) > 1 and max(waits[1:]) <= 3


async def test_the_polls_of_a_held_users_lock_are_uneven(repo, monkeypatch):
    """Polls at a fixed interval can fall in step with a holder that lets go at that interval, and never find the lock free. The clock is the
    test's own: it moves by what each poll asks to sleep. (That the wait ends is the test of a held lock above.)"""
    waits, clock, real = [], [0.0], asyncio.sleep

    async def sleep(seconds, *args):
        waits.append(seconds)
        clock[0] += seconds
        await real(0)

    with _held(_lock_file(repo)):
        monkeypatch.setattr(store, "_monotonic", lambda: clock[0])
        monkeypatch.setattr(asyncio, "sleep", sleep)
        with pytest.raises(store.StoreError):
            async with store.registration_lock(repo.dir.parent, 0.5):
                pass
    assert len(set(waits)) > 3 and 0 < min(waits) and max(waits) <= 0.03


@pytest.mark.parametrize("after_waiting", [False, True], ids=["at_once", "after_waiting"])
async def test_a_removal_cancelled_after_it_started_still_accounts_the_bytes_it_removed(repo, monkeypatch, tmp_path, after_waiting):
    """``destroy`` finds the store's lock busy and leaves the count to its caller, which is cancelled: the count is corrected all the same."""
    repo.save_meta(name="x", connectorId="c1")
    name = str(repo.dir.relative_to(tmp_path))
    store.budget.write_summary(tmp_path, {name: 5})
    started, go, destroyed = threading.Event(), threading.Event(), threading.Event()

    def remove() -> bool:
        started.set()
        assert go.wait(10)
        out = repo.destroy("c1")
        destroyed.set()
        return out

    queued = _watch_queued(monkeypatch)
    with _held(tmp_path / store.budget.STORE_LOCK):
        with _writing(repo, "thread") if after_waiting else contextlib.nullcontext() as release:
            removal = asyncio.create_task(store.remove_under_registration_lock(repo, remove))
            if after_waiting:
                assert await until(lambda: queued)
                release.set()
            assert await until(started.is_set)
            assert bool(queued) is after_waiting
            removal.cancel()
            await asyncio.sleep(0)
            go.set()
            assert await until(destroyed.is_set)
        assert await until(lambda: _free(_lock_file(repo)))  # what is left waits for the store's lock with the user's free
        assert not removal.done()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(removal, 20)
    assert name not in store.budget.read_summary(tmp_path, lambda _p: 0)


async def test_a_removal_waits_for_the_stores_lock_with_the_users_lock_free(repo, tmp_path):
    """The store's lock is shared by every user of the volume: while it is held, the files go and the user's other repositories can register."""
    repo.save_meta(name="x", connectorId="c1")
    name = str(repo.dir.relative_to(tmp_path))
    store.budget.write_summary(tmp_path, {name: 5})
    with _held(tmp_path / store.budget.STORE_LOCK):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, repo.destroy, "c1"))
        assert await until(lambda: not repo.dir.exists())
        async with store.registration_lock(repo.dir.parent, 5):
            assert not removal.done()
    assert await asyncio.wait_for(removal, 20) is True
    assert name not in store.budget.read_summary(tmp_path, lambda _p: 0)


async def test_taking_and_leaving_the_lock_leaves_no_descriptor_open(repo, tmp_path):
    for _ in range(3):
        async with store.registration_lock(repo.dir.parent, 1):
            assert open_under(tmp_path) == 1
    assert open_under(tmp_path) == 0


async def test_waiting_for_a_held_lock_leaves_no_descriptor_open(repo, tmp_path):
    """A waiter opens the file on every poll: one kept each time would end in EMFILE for the whole service."""
    with _held(_lock_file(repo)):
        with pytest.raises(store.StoreError):
            async with store.registration_lock(repo.dir.parent, 0.2):
                pass
        assert open_under(tmp_path) == 1  # the holder's
    assert open_under(tmp_path) == 0


async def test_the_lock_file_is_the_servers_alone(repo):
    before = os.umask(0)
    try:
        async with store.registration_lock(repo.dir.parent, 1):
            assert _lock_file(repo).stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(before)


async def test_an_org_folder_removed_as_the_lock_file_is_opened_is_made_again(repo, monkeypatch):
    real, failed = os.open, []

    def open_(path, *args, **kwargs):
        if str(path) == str(_lock_file(repo)) and not failed:
            failed.append(True)
            raise FileNotFoundError(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_)
    async with store.registration_lock(repo.dir.parent, 5):
        assert failed and not _free(_lock_file(repo))


async def test_a_removal_that_waits_across_an_org_purge_does_not_make_the_folder_again(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    met, called = _watch_waits(monkeypatch), []
    org = repo.dir.parent.parent
    with _held(_lock_file(repo)):
        removal = asyncio.create_task(store.remove_under_registration_lock(repo, lambda: called.append(True), wait=10))
        assert await until(met.is_set)
        shutil.rmtree(org)
    assert await removal is True
    assert called == [] and not org.exists()


async def test_a_path_that_runs_through_a_file_is_a_folder_that_is_gone(repo):
    called = []
    repo.dir.parent.parent.mkdir(parents=True)
    repo.dir.parent.write_text("not a folder")
    assert await store.remove_under_registration_lock(repo, lambda: called.append(True)) is True
    assert called == []


async def test_a_folder_that_cannot_be_read_is_not_taken_for_gone(repo, monkeypatch):
    """Taken for gone, the connector's rows would go and the files would stay with nothing left to remove them."""
    repo.save_meta(name="x", connectorId="c1")
    real, called = os.lstat, []

    def lstat(path, *args, **kwargs):
        if str(path) == str(repo.dir):
            raise PermissionError(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    await store.remove_under_registration_lock(repo, lambda: called.append(True))
    assert called == [True]


async def test_a_store_call_in_a_thread_keeps_the_requests_context():
    who: contextvars.ContextVar[str] = contextvars.ContextVar("who", default="nobody")
    who.set("this request")
    assert await store.finish_in_thread(who.get) == "this request"


async def test_a_cancelled_call_that_then_fails_is_not_logged_as_an_unread_exception():
    inside, finish, reported = threading.Event(), threading.Event(), []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: reported.append(context["message"]))

    def fail() -> None:
        inside.set()
        assert finish.wait(20)
        raise OSError("disk")

    async def cancelled() -> None:
        task = asyncio.create_task(store.finish_in_thread(fail))
        assert await until(inside.is_set)
        task.cancel()
        await asyncio.sleep(0)
        finish.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert task.cancelled()

    try:
        await cancelled()
        for _ in range(3):  # the future is in a cycle with the traceback: collected, then reported from the loop
            gc.collect()
            await asyncio.sleep(0.05)
        assert reported == []
    finally:
        loop.set_exception_handler(None)


def test_a_removed_repository_drops_the_builds_kept_for_it(repo):
    repo.save_meta(name="x", connectorId="c1")
    with store._builds_guard:
        store._orphans[str(repo.dir)] = []
    assert repo.destroy("c1") is True
    assert str(repo.dir) not in store._orphans


def test_a_stored_count_that_is_not_a_number_does_not_fail_the_accounting_of_a_removal(repo):
    repo.save_meta(name="x", connectorId="c1")
    name, base = str(repo.dir.relative_to(repo.dir.parents[2])), repo.dir.parents[2]
    store.budget.write_summary(base, {name: 5})
    db = store.ManifestDB(repo.dir / "manifest.db")
    db.create = True
    with db.tx() as conn:
        store.ManifestDB.set_meta(conn, "physical_bytes", "not-a-number")
    repo.forget_removed()
    assert store.budget.read_summary(base, lambda _db: 0) == {name: 5}  # a count that cannot be read changes nothing


@pytest.mark.parametrize("raw", ["abc", "nan", "inf", "-inf", "-1"])
def test_a_wait_that_is_not_a_number_of_seconds_is_the_default_and_logged_without_the_value(monkeypatch, caplog, raw):
    monkeypatch.setenv("PIPESHUB_TEST_WAIT", raw)
    assert store._wait_from_env("PIPESHUB_TEST_WAIT", 10) == 10
    (record,) = caplog.records
    assert record.levelno == logging.WARNING and record.args == ("PIPESHUB_TEST_WAIT", 10)


@pytest.mark.parametrize(("raw", "seconds"), [("2.5", 2.5), ("0", 0), ("", 10), (None, 10)])
def test_a_usable_or_unset_wait_is_taken_without_a_warning(monkeypatch, caplog, raw, seconds):
    monkeypatch.delenv("PIPESHUB_TEST_WAIT", raising=False)
    if raw is not None:
        monkeypatch.setenv("PIPESHUB_TEST_WAIT", raw)
    assert store._wait_from_env("PIPESHUB_TEST_WAIT", 10) == seconds
    assert caplog.records == []


@pytest.mark.timeout(120)
def test_the_store_imports_with_a_bad_wait_and_the_cleanup_keeps_its_own():
    code = "from app.connectors.sources.local_repo import store as s; print(s.REGISTRATION_LOCK_WAIT_SECONDS, s.LOCK_WAIT_SECONDS, s.EVENT_LOCK_WAIT_SECONDS)"
    env = {**os.environ, "PIPESHUB_LOCAL_REPO_REGISTRATION_LOCK_WAIT_SECONDS": "30", "PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS": "ten",
           "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=110, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.splitlines()[-1].split() == ["30.0", "60", "60.0"]
    (warning,) = [line for line in (done.stdout + done.stderr).splitlines() if "is not a number of seconds of 0 or more" in line]
    assert "PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS" in warning and "ten" not in warning.split("local repo:")[1]
