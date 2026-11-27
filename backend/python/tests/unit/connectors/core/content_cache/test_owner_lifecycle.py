"""Owner files, orphan recovery, the spawn chain, the watchdog and the housekeeping check (TG-29, TG-34, TG-40, TG-60 ii)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache.lifecycle import (
    FetchRegistry,
    Watchdog,
    child_argv,
    fetch_config_pairs,
    limit_blocks,
    require_housekeeping_off,
)
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    OwnerFile,
    kill_owned_group,
    new_owner,
    read_owner,
    recover_orphans,
    start_ticks_of,
    write_owner,
)
from app.connectors.core.base.content_cache.tombstone import Tombstones
from app.connectors.core.base.content_cache.types import RepoKey, StopReason
from harness_core.repos.git_cli import HARDENED_BASE

if TYPE_CHECKING:
    from collections.abc import Iterator

WORKER = Path(__file__).with_name("_owner_worker.py")
ROOT = Path(__file__).resolve().parents[5]  # backend/python
KEY = RepoKey("o1", "c1", "r1")


def _worker(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT), **(extra_env or {})}
    return subprocess.Popen([sys.executable, str(WORKER), *args], stdout=subprocess.PIPE, text=True, cwd=ROOT, env=env)


def _ready(proc: subprocess.Popen[str]) -> int:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.startswith("READY"), line
    return int(line.split()[1])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # the process can exit between the signal and the read: that is "not alive", not an error
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def reaper() -> Iterator[list[int]]:
    """Pids this test started: killed by number at the end, never by pattern."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


# ---- TG-29 ----


def test_pdeathsig_ends_git_when_the_worker_is_killed(tmp_path: Path, reaper: list[int]) -> None:
    worker = _worker("spawn", str(tmp_path), "1")
    pgid = _ready(worker)
    reaper += [worker.pid, pgid]
    assert _alive(pgid)
    worker.kill()
    worker.wait()
    assert _wait_dead(pgid), "git must die with the worker (pdeathsig)"


def test_crash_recovery_owner_json_kills_the_group_when_the_start_time_matches(tmp_path: Path, reaper: list[int]) -> None:
    worker = _worker("spawn", str(tmp_path), "0")  # a fixture that blocks pdeathsig
    pgid = _ready(worker)
    reaper += [worker.pid, pgid]
    worker.kill()
    worker.wait()
    time.sleep(0.2)
    assert _alive(pgid), "without pdeathsig the group survives its worker"
    assert recover_orphans(tmp_path) == 1
    assert _wait_dead(pgid)


def test_a_recycled_pid_is_not_killed(tmp_path: Path, reaper: list[int]) -> None:
    worker = _worker("spawn", str(tmp_path), "0")
    pgid = _ready(worker)
    reaper += [worker.pid, pgid]
    worker.kill()
    worker.wait()
    path = layout.owner_file(tmp_path)
    owner = read_owner(path)
    assert owner is not None
    write_owner(path, replace(owner, group_start_ticks=owner.group_start_ticks + 1))  # the pid now means another process
    assert recover_orphans(tmp_path) == 0
    time.sleep(0.2)
    assert _alive(pgid)


def test_a_live_owner_and_a_foreign_host_are_never_killed(tmp_path: Path, reaper: list[int]) -> None:
    proc = subprocess.Popen(["sleep", "600"], start_new_session=True)
    reaper.append(proc.pid)
    mine = new_owner(pgid=proc.pid)
    write_owner(layout.owner_file(tmp_path), mine)
    assert recover_orphans(tmp_path) == 0  # this process is alive
    other = tmp_path / "other"
    write_owner(layout.owner_file(other), replace(mine, pid=2**22 + 1, hostname="another-host"))
    assert recover_orphans(other) == 0
    assert _alive(proc.pid)


def test_owner_file_roundtrip_and_malformed_is_no_owner(tmp_path: Path) -> None:
    owner = new_owner(pgid=0)
    path = layout.owner_file(tmp_path)
    write_owner(path, owner)
    assert read_owner(path) == owner
    assert owner.start_ticks == start_ticks_of(os.getpid())
    path.write_text("{not json")
    assert read_owner(path) is None
    assert read_owner(tmp_path / "missing") is None


def test_heartbeat_by_counter_on_the_readers_clock(tmp_path: Path) -> None:
    now = [100.0]
    watcher = HeartbeatWatcher(lambda: now[0])
    path = tmp_path / "owner.json"
    owner = OwnerFile(1, 0, 1, "b", "elsewhere", heartbeat=7, tick_s=2.0)
    assert not watcher.is_dead(path, owner)  # first sighting starts the clock
    now[0] += 7.9
    assert not watcher.is_dead(path, owner)  # 4 recorded ticks = 8 s
    now[0] += 0.2
    assert watcher.is_dead(path, owner)
    assert not watcher.is_dead(path, replace(owner, heartbeat=8))  # the counter advanced: alive again


# ---- TG-40 ----


def _limits(budget: int) -> dict[str, str]:
    out = subprocess.run(child_argv(budget, ["cat", "/proc/self/limits"]), capture_output=True, text=True, check=True)
    return {line[:25].strip(): line[25:].split()[0] for line in out.stdout.splitlines()[1:]}


def test_child_rlimits_via_sh_ulimit() -> None:
    limits = _limits(1000)
    assert limit_blocks(1000) == 2
    assert limits["Max file size"] == str(2 * 512)  # ceil(budget / 512) blocks of 512 bytes
    assert limits["Max core file size"] == "0"
    # dash counts blocks, not bytes: `ulimit -f 10` allows 5,120 bytes.
    out = subprocess.run(
        ["/bin/sh", "-c", "ulimit -f 10 && cat /proc/self/limits"], capture_output=True, text=True, check=True
    ).stdout
    assert any(line.startswith("Max file size") and line.split()[3] == "5120" for line in out.splitlines())


def test_a_write_past_the_budget_dies_of_sigxfsz(tmp_path: Path) -> None:
    proc = subprocess.run(
        child_argv(1024, ["/bin/sh", "-c", "head -c 100000 /dev/zero > big"]), cwd=tmp_path, capture_output=True
    )
    assert proc.returncode in (-signal.SIGXFSZ, 128 + signal.SIGXFSZ, 1) and (tmp_path / "big").stat().st_size <= 1024
    assert proc.returncode != 0


def test_the_spawn_code_uses_neither_prlimit_nor_preexec() -> None:
    root = Path(lifecycle.__file__).parent
    for name in ("lifecycle.py", "owner.py", "sweeper.py", "tombstone.py", "rss_ledger.py"):
        text = (root / name).read_text()
        assert "prlimit" not in text and "preexec_fn" not in text, name


async def test_spawn_owned_records_the_group_and_limits(tmp_path: Path, reaper: list[int]) -> None:
    proc, owner = await lifecycle.spawn_owned(
        ["sleep", "600"], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path, budget_bytes=4096, owner_path=layout.owner_file(tmp_path)
    )
    reaper.append(proc.pid)
    assert owner.pgid == proc.pid and owner.group_start_ticks == start_ticks_of(proc.pid) != 0
    assert os.getpgid(proc.pid) == proc.pid
    assert read_owner(layout.owner_file(tmp_path)) == owner
    # exec'd in place: the leader becomes `sleep`. On a loaded host the shell can still be running when the owner file is
    # read, so the command line is read until the exec has happened.
    deadline = time.monotonic() + 30
    while "ulimit" in Path(f"/proc/{proc.pid}/cmdline").read_text() and time.monotonic() < deadline:  # noqa: ASYNC110  (polls /proc: no event to await)
        await asyncio.sleep(0.05)
    assert "ulimit" not in Path(f"/proc/{proc.pid}/cmdline").read_text()
    lifecycle.kill_own_group(proc.pid)()
    await proc.wait()


# ---- TG-28 config check ----


def test_housekeeping_must_be_off() -> None:
    require_housekeeping_off(fetch_config_pairs())
    require_housekeeping_off(fetch_config_pairs(reads=True))
    with pytest.raises(ValueError, match="gc.auto"):
        require_housekeeping_off(HARDENED_BASE)  # the base set alone lets git start gc
    with pytest.raises(ValueError, match="maintenance.auto"):
        require_housekeeping_off([*fetch_config_pairs(), ("maintenance.auto", "true")])


# ---- watchdog ----


class _Status:
    def __init__(self, value: str | None | Exception) -> None:
        self.value = value
        self.reads = 0

    async def __call__(self) -> str | None:
        self.reads += 1
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def _dog(tmp_path: Path, status: _Status, **kw: object) -> tuple[Watchdog, Tombstones, FetchRegistry, list[int]]:
    tomb = Tombstones(tmp_path / "cache")
    registry = FetchRegistry()
    kills: list[int] = []
    stop = registry.register(KEY, os.getpid(), 0)
    dog = Watchdog(KEY, new_owner(), stop, tomb, status, lambda: kills.append(1), **kw)  # type: ignore[arg-type]
    return dog, tomb, registry, kills


async def test_the_stop_event_stops_and_kills(tmp_path: Path) -> None:
    dog, _, registry, kills = _dog(tmp_path, _Status("ACTIVE"))
    task = asyncio.create_task(dog.run(tick_s=0.01))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert registry.request_stop("o1", "c1") == 1
    assert await task is StopReason.EVENT
    assert kills == [1]
    assert registry.request_stop("o1", "other") == 0
    registry.deregister(KEY)
    assert registry.active() == []


async def test_a_tombstone_counts_only_while_deleting_or_gone(tmp_path: Path) -> None:
    status = _Status("DELETING")
    dog, tomb, _, _ = _dog(tmp_path, status, status_every=100)
    assert await dog.tick() is None  # no mark, status not due
    assert tomb.write("o1", "c1")
    assert await dog.tick() is StopReason.TOMBSTONE
    status.value = None  # gone
    assert await dog.tick() is StopReason.TOMBSTONE
    status.value = "ACTIVE"  # a reverted delete whose mark was left behind
    assert await dog.tick() is None
    reads = status.reads
    for _ in range(5):
        assert await dog.tick() is None
    assert status.reads == reads, "a stale mark is not re-read every tick"


async def test_an_unreachable_graph_decides_nothing(tmp_path: Path) -> None:
    dog, tomb, _, kills = _dog(tmp_path, _Status(RuntimeError("graph down")), status_every=1)
    tomb.write("o1", "c1")
    for _ in range(3):
        assert await dog.tick() is None
    assert await dog.check() is None and not kills


async def test_app_status_alone_stops_when_the_tombstone_write_failed(tmp_path: Path) -> None:
    status = _Status("DELETING")
    dog, tomb, _, _ = _dog(tmp_path, status, status_every=3)
    (tmp_path / "cache").write_text("a file where the volume should be")  # ENOTDIR: the write fails
    assert tomb.write("o1", "c1") is False
    assert [await dog.tick() for _ in range(3)] == [None, None, StopReason.DELETING]


async def test_status_is_rate_limited_and_the_tombstone_stat_is_every_tick(tmp_path: Path) -> None:
    status = _Status("ACTIVE")
    dog, _, _, _ = _dog(tmp_path, status, status_every=5)
    for _ in range(10):
        await dog.tick()
    assert (dog.tombstone_stats, dog.status_reads) == (10, 2)
    assert await dog.check() is None  # the persist gate reads the status now
    assert dog.status_reads == 3


async def test_deadline_and_heartbeat(tmp_path: Path) -> None:
    now = [0.0]
    owner_path = layout.owner_file(tmp_path / "w")
    dog, _, _, _ = _dog(tmp_path, _Status("ACTIVE"), owner_path=owner_path, deadline=5.0, monotonic=lambda: now[0])
    write_owner(owner_path, dog.owner)
    await dog.tick()
    await dog.tick()
    stored = read_owner(owner_path)
    assert stored is not None and stored.heartbeat == 2
    now[0] = 5.0
    assert await dog.tick() is StopReason.DEADLINE


# ---- TG-34: two processes, one shared dir, no coordinator ----


def _replica(shared: Path, status: str, every: int = 5) -> tuple[subprocess.Popen[str], int]:
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "status").write_text(status)
    proc = _worker("watch", str(shared), "o1", "c1", extra_env={"STATUS_EVERY": str(every)})
    return proc, _ready(proc)


def _result(proc: subprocess.Popen[str], timeout: float = 10.0) -> str:
    assert proc.stdout is not None
    proc.wait(timeout=timeout)
    return proc.stdout.read().strip()


def test_two_process_stop_via_tombstone(tmp_path: Path, reaper: list[int]) -> None:
    proc, pgid = _replica(tmp_path, "DELETING")
    reaper += [proc.pid, pgid]
    time.sleep(0.2)
    assert _alive(pgid)
    assert Tombstones(tmp_path / "cache").write("o1", "c1")  # replica A handled the delete
    assert _result(proc).startswith("STOPPED tombstone")
    assert _wait_dead(pgid)


def test_two_process_stop_by_status_when_the_tombstone_cannot_be_written(tmp_path: Path, reaper: list[int]) -> None:
    proc, pgid = _replica(tmp_path, "ACTIVE", every=2)
    reaper += [proc.pid, pgid]
    time.sleep(0.2)
    assert _alive(pgid)
    (tmp_path / "status").write_text("DELETING")  # no tombstone at all (ENOSPC on A)
    assert _result(proc).startswith("STOPPED deleting")
    assert _wait_dead(pgid)


def test_two_process_a_stale_tombstone_does_not_stop_a_live_connector(tmp_path: Path, reaper: list[int]) -> None:
    proc, pgid = _replica(tmp_path, "ACTIVE", every=2)
    reaper += [proc.pid, pgid]
    assert Tombstones(tmp_path / "cache").write("o1", "c1")  # a revert that could not remove its mark
    time.sleep(1.0)
    assert proc.poll() is None and _alive(pgid)


# ---- kill_owned_group on a leaderless group ----


def test_kill_owned_group_reaches_members_after_the_leader_died(tmp_path: Path, reaper: list[int]) -> None:
    proc = subprocess.Popen(["/bin/sh", "-c", "sleep 600 & echo $!; exit 0"], stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert proc.stdout is not None
    child = int(proc.stdout.readline())
    proc.wait()
    reaper += [proc.pid, child]
    owner = replace(new_owner(), pid=2**22 + 3, pgid=proc.pid, group_start_ticks=1)
    assert _alive(child) and start_ticks_of(proc.pid) is None  # leader gone, member left in its session
    assert kill_owned_group(owner)
    assert _wait_dead(child)
