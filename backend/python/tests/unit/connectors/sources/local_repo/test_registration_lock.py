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


async def test_a_removal_gives_up_on_a_repository_that_stays_busy(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.2)
    with _held(repo.dir / ".repo.lock"), pytest.raises(store.StoreError) as failed:
        await asyncio.wait_for(store.remove_under_registration_lock(repo, repo.destroy, "c1"), 20)
    assert failed.value.reason == "repository_busy" and repo.exists() and _free(_lock_file(repo))


async def test_a_removal_waits_for_the_users_lock_only_as_long_as_its_repositorys_wait_has_left(repo, monkeypatch):
    repo.save_meta(name="x", connectorId="c1")
    monkeypatch.setattr(store, "LOCK_WAIT_SECONDS", 0.5)
    real, waits = store.registration_lock, []

    def lock(user_dir, wait, **kwargs):
        waits.append(wait)
        return real(user_dir, wait, **kwargs)

    monkeypatch.setattr(store, "registration_lock", lock)
    with _held(repo.dir / ".repo.lock"), pytest.raises(store.StoreError):
        await asyncio.wait_for(store.remove_under_registration_lock(repo, repo.destroy, "c1", wait=30), 20)
    assert waits[0] == 30 and len(waits) > 1 and max(waits[1:]) <= 0.5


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
