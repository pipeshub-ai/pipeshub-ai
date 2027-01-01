"""The sweeper (g, i), the delete marks, the owed-ledger sweep and the RSS ledger."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import resource
import shutil
import signal
import subprocess
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import (
    CacheAccess,
    claim_lock_file,
    repo_lock,
)
from app.connectors.core.base.content_cache.lifecycle import claim, claim_reader
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    OwnerFile,
    index_owner_file,
    new_owner,
    reader_owner_file,
    write_owner,
)
from app.connectors.core.base.content_cache.rss_ledger import (
    RssLedger,
    RssModel,
    fit_rss_model,
    rss_anon_of,
)
from app.connectors.core.base.content_cache.sweeper import (
    OWED_ROOT,
    STALE_TOMBSTONE_GRACE_S,
    Sweeper,
    SweepReport,
)
from app.connectors.core.base.content_cache.tombstone import Tombstones
from app.connectors.core.base.content_cache.types import RepoKey

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

KEY = RepoKey("o1", "c1", "r1")
NOW = 2_000_000_000.0


def _status(table: dict[tuple[str, str], str | None | Exception]) -> Callable[[str, str], Awaitable[str | None]]:
    async def read(org: str, connector: str) -> str | None:
        value = table.get((org, connector))
        if isinstance(value, Exception):
            raise value
        return value

    return read


def _old(path: Path) -> None:
    os.utime(path, (NOW - 10_000, NOW - 10_000))


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _version(cache: Path, name: str) -> Path:
    path = layout.listing_version(cache, KEY, name)
    path.mkdir(parents=True)
    (path / "HEAD").write_text("ref")
    _old(path)
    return path


def _point_at(cache: Path, name: str) -> None:
    layout.listing_pointer(cache, KEY).write_text(name)


@pytest.fixture
def reaper() -> Iterator[list[int]]:
    pids: list[int] = []
    yield pids
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


async def test_a_gone_or_deleting_connector_dir_is_removed_and_a_live_one_is_not(tmp_path: Path) -> None:
    for connector in ("gone", "deleting", "live"):
        (layout.connector_dir(tmp_path, "o1", connector) / "r1" / "content.git").mkdir(parents=True)
    report = await Sweeper(tmp_path).run_once(
        NOW, _status({("o1", "deleting"): "DELETING", ("o1", "live"): "ACTIVE"})
    )
    assert not layout.connector_dir(tmp_path, "o1", "gone").exists()
    assert not layout.connector_dir(tmp_path, "o1", "deleting").exists()
    assert (layout.connector_dir(tmp_path, "o1", "live") / "r1" / "content.git").is_dir()
    assert len(report.removed) == 2


async def test_an_unreadable_graph_removes_nothing(tmp_path: Path) -> None:
    (layout.connector_dir(tmp_path, "o1", "c1") / "r1").mkdir(parents=True)
    report = await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): RuntimeError("down")}))
    assert layout.connector_dir(tmp_path, "o1", "c1").exists()
    assert report.skipped_unknown == 1 and not report.removed


async def test_a_deleted_connector_with_a_live_owner_waits_for_its_watchdog(tmp_path: Path) -> None:
    stage = layout.staging_dir(tmp_path, KEY, "u1")
    stage.mkdir(parents=True)
    claim(stage)  # this process: alive
    report = await Sweeper(tmp_path).run_once(NOW, _status({}))
    assert stage.exists() and report.retry_later == 1
    layout.owner_file(stage).unlink()
    await Sweeper(tmp_path).run_once(NOW, _status({}))
    assert not layout.connector_dir(tmp_path, "o1", "c1").exists()


async def test_a_deleted_connector_waits_for_a_live_history_reader(tmp_path: Path) -> None:
    history = layout.history_dir(tmp_path, KEY)
    history.mkdir(parents=True)
    claim(history)  # the commit-date walk of this process
    report = await Sweeper(tmp_path).run_once(NOW, _status({}))
    assert history.exists() and report.retry_later == 1


async def test_remove_gone_takes_what_no_sync_will_and_leaves_a_live_connector_whole(tmp_path: Path) -> None:
    """For a host whose last git connector was deleted: nobody calls ``run_once`` there any more."""
    cache, scratch = tmp_path / "cache", tmp_path / "scratch"
    for connector in ("gone", "deleting", "live"):
        (layout.connector_dir(cache, "o1", connector) / "r1" / "content.git").mkdir(parents=True)
    live = layout.listing_version(cache, RepoKey("o1", "live", "r1"), "old")
    live.mkdir(parents=True)
    _old(live)  # an old version is its own sync's to remove, with the pointer that sync writes
    (cache / layout.TRASH_DIR / ("a" * 16)).mkdir(parents=True)
    index = scratch / "index.run.sqlite"
    index.parent.mkdir()
    index.write_text("paths")
    _old(index)
    status = _status({("o1", "deleting"): "DELETING", ("o1", "live"): "ACTIVE"})

    dry = await Sweeper(cache, scratch=scratch).remove_gone(NOW, status, dry_run=True)
    assert dry.removed == ["o1/deleting", "o1/gone"] and index.exists()
    assert layout.connector_dir(cache, "o1", "gone").is_dir() and layout.connector_dir(cache, "o1", "deleting").is_dir()

    await Sweeper(cache, scratch=scratch).remove_gone(NOW, status)
    assert [d.name for d in (cache / "o1").iterdir()] == ["live"] and live.is_dir()
    assert not index.exists() and not any((cache / layout.TRASH_DIR).iterdir())


async def test_remove_gone_waits_for_a_live_owner_and_for_a_readable_graph(tmp_path: Path) -> None:
    stage = layout.staging_dir(tmp_path, KEY, "u1")
    stage.mkdir(parents=True)
    claim(stage)
    assert (await Sweeper(tmp_path).remove_gone(NOW, _status({}))).retry_later == 1
    layout.owner_file(stage).unlink()
    assert (await Sweeper(tmp_path).remove_gone(NOW, _status({("o1", "c1"): RuntimeError("down")}))).skipped_unknown == 1
    assert stage.exists()
    await Sweeper(tmp_path).remove_gone(NOW, _status({}))
    assert not layout.connector_dir(tmp_path, "o1", "c1").exists()


async def test_remove_gone_leaves_a_folder_that_is_no_cache_alone(tmp_path: Path) -> None:
    """The cache root is a setting: pointed at a data folder, its subfolders look like connectors the graph does not know."""
    (tmp_path / "postgres" / "data" / "base").mkdir(parents=True)
    (tmp_path / "postgres" / "data" / "base" / "1").write_text("rows")
    (tmp_path / "uploads" / "2026").mkdir(parents=True)
    (tmp_path / "uploads" / "2026" / "a.pdf").write_text("pdf")
    (tmp_path / "projects" / "shop" / ".git").mkdir(parents=True)
    (tmp_path / "projects" / "shop" / ".env").write_text("KEY=1")
    report = await Sweeper(tmp_path).remove_gone(NOW, _status({}))
    assert not report.removed and report.skipped_unknown == 3
    assert (tmp_path / "postgres" / "data" / "base" / "1").exists() and (tmp_path / "uploads" / "2026" / "a.pdf").exists()
    assert (tmp_path / "projects" / "shop" / ".env").exists() and (tmp_path / "projects" / "shop" / ".git").is_dir()


async def test_the_marks_the_cache_writes_do_not_keep_a_gone_connectors_directory(tmp_path: Path) -> None:
    directory, repo = layout.connector_dir(tmp_path, "o1", "c1"), layout.repo_dir(tmp_path, KEY)
    assert CacheAccess(tmp_path).check("o1", "c1", "account")  # every sync does this first
    with repo_lock(repo):
        (repo / "listing").mkdir(parents=True)
    Sweeper(tmp_path, own=("o1", "c1"), idle_repo_s=60.0).write_idle_age("o1", "c1")
    (directory / f"{layout.TRASH_DIR}.1234").mkdir()
    marks = [".access", ".access.lock", f".claim-{repo.name}.lock", ".idle-age", ".trash.1234"]
    assert sorted(e.name for e in directory.iterdir()) == [*marks, repo.name]
    assert (await Sweeper(tmp_path).remove_gone(NOW, _status({}))).removed == ["o1/c1"] and not directory.exists()


def _left_by_a_sync(cache: Path) -> Path:
    """What a GitLab sync leaves of a connector: the state, its lock, a claim lock, a mark that git was refused, and the delete's mark."""
    directory = layout.connector_dir(cache, "o1", "c1")
    assert CacheAccess(cache).check("o1", "c1", "a" * 32)
    with repo_lock(layout.repo_dir(cache, KEY)):
        pass
    (directory / ".refused.r1").touch()
    assert (directory / ".access").stat().st_size == 40 and Tombstones(cache).write("o1", "c1")
    return directory


async def test_a_deletes_own_cleanup_leaves_no_file_of_the_connector_and_touches_no_other(tmp_path: Path) -> None:
    directory, tomb = _left_by_a_sync(tmp_path), Tombstones(tmp_path)
    others = [layout.connector_dir(tmp_path, "o1", "c2"), layout.connector_dir(tmp_path, "o2", "c1")]
    for other in others:
        (other / "r1" / "content.git").mkdir(parents=True)
    assert tomb.write("o1", "c2")

    await tomb.remove_deleted("o1", "c1")
    await tomb.remove_deleted("o1", "c1")  # again after a crash: nothing raised
    assert not directory.exists() and tomb.listed() == [("o1", "c2")] and all((o / "r1" / "content.git").is_dir() for o in others)


@pytest.mark.parametrize("held", [".access.lock", ".claim-r1.lock", "owner"])
async def test_files_somebody_holds_stay_with_the_mark_until_they_are_free(tmp_path: Path, held: str) -> None:
    directory, tomb = _left_by_a_sync(tmp_path), Tombstones(tmp_path)
    before = sorted(e.name for e in directory.iterdir())
    with contextlib.ExitStack() as holding:
        if held == "owner":
            holding.callback(CacheAccess(tmp_path).claim(KEY).release)
            before = sorted({*before, "r1"})
        else:
            fd = os.open(directory / held, os.O_RDWR)
            holding.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        await tomb.remove_deleted("o1", "c1")
        report = await Sweeper(tmp_path).remove_gone(NOW, _status({}))  # the janitor's pass asks the same
        assert sorted(e.name for e in directory.iterdir()) == before and tomb.exists("o1", "c1") and report.retry_later == 1
    await tomb.remove_deleted("o1", "c1")
    assert not directory.exists() and not tomb.exists("o1", "c1")


async def test_a_connector_with_more_repositories_than_open_files_goes(tmp_path: Path) -> None:
    directory = layout.connector_dir(tmp_path, "o1", "c1")
    for i in range(80):
        with repo_lock(directory / f"r{i}"):
            (directory / f"r{i}" / "listing").mkdir(parents=True)
    was = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/dev/fd")) + 40, was[1]))
    try:
        assert Sweeper(tmp_path).remove_deleted("o1", "c1")
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, was)


async def test_a_claim_that_comes_while_the_connector_goes_keeps_its_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory, sweeper = _left_by_a_sync(tmp_path), Sweeper(tmp_path)
    real, new = sweeper._set_aside, layout.repo_dir(tmp_path, RepoKey("o1", "c1", "r2"))

    def then_a_claim(repo: Path, report: SweepReport) -> bool:
        lock = claim_lock_file(repo)
        with repo_lock(repo):      # makes the file
            waited_for = lock.stat()
        done = real(repo, report)
        assert os.path.samestat(waited_for, lock.stat()), "a claim that waits for the lock and the next one must meet"
        with repo_lock(new):
            new.mkdir()
        return done

    monkeypatch.setattr(sweeper, "_set_aside", then_a_claim)
    assert not sweeper.remove_deleted("o1", "c1") and new.is_dir()
    monkeypatch.undo()
    assert sweeper.remove_deleted("o1", "c1") and not directory.exists()


async def test_a_deletes_cleanup_leaves_the_cache_root_and_foreign_folders_alone(tmp_path: Path) -> None:
    cache, outside = tmp_path / "cache", tmp_path / "outside"
    tomb = Tombstones(cache)
    (outside / "c1").mkdir(parents=True)
    (outside / "c1" / ".access").write_text("theirs")
    cache.mkdir()
    (cache / "o1").symlink_to(outside)
    (cache / "o2" / "c1").mkdir(parents=True)
    (cache / "o2" / "c1" / "notes.txt").write_text("not a cache's")
    await tomb.remove_deleted("o1", "c1")
    await tomb.remove_deleted("o2", "c1")
    with pytest.raises(ValueError, match="unsafe"):
        await tomb.remove_deleted("..", "outside")
    assert (outside / "c1" / ".access").exists() and (cache / "o2" / "c1" / "notes.txt").exists()


async def test_one_directory_that_cannot_be_removed_does_not_keep_the_others(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for connector in ("a", "b"):
        layout.connector_dir(tmp_path, "o1", connector).mkdir(parents=True)
    real = shutil.rmtree

    def rmtree(path: Path, *args: object, **kwargs: object) -> None:
        if str(path).endswith("/a"):
            raise PermissionError(errno.EPERM, "not ours")
        real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    report = await Sweeper(tmp_path).remove_gone(NOW, _status({}))
    assert report.removed == ["o1/b"] and report.retry_later == 1


async def test_an_idle_repository_stays_while_its_history_is_read_and_goes_after(tmp_path: Path) -> None:
    history = layout.history_dir(tmp_path, KEY)
    (history / "objects" / "pack").mkdir(parents=True)
    claim(history)
    live = _status({("o1", "c1"): "ACTIVE"})
    await Sweeper(tmp_path, idle_repo_s=60.0).run_once(NOW, live)
    assert history.is_dir()
    layout.owner_file(history).unlink()
    await Sweeper(tmp_path, idle_repo_s=60.0).run_once(NOW, live)
    assert not layout.repo_dir(tmp_path, KEY).exists()


async def test_old_listing_versions_go_only_when_unreferenced_and_unread(tmp_path: Path) -> None:
    v1, v2, v3, v4 = (_version(tmp_path, n) for n in ("1", "2", "3", "4"))
    _point_at(tmp_path, "2")
    claim_reader(v3)  # a live reader (this process) still copies v3
    dead = replace(new_owner(), pid=_dead_pid(), start_ticks=1)
    write_owner(reader_owner_file(v4, dead.pid), dead)  # a reader that died
    report = await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert not v1.exists() and not v4.exists()
    assert v2.exists() and v3.exists()
    assert layout.listing_pointer(tmp_path, KEY).read_text() == "2"
    assert len(report.removed) == 2


async def test_every_reader_file_is_honoured_not_just_the_last(tmp_path: Path) -> None:
    v1 = _version(tmp_path, "1")
    _version(tmp_path, "2")
    _point_at(tmp_path, "2")
    dead = replace(new_owner(), pid=_dead_pid(), start_ticks=1)
    write_owner(reader_owner_file(v1, dead.pid), dead)
    claim_reader(v1)
    await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert v1.exists(), "one dead reader file must not hide the live one"


async def test_a_crash_between_the_pointer_swap_and_the_removal_is_cleaned_up(tmp_path: Path) -> None:
    old, new = _version(tmp_path, "old"), _version(tmp_path, "new")
    _point_at(tmp_path, "new")
    tmp_pointer = layout.listing_dir(tmp_path, KEY) / "listing.current.abc.tmp"
    tmp_pointer.write_text("x")
    _old(tmp_pointer)
    await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert not old.exists() and new.exists() and not tmp_pointer.exists()


async def test_an_unmarked_young_dir_is_left_to_its_creator(tmp_path: Path) -> None:
    young = layout.staging_dir(tmp_path, KEY, "u1")
    young.mkdir(parents=True)
    os.utime(young, (NOW - 1, NOW - 1))
    await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert young.exists()
    _old(young)
    await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert not young.exists()


async def test_orphan_staging_of_a_dead_owner_is_removed_and_its_group_killed(tmp_path: Path, reaper: list[int]) -> None:
    stage = layout.staging_dir(tmp_path, KEY, "u1")
    stage.mkdir(parents=True)
    proc = subprocess.Popen(["sleep", "600"], start_new_session=True)
    reaper.append(proc.pid)
    from app.connectors.core.base.content_cache.owner import start_ticks_of

    owner = replace(new_owner(pgid=proc.pid), pid=_dead_pid(), start_ticks=1, group_start_ticks=start_ticks_of(proc.pid) or 0)
    write_owner(layout.owner_file(stage), owner)
    report = await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert not stage.exists() and report.killed_groups == 1
    assert proc.wait(timeout=5) == -signal.SIGKILL


async def test_a_recycled_group_pid_is_not_killed_but_the_dir_goes(tmp_path: Path, reaper: list[int]) -> None:
    stage = layout.staging_dir(tmp_path, KEY, "u1")
    stage.mkdir(parents=True)
    proc = subprocess.Popen(["sleep", "600"], start_new_session=True)
    reaper.append(proc.pid)
    owner = replace(new_owner(pgid=proc.pid), pid=_dead_pid(), start_ticks=1, group_start_ticks=1)
    write_owner(layout.owner_file(stage), owner)
    report = await Sweeper(tmp_path).run_once(NOW, _status({("o1", "c1"): "ACTIVE"}))
    assert not stage.exists() and report.killed_groups == 0
    assert proc.poll() is None


async def test_a_dir_of_another_host_goes_when_its_counter_stops(tmp_path: Path) -> None:
    stage = layout.staging_dir(tmp_path, KEY, "u1")
    stage.mkdir(parents=True)
    write_owner(layout.owner_file(stage), OwnerFile(7, 7, 9, "boot", "another-host", heartbeat=5, tick_s=1.0))
    clock = [0.0]
    sweeper = Sweeper(tmp_path, watcher=HeartbeatWatcher(lambda: clock[0]))
    status = _status({("o1", "c1"): "ACTIVE"})
    await sweeper.run_once(NOW, status)
    assert stage.exists()
    clock[0] = 3.9
    await sweeper.run_once(NOW, status)
    assert stage.exists()
    write_owner(layout.owner_file(stage), OwnerFile(7, 7, 9, "boot", "another-host", heartbeat=6, tick_s=1.0))
    clock[0] = 8.0
    await sweeper.run_once(NOW, status)
    assert stage.exists(), "the counter advanced, so the owner is alive"
    clock[0] = 12.1
    await sweeper.run_once(NOW, status)
    assert not stage.exists()


async def test_ebusy_on_removal_is_a_retry_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (layout.connector_dir(tmp_path, "o1", "gone") / "r1").mkdir(parents=True)

    def busy(path: object, *a: object, **k: object) -> None:
        raise OSError(errno.EBUSY, "device busy")

    monkeypatch.setattr(shutil, "rmtree", busy)
    report = await Sweeper(tmp_path).run_once(NOW, _status({}))
    assert report.retry_later == 1 and not report.removed
    monkeypatch.undo()
    await Sweeper(tmp_path).run_once(NOW, _status({}))
    assert not layout.connector_dir(tmp_path, "o1", "gone").exists()


async def test_orphan_repo_index_files(tmp_path: Path) -> None:
    cache, scratch = tmp_path / "cache", tmp_path / "scratch"
    scratch.mkdir()
    mine, dead, unmarked_old, unmarked_young = (scratch / f"index.{n}.sqlite" for n in ("a", "b", "c", "d"))
    for f in (mine, dead, unmarked_old, unmarked_young):
        f.write_text("x")
    write_owner(index_owner_file(mine), new_owner())
    write_owner(index_owner_file(dead), replace(new_owner(), pid=_dead_pid(), start_ticks=1))
    _old(unmarked_old)
    os.utime(unmarked_young, (NOW - 1, NOW - 1))
    await Sweeper(cache, scratch=scratch).run_once(NOW, _status({}))
    assert mine.exists() and unmarked_young.exists()
    assert not dead.exists() and not index_owner_file(dead).exists() and not unmarked_old.exists()


# ---- tombstones ----


def test_tombstone_write_exists_clear_and_bad_ids(tmp_path: Path) -> None:
    tomb = Tombstones(tmp_path)
    assert not tomb.exists("o1", "c1")
    assert tomb.write("o1", "c1") and tomb.exists("o1", "c1")
    assert tomb.listed() == [("o1", "c1")]
    assert tomb.write("../x", "c1") is False and tomb.exists("..", "c1") is False  # never joined as given
    assert not (tmp_path.parent / "x").exists()


async def test_clear_delete_marks_is_the_revert_seam(tmp_path: Path) -> None:
    tomb = Tombstones(tmp_path)
    tomb.write("o1", "c1")
    await tomb.clear_delete_marks("o1", "c1")
    assert not tomb.exists("o1", "c1")
    await tomb.clear_delete_marks("o1", "c1")  # missing: nothing raised
    await tomb.clear_delete_marks("../bad", "c1")


async def test_tombstones_are_swept_only_when_stale_and_the_connector_lives(tmp_path: Path) -> None:
    tomb = Tombstones(tmp_path)
    for c in ("live_old", "live_new", "deleting", "unknown"):
        tomb.write("o1", c)
    for c in ("live_old", "deleting", "unknown"):
        _old(layout.tombstone(tmp_path, "o1", c))
    os.utime(layout.tombstone(tmp_path, "o1", "live_new"), (NOW - 1, NOW - 1))
    status = _status({("o1", "live_old"): "ACTIVE", ("o1", "live_new"): "ACTIVE", ("o1", "deleting"): "DELETING",
                      ("o1", "unknown"): RuntimeError("down")})  # fmt: skip
    report = await Sweeper(tmp_path).run_once(NOW, status)
    assert report.tombstones_removed == 1
    assert sorted(c for _, c in tomb.listed()) == ["deleting", "live_new", "unknown"]
    assert STALE_TOMBSTONE_GRACE_S > 0


# ---- owed ledger of gone connectors ----


class _KV:
    def __init__(self, keys: list[str]) -> None:
        self.keys = set(keys)
        self.deleted: list[str] = []

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return sorted(k for k in self.keys if k.startswith(directory))

    async def delete_config(self, key: str) -> bool:
        self.keys.discard(key)
        self.deleted.append(key)
        return True


def _owed(account: str, org: str, connector: str, repo: str) -> str:
    return f"{OWED_ROOT}/{account}/{org}/{connector}/{repo}"


async def test_owed_keys_of_gone_connectors_go_and_live_ones_never(tmp_path: Path) -> None:
    kv = _KV([_owed("acct", "o1", "gone", "r1"), _owed("acct", "o1", "gone", "r2"), _owed("b", "o1", "live", "r1"),
              _owed("acct", "o1", "deleting", "r1"), _owed("acct", "o1", "unknown", "r1"), f"{OWED_ROOT}/malformed"])  # fmt: skip
    status = _status({("o1", "live"): "ACTIVE", ("o1", "deleting"): "DELETING", ("o1", "unknown"): RuntimeError("down")})
    report = await Sweeper(tmp_path, owed=kv).run_once(NOW, status)
    assert report.owed_keys_removed == 2
    assert sorted(kv.deleted) == [_owed("acct", "o1", "gone", "r1"), _owed("acct", "o1", "gone", "r2")]
    assert _owed("b", "o1", "live", "r1") in kv.keys and _owed("acct", "o1", "unknown", "r1") in kv.keys


async def test_owed_keys_listed_under_a_scope_go_by_their_full_key(tmp_path: Path) -> None:
    """A store may list its keys under a scope of its own: the scope is no part of the ledger's path, but it is of the key."""

    class Scoped(_KV):
        async def list_keys_in_directory(self, directory: str) -> list[str]:
            return sorted(k for k in self.keys if k.startswith(f"o1{directory}"))

    gone, live = (f"o1{_owed('acct', 'o1', connector, 'r1')}" for connector in ("gone", "live"))
    kv = Scoped([gone, live])
    report = await Sweeper(tmp_path, owed=kv).run_once(NOW, _status({("o1", "live"): "ACTIVE"}))
    assert report.owed_keys_removed == 1
    assert kv.deleted == [gone] and kv.keys == {live}


async def test_owed_sweep_with_an_unreadable_store_deletes_nothing(tmp_path: Path) -> None:
    class Broken(_KV):
        async def list_keys_in_directory(self, directory: str) -> list[str]:
            raise RuntimeError("kv down")

    kv = Broken([_owed("a", "o1", "gone", "r1")])
    report = await Sweeper(tmp_path, owed=kv).run_once(NOW, _status({}))
    assert report.owed_keys_removed == 0 and kv.deleted == []


# ---- RSS ledger ----


def test_admission_respects_available_and_release(tmp_path: Path) -> None:
    ledger = RssLedger(tmp_path / "rss-ledger")
    a = ledger.admit(400, available=1000, reserve=100)
    assert a is not None
    assert ledger.admit(600, available=1000, reserve=100) is None  # 1000 - 400 < 600 + 100
    assert ledger.admit(300, available=1000, reserve=100) is not None
    assert ledger.committed() == 700
    ledger.release(a)
    assert ledger.committed() == 300


def test_dead_and_recycled_pids_are_reaped(tmp_path: Path) -> None:
    path = tmp_path / "rss-ledger"
    ledger = RssLedger(path)
    mine = os.getpid()
    import json

    from app.connectors.core.base.content_cache.owner import start_ticks_of

    path.write_text(json.dumps([[_dead_pid(), 5, "t1", 900], [mine, 1, "t2", 900], [mine, start_ticks_of(mine), "t3", 50]]))
    assert ledger.reap() == 2
    assert ledger.committed() == 50
    assert ledger.admit(900, available=1000) is not None  # the dead rows no longer hold memory


def test_concurrent_admissions_never_over_commit(tmp_path: Path) -> None:
    ledger = RssLedger(tmp_path / "rss-ledger")
    tickets: list[str | None] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(16)

    def go() -> None:
        try:
            barrier.wait()
            tickets.append(RssLedger(ledger.path).admit(100, available=500))
        except BaseException as exc:  # a worker that raised is a failure of the test, not a missing ticket
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(tickets) == 16, f"workers raised or did not return: {errors}"
    assert sum(t is not None for t in tickets) == 5 and ledger.committed() == 500


def test_the_rss_model_is_fitted_and_never_prices_below_its_fallback_on_bad_data() -> None:
    truth = RssModel(50e6, 2000.0, 1.5)
    samples = [(o, lg, int(truth.expected(o, lg))) for o, lg in [(100, 1e6), (5000, 2e6), (900, 9e6), (20000, 1e6), (300, 5e6), (7000, 8e6)]]
    fit = fit_rss_model(samples, RssModel(1, 1, 1))
    assert fit.expected(3000, 4_000_000) == pytest.approx(truth.expected(3000, 4_000_000), rel=0.01)
    fallback = RssModel(10, 10, 10)
    assert fit_rss_model(samples[:3], fallback) is fallback
    assert fit_rss_model([(1, 1, 5)] * 6, fallback).expected(1, 1) >= 0
    assert rss_anon_of(os.getpid()) > 0 and rss_anon_of(_dead_pid()) == 0


def test_a_per_byte_cost_is_not_read_from_largest_objects_that_barely_differ() -> None:
    """Peaks of one-blob fetches recorded on a busy host: the same 3.6 KB fetch peaks at 0.68 MB or 7.8 MB depending on
    when it is sampled. Read over largest objects 400 bytes apart, that swing became about 10,600 bytes per byte, so one
    blob at the platform floor was priced at 1.1 TB and every later fetch of unknown size went to REST. A per-byte cost
    the samples cannot resolve keeps the fallback's, while the fixed and per-object parts are still fitted."""
    from app.connectors.core.base.content_cache.size_budget import (
        PLATFORM_MAX_BLOB,
        BootstrapRss,
    )

    boot = BootstrapRss()
    fallback = RssModel(boot.a, boot.b, boot.c)
    peaks = [7860224, 679936, 675840, 679936, 675840, 675840, 7852032, 7782400, 679936, 7782400]
    samples = [(150, 4000, 9_000_000)] + [(1, 3600, p) for p in peaks] + [(1, 4000, 7786496)]
    fit = fit_rss_model(samples, fallback)
    assert fit.c == fallback.c, fit
    assert fit.expected(1, PLATFORM_MAX_BLOB) < 2 * PLATFORM_MAX_BLOB, fit
    assert fit != fallback, "the parts the samples do resolve were not fitted"


def test_an_index_whose_removal_is_busy_keeps_its_owner_file_and_an_orphan_owner_file_is_swept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review thread: if unlinking the index returns EBUSY the owner file stays (it is the only record of who owned it, so the next
    pass still judges it); an owner file whose index is gone is removed once old enough."""
    import errno
    import json
    import os
    from pathlib import Path

    from app.connectors.core.base.content_cache import sweeper as module
    from app.connectors.core.base.content_cache.owner import index_owner_file
    from app.connectors.core.base.content_cache.sweeper import SweepReport

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    busy = scratch / "index.busy.sqlite"
    busy.write_bytes(b"")
    index_owner_file(busy).write_text(json.dumps({}))
    sweeper = Sweeper(tmp_path / "cache", scratch=scratch)
    report = SweepReport()
    monkeypatch.setattr(module, "read_owner", lambda _p: None)  # no owner record: judged by age
    old = 10**9
    os.utime(busy, (old, old))
    real_unlink = Path.unlink

    def busy_unlink(self: Path, *a: object, **k: object) -> None:
        if self == busy:
            raise OSError(errno.EBUSY, "busy")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", busy_unlink)
    sweeper._sweep_indexes(scratch, 10**10, report)
    assert busy.exists() and index_owner_file(busy).exists(), "the owner file went while its index stayed"
    monkeypatch.setattr(Path, "unlink", real_unlink)
    orphan = scratch / "index.orphan.sqlite"
    index_owner_file(orphan).write_text("{}")
    os.utime(index_owner_file(orphan), (old, old))
    sweeper._sweep_indexes(scratch, 10**10, SweepReport())
    assert not index_owner_file(orphan).exists() and not busy.exists()


def test_a_listing_whose_pointer_cannot_be_read_loses_no_version(tmp_path: Path) -> None:
    """Review thread: a pointer that exists but is unreadable (EIO, or bytes that are not UTF-8) must not make the sweeper judge
    every version unreferenced."""
    from app.connectors.core.base.content_cache import layout
    from app.connectors.core.base.content_cache.sweeper import SweepReport

    listing = tmp_path / "listing"
    (listing / "v.old").mkdir(parents=True)
    (listing / layout.LISTING_POINTER).write_bytes(b"\xff\xfe\xfd")
    Sweeper(tmp_path)._sweep_listing(listing, 10**12, SweepReport())
    assert (listing / "v.old").exists()


async def test_a_connector_delete_on_a_host_with_no_cache_writes_no_mark_and_raises_nothing(tmp_path: Path) -> None:
    """Every connector delete asks for a mark; where no cache exists (git mode never ran, or a read-only home) there is nothing to
    stop and no warning to log; where it exists the mark is written."""
    from app.connectors.core.base.content_cache.tombstone import Tombstones

    marks = Tombstones(tmp_path / "cache")
    await marks.write_delete_marks("o1", "c1")
    assert not (tmp_path / "cache").exists(), "a delete created a cache directory"
    (tmp_path / "cache").mkdir()
    await marks.write_delete_marks("o1", "c1")
    assert marks.exists("o1", "c1")
