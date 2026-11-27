"""Starting, watching and stopping the git processes of the cache.

- ``child_argv`` / ``spawn_owned``: git runs under ``setpriv --pdeathsig KILL`` and a ``/bin/sh`` that sets the core
  and file-size limits, in its own session, with an owner file naming it (so a crash of this process leaves a
  group the next start can find and kill).
- ``FetchRegistry``: in-process stop events per repository (the OSS stop channel).
- ``Watchdog``: per fetch, once a tick: heartbeat, stop event, tombstone ``stat``, rate-limited app status. It kills
  its own process group. This works on every replica of a shared volume with no coordinator.
- ``require_housekeeping_off``: git must never start a background gc or maintenance (it detaches with ``setsid`` and
  escapes the group kill).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Final, Protocol

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.owner import OwnerFile
from app.connectors.core.base.content_cache.tombstone import Tombstones
from app.connectors.core.base.content_cache.types import RepoKey, StopReason
from harness_core.repos.git_cli import (
    HOUSEKEEPING_OFF,
    config_pairs,
    kill_group,
    session_members,
)

logger = logging.getLogger(__name__)

APP_STATUS_DELETING: Final = "DELETING"
# dash's ``ulimit -f`` counts 512-byte blocks (``ulimit -f 10`` allows 5,120 bytes).
ULIMIT_BLOCK: Final = 512
_SH_SCRIPT: Final = 'ulimit -c 0 && ulimit -f "$1" && shift && exec "$@"'


def limit_blocks(budget_bytes: int) -> int:
    return max(1, -(-budget_bytes // ULIMIT_BLOCK))


def child_argv(budget_bytes: int, argv: Sequence[str]) -> list[str]:
    """The spawn chain: pdeathsig, no core file, a file-size limit of ``budget_bytes``, then ``argv`` exec'd in place
    (the group leader is git itself). Nothing runs in the child between fork and exec."""
    return [
        "setpriv", "--pdeathsig", "KILL", "--", "/bin/sh", "-c", _SH_SCRIPT, "sh",
        str(limit_blocks(budget_bytes)), *argv,
    ]  # fmt: skip


async def spawn_owned(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    budget_bytes: int,
    owner_path: Path,
    tick_s: float = 1.0,
    stdin: int | None = None,
    stdout: int | None = asyncio.subprocess.PIPE,
    stderr: int | None = asyncio.subprocess.PIPE,
) -> tuple[asyncio.subprocess.Process, OwnerFile]:
    """Start ``argv`` in a new session from the calling (event-loop) thread, then record who owns the group.
    pdeathsig is tied to the spawning thread, which is why this is never run from an executor."""
    process = await asyncio.create_subprocess_exec(
        *child_argv(budget_bytes, argv), env=dict(env), cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr,
        start_new_session=True,
    )  # fmt: skip
    owner = owner_mod.new_owner(pgid=process.pid, tick_s=tick_s)
    try:
        owner_mod.write_owner(owner_path, owner)
    except OSError:
        kill_group(process.pid)
        raise
    return process, owner


def fetch_config_pairs(*, reads: bool = False) -> tuple[tuple[str, str], ...]:
    """The hardened pairs with background housekeeping off: what every git command of the cache is run with."""
    return (*config_pairs(reads=reads), *HOUSEKEEPING_OFF)


def require_housekeeping_off(pairs: Sequence[tuple[str, str]]) -> None:
    """Refuse a config that lets git start gc or maintenance."""
    have = dict(pairs)
    missing = [k for k, v in HOUSEKEEPING_OFF if have.get(k) != v]
    if missing:
        raise ValueError(f"git config must switch background housekeeping off: {', '.join(missing)}")


def background_leftovers(git_dir: Path, session: int) -> list[str]:
    """What a finished command must not leave behind: a ``gc.pid`` or a live member of its session."""
    found = [f"gc.pid in {git_dir.name}"] if (git_dir / "gc.pid").exists() else []
    found += [f"process {pid} in session {session}" for pid in session_members(session)]
    return found


class StopSignal(Protocol):
    def reason(self) -> StopReason | None: ...


class _Event:
    def __init__(self) -> None:
        self.stopped = False

    def reason(self) -> StopReason | None:
        return StopReason.EVENT if self.stopped else None


class FetchRegistry:
    """In-process stop events per repository. A distributed coordinator can add a channel behind the same Protocol."""

    def __init__(self) -> None:
        self._events: dict[RepoKey, _Event] = {}
        self._groups: dict[RepoKey, tuple[int, int]] = {}

    def register(self, key: RepoKey, pid: int, pgid: int) -> StopSignal:
        event = self._events.setdefault(key, _Event())
        self._groups[key] = (pid, pgid)
        return event

    def request_stop(self, org_id: str, connector_id: str) -> int:
        """Set the stop event of every fetch of the connector; returns how many were registered."""
        hit = [k for k in self._events if k.org_id == org_id and k.connector_id == connector_id]
        for key in hit:
            self._events[key].stopped = True
        return len(hit)

    def deregister(self, key: RepoKey) -> None:
        self._events.pop(key, None)
        self._groups.pop(key, None)

    def active(self) -> list[RepoKey]:
        return list(self._events)


class _Unreachable:
    pass


class Watchdog:
    """One tick: heartbeat, stop event, tombstone ``stat`` (every tick), app status (every ``status_every`` ticks, and
    at once when a tombstone is seen). A tombstone counts only while the connector is DELETING or gone; a status that
    cannot be read decides nothing. ``check`` is the same test with the status forced, for before a chunk's persist."""

    def __init__(
        self,
        key: RepoKey,
        owner: OwnerFile,
        stop: StopSignal,
        tombstones: Tombstones,
        app_status: Callable[[], Awaitable[str | None]],
        kill: Callable[[], None],
        *,
        owner_path: Path | None = None,
        status_every: int = 5,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.key = key
        self.owner = owner
        self.stop = stop
        self.tombstones = tombstones
        self.app_status = app_status
        self.kill = kill
        self.owner_path = owner_path
        self.status_every = max(1, status_every)
        self.deadline = deadline
        self._monotonic = monotonic
        self.ticks = 0
        self.status_reads = 0
        self.tombstone_stats = 0
        self._stale_until = 0

    async def check(self, *, force_status: bool = True) -> StopReason | None:
        """The three stop signals now. No kill: the caller decides (a persist gate just stops writing)."""
        self.ticks += 1
        if self.owner_path is not None:
            with contextlib.suppress(OSError):
                self.owner = await asyncio.to_thread(owner_mod.beat, self.owner_path, self.owner)
        if (reason := self.stop.reason()) is not None:
            return reason
        if self.deadline is not None and self._monotonic() >= self.deadline:
            return StopReason.DEADLINE
        self.tombstone_stats += 1
        marked = self.tombstones.exists(self.key.org_id, self.key.connector_id)
        due = self.ticks % self.status_every == 0 or (marked and self.ticks >= self._stale_until)
        if not (force_status or due):
            return None
        status = await self._status()
        if isinstance(status, _Unreachable):
            return None
        if status is None or status == APP_STATUS_DELETING:
            return StopReason.TOMBSTONE if marked else StopReason.DELETING
        self._stale_until = self.ticks + self.status_every
        return None

    async def tick(self) -> StopReason | None:
        return await self.check(force_status=False)

    async def _status(self) -> str | None | _Unreachable:
        self.status_reads += 1
        try:
            return await self.app_status()
        except Exception as exc:
            logger.warning("watchdog.status_unreadable error_class=%s", type(exc).__name__)
            return _Unreachable()

    async def run(self, tick_s: float = 1.0) -> StopReason | None:
        """Tick until a stop signal; kill the group then. Ends with None only when cancelled by the caller's task."""
        while True:
            reason = await self.tick()
            if reason is not None:
                self.kill()
                return reason
            await asyncio.sleep(tick_s)


def kill_own_group(pgid: int) -> Callable[[], None]:
    def kill() -> None:
        if pgid > 1 and pgid != os.getpgrp():
            kill_group(pgid)

    return kill




def claim(directory: Path) -> None:
    """Mark ``directory`` (a staging dir) as in use by this process: writes its ``owner.json``. The fetch's own
    group is recorded afterwards by ``spawn_owned``, which rewrites the file with the group's pgid."""
    owner_mod.write_owner(layout.owner_file(directory), owner_mod.new_owner())


def claim_reader(directory: Path) -> Path:
    """Mark a listing version as in use by this process (``owner.<pid>.json``); the caller removes the returned file
    when it is done. The sweeper removes an old version only when no such file names a live process."""
    path = owner_mod.reader_owner_file(directory, os.getpid())
    owner_mod.write_owner(path, owner_mod.new_owner())
    return path
