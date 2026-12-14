"""Owner markers for the temp folders and files PipesHub creates, and the sweep that removes the ones their owner left behind.

A folder or file ``<path>`` made here gets ``<path>.owner``: the creating process's pid, its start time (Linux), the host name and the
creation time. The sweep removes an entry matching one of its patterns once it is older than the window and its owner is gone, so a
sandbox or a conversion of a process that was killed does not stay in the temp folder until the container is replaced.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import shutil
import socket
import stat
import tempfile
import time
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

MARKER_SUFFIX = ".owner"

# Every name PipesHub gives a temp entry it marks. alcs-* also covers the Docker and broker sandboxes (alcs-docker-*, alcs-broker-*).
SANDBOX_PATTERNS = ("alcs-*",)
CONVERSION_PREFIX = "pipeshub-conv-"
SHAREPOINT_PEM_PREFIX = "pipeshub-sp-"
# Plain temp files with a prefix of ours. The MCP and MariaDB ones live as long as their client, so they are marked; a PDF parse is short,
# so its unmarked file goes after twice the window.
OWNED_FILE_PATTERNS = ("mcp-stderr-*.log", "mariadb-ca-*.pem", "pipeshub_pdf_*.pdf")
SWEEP_PATTERNS = (*SANDBOX_PATTERNS, f"{CONVERSION_PREFIX}*", f"{SHAREPOINT_PEM_PREFIX}*.pem", *OWNED_FILE_PATTERNS)


def _process_start(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat (start time in clock ticks since boot): with the pid it names one process, even after pid reuse."""
    try:
        fd = os.open(f"/proc/{pid}/stat", os.O_RDONLY)
        try:
            raw = os.read(fd, 4096).decode("ascii", "replace")
        finally:
            os.close(fd)
    except OSError:
        return None
    # The command name (field 2) is in parentheses and may hold spaces or parentheses itself.
    rest = raw[raw.rfind(")") + 2:].split()
    return rest[19] if len(rest) > 19 else None


def marker_path(path: str) -> str:
    return path.rstrip("/\\") + MARKER_SUFFIX


def owner_marker(path: str, *, pin_while_alive: bool = True) -> None:
    """Write ``<path>.owner`` for the current process (atomically). ``pin_while_alive=False`` lets the sweep remove the entry once it is
    past the window even while this process runs: for short-lived work whose own clean-up can be skipped (a client that went away)."""
    pid = os.getpid()
    data = {"pid": pid, "start": _process_start(pid), "host": socket.gethostname(), "created": time.time(), "pin": pin_while_alive}
    target = marker_path(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or ".", prefix=".owner-")
    try:
        try:
            os.write(fd, json.dumps(data).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def drop_owner_marker(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(marker_path(path))


def remove_owned(path: str) -> None:
    """Remove a marked folder or file and its marker; never raises."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            os.unlink(path)
    drop_owner_marker(path)


def owned_mkdtemp(prefix: str, dir: str | None = None, *, pin_while_alive: bool = True) -> str:  # noqa: A002 - tempfile's name
    """``mkdtemp`` with an owner marker. The marker is best effort: without it the sweep still removes the folder, only later."""
    path = tempfile.mkdtemp(prefix=prefix, dir=dir)
    with contextlib.suppress(OSError):
        owner_marker(path, pin_while_alive=pin_while_alive)
    return path


def owned_named_tempfile(prefix: str, suffix: str, mode: str = "w") -> IO[Any]:
    """``NamedTemporaryFile(delete=False)`` with an owner marker (best effort); the caller removes both (``remove_owned``)."""
    handle = tempfile.NamedTemporaryFile(mode=mode, prefix=prefix, suffix=suffix, delete=False)
    with contextlib.suppress(OSError):
        owner_marker(handle.name)
    return handle


def _read_marker(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("pid"), int) else None


def owner_alive(marker: dict[str, Any], *, host: str) -> bool | None:
    """Whether the marker's process still runs; None when the marker is another host's (its pids mean nothing here)."""
    if marker.get("host") != host:
        return None
    if os.name == "nt":
        return None  # os.kill(pid, 0) terminates the process on Windows; treat the owner as alive
    pid = marker["pid"]
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # exists, owned by another user
    except OSError:
        return False
    start = marker.get("start")
    if start is not None:
        now = _process_start(pid)
        if now is not None and now != start:
            return False  # the pid was reused by a later process
    return True


@dataclass
class SweepResult:
    removed: int = 0       # would-remove in a dry run
    kept_alive: int = 0    # the owner runs (or is another host's)
    kept_young: int = 0
    failed: int = 0


def _uid() -> int | None:
    return os.getuid() if hasattr(os, "getuid") else None


def _remove(path: str, *, is_dir: bool) -> None:
    if is_dir:
        shutil.rmtree(path)
    else:
        os.unlink(path)


def sweep(root: str, patterns: Sequence[str], max_age_s: float, *, dry_run: bool, now: float | None = None) -> SweepResult:
    """Remove the entries of ``root`` matching ``patterns`` whose owner is gone and that are older than ``max_age_s``.

    Never follows a symlink, never leaves ``root`` and skips entries of another user. Kept: anything younger than the window; an entry whose
    marker names a live process of this host (unless the marker does not pin it); an entry of another host's process, or with no marker (made
    before markers), until twice the window. A marker whose entry is gone is removed with the same age rule.
    """
    result = SweepResult()
    now = time.time() if now is None else now
    host, uid = socket.gethostname(), _uid()
    try:
        entries = list(os.scandir(root))
    except OSError:
        return result
    names = {e.name for e in entries}
    for entry in entries:
        name = entry.name
        if name.endswith(MARKER_SUFFIX):
            base = name[: -len(MARKER_SUFFIX)]
            if base in names or not any(fnmatch.fnmatchcase(base, p) for p in patterns):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid) or now - st.st_mtime < max_age_s:
                continue
            if not dry_run:
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)
            continue
        if not any(fnmatch.fnmatchcase(name, p) for p in patterns):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or (uid is not None and st.st_uid != uid):
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        if not is_dir and not stat.S_ISREG(st.st_mode):
            continue
        mpath = marker_path(entry.path)
        try:
            age = now - max(st.st_mtime, os.lstat(mpath).st_mtime)
        except OSError:
            age = now - st.st_mtime
        if age < max_age_s:
            result.kept_young += 1
            continue
        marker = _read_marker(mpath)
        if marker is None:
            if age < 2 * max_age_s:
                result.kept_young += 1
                continue
        else:
            alive = owner_alive(marker, host=host)
            if alive is None and age < 2 * max_age_s:
                result.kept_alive += 1
                continue
            if alive and marker.get("pin", True) is not False:
                result.kept_alive += 1
                continue
        if dry_run:
            result.removed += 1
            continue
        try:
            _remove(entry.path, is_dir=is_dir)
        except OSError:
            result.failed += 1
            continue
        with contextlib.suppress(OSError):
            os.unlink(mpath)
        result.removed += 1
    return result


def sweep_temp_root(max_age_s: float, *, dry_run: bool, now: float | None = None) -> SweepResult:
    """The sweep of this host's temp folder with every PipesHub pattern."""
    return sweep(tempfile.gettempdir(), SWEEP_PATTERNS, max_age_s, dry_run=dry_run, now=now)
