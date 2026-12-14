"""Who owns a working dir of the cache, and whether that owner is still there.

Every staging dir and every in-use listing version holds an owner file: the owner's pid, the git group's pgid, the
start times of both (``/proc/<pid>/stat`` field 22), the boot id, the host and a heartbeat *counter*. A counter, not a
mtime, because mtimes on a network file system lag and skew between clients.

A dir is dead when:
- its owner is on this host and the pid is gone, or has another start time (the pid was recycled) or another boot;
- its owner is on another host and the counter has not advanced for ``DEAD_AFTER_TICKS`` of the owner's recorded
  ticks, measured on the *reader's* monotonic clock (``HeartbeatWatcher``).

A process group is killed only when its leader's start time matches the recorded one, so a recycled pid is never hit.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import time
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

from harness_core.repos.git_cli import kill_group, session_members

if TYPE_CHECKING:
    from collections.abc import Callable

DEAD_AFTER_TICKS: Final = 4
_BOOT_ID: Final = Path("/proc/sys/kernel/random/boot_id")


@dataclass(frozen=True, slots=True)
class OwnerFile:
    pid: int
    pgid: int
    start_ticks: int
    boot_id: str
    hostname: str
    heartbeat: int
    # The recorded tick of the owner's watchdog: how long a counter may stand still before a reader on another
    # host calls the owner dead.
    tick_s: float = 1.0
    # The start time of the group leader (``pgid`` is its pid); 0 when no git group was started yet.
    group_start_ticks: int = 0


def start_ticks_of(pid: int) -> int | None:
    """Field 22 of ``/proc/<pid>/stat`` (clock ticks since boot), or None when there is no such process."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            stat = handle.read().decode("ascii", "replace")
    except OSError:
        return None
    # ``pid (comm) state ppid ...``: comm may hold spaces and parentheses, so split after the last one.
    fields = stat.rsplit(")", 1)[-1].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def current_boot_id() -> str:
    try:
        return _BOOT_ID.read_text("ascii").strip()
    except OSError:
        return ""


def new_owner(*, pgid: int = 0, tick_s: float = 1.0) -> OwnerFile:
    """The calling process as an owner, with the git group ``pgid`` it started (0 when none yet)."""
    pid = os.getpid()
    return OwnerFile(
        pid=pid,
        pgid=pgid,
        start_ticks=start_ticks_of(pid) or 0,
        boot_id=current_boot_id(),
        hostname=socket.gethostname(),
        heartbeat=0,
        tick_s=tick_s,
        group_start_ticks=(start_ticks_of(pgid) or 0) if pgid else 0,
    )


def reader_owner_file(directory: Path, pid: int) -> Path:
    """One owner file per reader of a listing version: a single ``owner.json`` can name only one of them."""
    return directory / f"owner.{pid}.json"


def index_owner_file(index_path: Path) -> Path:
    """The owner file of a per-run RepoIndex (``index.<run>.sqlite``), beside it on the same scratch volume."""
    return index_path.with_name(index_path.name + ".owner.json")


def write_owner(path: Path, owner: OwnerFile, *, create_parent: bool = True) -> None:
    """Atomically: a reader sees the old file or the new one, never a half-written one. ``create_parent=False``: a
    directory that is gone stays gone (``FileNotFoundError``)."""
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(asdict(owner), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_owner(path: Path) -> OwnerFile | None:
    """None for a missing, unreadable or malformed file: an owner that cannot be read is not a live owner."""
    try:
        raw = json.loads(path.read_text("utf-8"))
        return OwnerFile(
            pid=int(raw["pid"]),
            pgid=int(raw["pgid"]),
            start_ticks=int(raw["start_ticks"]),
            boot_id=str(raw["boot_id"]),
            hostname=str(raw["hostname"]),
            heartbeat=int(raw["heartbeat"]),
            tick_s=float(raw.get("tick_s", 1.0)),
            group_start_ticks=int(raw.get("group_start_ticks", 0)),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def beat(path: Path, owner: OwnerFile) -> OwnerFile:
    """The next heartbeat, written; returns the owner as written. Raises ``FileNotFoundError`` when the directory is gone:
    a heartbeat never makes a directory its work has removed."""
    nxt = replace(owner, heartbeat=owner.heartbeat + 1)
    write_owner(path, nxt, create_parent=False)
    return nxt


def owner_files(directory: Path) -> list[Path]:
    """``owner.json`` and every ``owner.<pid>.json`` directly in ``directory``."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return sorted(
        directory / n for n in names if n == "owner.json" or (n.startswith("owner.") and n.endswith(".json") and n[6:-5].isdigit())
    )


def is_local(owner: OwnerFile) -> bool:
    return owner.hostname == socket.gethostname() and owner.boot_id == current_boot_id()


def process_is_owner(owner: OwnerFile) -> bool:
    """Whether the recorded process is still the process that wrote the file (same host and boot, same start time)."""
    return is_local(owner) and owner.start_ticks != 0 and start_ticks_of(owner.pid) == owner.start_ticks


def owner_gone_here(owner: OwnerFile) -> bool:
    """Dead for sure: the owner is on this host (or on this host's earlier boot) and no longer the same process."""
    same_host = owner.hostname == socket.gethostname()
    if same_host and owner.boot_id != current_boot_id():
        return True
    return same_host and not process_is_owner(owner)


def kill_owned_group(owner: OwnerFile) -> bool:
    """SIGKILL the git group the owner started, if it is still the one the file names. True when a kill was sent.

    A leader that exists with another start time is a recycled pid: nothing of the old group can remain (a pgid
    stays allocated while any member lives), so nothing is signalled. A leader that is gone with members left is
    still the old group, and is killed.
    """
    if not is_local(owner) or owner.pgid <= 1 or owner.pgid == os.getpgrp():
        return False
    leader = start_ticks_of(owner.pgid)
    if leader is not None and leader != owner.group_start_ticks:
        return False
    if leader is None and not session_members(owner.pgid):
        return False
    kill_group(owner.pgid)
    return True


class HeartbeatWatcher:
    """Judges owners on other hosts by their counters, on this reader's monotonic clock only."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._seen: dict[Path, tuple[int, float]] = {}

    def is_dead(self, path: Path, owner: OwnerFile) -> bool:
        """True once ``owner.heartbeat`` has stood still for ``DEAD_AFTER_TICKS`` of ``owner.tick_s``, as seen here.

        The first sighting starts the clock, so a reader that just started never calls anyone dead.
        """
        now = self._monotonic()
        seen = self._seen.get(path)
        if seen is None or seen[0] != owner.heartbeat:
            self._seen[path] = (owner.heartbeat, now)
            return False
        return now - seen[1] >= DEAD_AFTER_TICKS * owner.tick_s

    def forget(self, path: Path) -> None:
        self._seen.pop(path, None)


@dataclass(frozen=True, slots=True)
class DirOwners:
    """What the owner files of one dir say."""

    live: bool
    dead_local: tuple[OwnerFile, ...]
    any_file: bool


def judge_dir(directory: Path, watcher: HeartbeatWatcher, *, skip_pid: int | None = None) -> DirOwners:
    """Is anything alive that uses ``directory``? ``skip_pid``: ignore this process's own file (it asks about others)."""
    live = False
    dead: list[OwnerFile] = []
    files = owner_files(directory)
    for path in files:
        owner = read_owner(path)
        if owner is None:
            continue
        if skip_pid is not None and owner.pid == skip_pid and is_local(owner):
            continue
        if owner.hostname == socket.gethostname():
            if owner_gone_here(owner):
                dead.append(owner)
            else:
                live = True
        elif watcher.is_dead(path, owner):
            continue
        else:
            live = True
    return DirOwners(live=live, dead_local=tuple(dead), any_file=bool(files))


def recover_orphans(directory: Path, watcher: HeartbeatWatcher | None = None) -> int:
    """At startup or sync start: kill every group a dead local owner left in ``directory`` (start time must match).
    Returns how many kills were sent. Never touches a live owner's group."""
    verdict = judge_dir(directory, watcher or HeartbeatWatcher())
    return sum(1 for owner in verdict.dead_local if kill_owned_group(owner))
