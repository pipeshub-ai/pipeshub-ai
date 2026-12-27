"""Scratch files on disk, owned by one process run.

Two users share this code: the KB push spool (``connectors/sources/localKB/push/spool.py``) and the
indexing service's record spool below, which holds the body of a large download so the process
does not keep it in memory.

Run directories
    A run directory is created under a ``.new-`` name, its ``.alive`` file is locked (``flock``, held
    for the life of the process), and only then renamed to ``run-<host>-<id>``. The sweeper removes a
    ``run-`` directory only when it can take that lock (its owner is gone) and the directory is older
    than a floor, so a live process is never swept, whatever the interleaving. A lock error other than
    "held" means skip, at any age: a failed probe says nothing about the owner. A descriptor inherited
    by a forked child keeps a directory alive after its owner died (a leak, never an early delete).

Record spool
    One ``SpoolHandle`` per record run, made when the download starts and released, synchronously, in
    the handler's ``finally``. A handle is never trimmed by age while it is live. It never goes into a
    message payload. A run that cannot take its lock does not spool at all (the body then stays in
    memory, counted), and a root on a network or memory-backed file system disables the spool.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import errno
import hashlib
import logging
import mmap
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import TYPE_CHECKING, Final

from app.exceptions.non_retryable import NonRetryableError
from app.utils.env_config import env_int

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

try:
    import fcntl
except ImportError:  # no flock on this platform: a run then goes by age only (the record spool is off)
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

RUN_PREFIX: Final = "run-"
NEW_PREFIX: Final = ".new-"
TRASH_PREFIX: Final = ".trash-"
ALIVE: Final = ".alive"
#: Each run's outstanding grant (reserved minus written), read by every other live run's admission check.
GRANT: Final = ".grant"
#: Held for a moment by whoever admits a reservation, so concurrent runs on one volume count each other's grants.
ADMISSION_LOCK: Final = ".admission.lock"
DISK_FULL: Final = (errno.ENOSPC, errno.EDQUOT)
#: File systems where ``flock`` cannot be trusted across processes or hosts, and memory-backed ones where
#: the spool would count as the container's memory. ``fuse`` matches ``fuse.*`` too.
UNSAFE_FSTYPE_PREFIXES: Final = ("nfs", "cifs", "smb", "9p", "fuse")
MEMORY_FSTYPES: Final = ("tmpfs", "ramfs", "devtmpfs")


class SpoolFull(Exception):
    """A write found no room: ENOSPC, an exhausted quota, or the spool budget. Never a reason to hold the body in memory."""


class SpoolBudgetFull(SpoolFull):
    """The spool's byte budget (or its free-space reserve) leaves no room for this record."""


class SpoolBodyTooLarge(NonRetryableError):
    """A body of unknown length grew past the whole spool budget. Not a wait (no room would ever be enough) and not
    a memory fallback. Terminal: a retry would download the same body to the same refusal, so the record fails
    once with this reason (raise the budget, or serve the file with a Content-Length, and index it again)."""


class _GrantUnknown(Exception):
    """Another live run's grant could not be read: admission cannot know what it holds."""


class SpoolUnavailable(Exception):
    """No usable spool file could be opened (no lock, wrong owner, read-only, unsupported file system)."""


# ---- run directories -------------------------------------------------------------------------------------


def _age(path: str, now: float) -> float | None:
    try:
        return now - os.stat(path, follow_symlinks=False).st_mtime
    except OSError:
        return None


def owner_state(path: str) -> str:
    """``dead`` (lock taken and released), ``alive`` (held), ``none`` (no lock file), ``error`` (the probe failed)
    or ``unknown`` (no flock on this platform)."""
    if fcntl is None:
        return "unknown"
    try:
        fd = os.open(os.path.join(path, ALIVE), os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return "none"
    except OSError:
        return "error"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "alive"
        except OSError:
            return "error"
        return "dead"
    finally:
        os.close(fd)


def _remove_tree(path: str) -> bool:
    """Remove a directory tree; ``True`` only when this call removed it. A tree another sweeper removed first is
    benign (not counted), and one that could not be removed is left for the next sweep (not counted)."""
    failed: list[BaseException] = []
    gone_first = False

    def note(_func: object, failed_path: str, exc: BaseException) -> None:
        nonlocal gone_first
        if not isinstance(exc, FileNotFoundError):
            failed.append(exc)
        elif failed_path == path:
            gone_first = True

    shutil.rmtree(path, onexc=note)
    return not failed and not gone_first and not os.path.lexists(path)


def sweep_runs(
    root: str,
    *,
    floor_s: float,
    no_lock_age_s: float | None,
    unlockable_age_s: float,
    leftover_age_s: float,
    label: str,
    now: float | None = None,
) -> int:
    """Remove the directories of runs that ended; returns how many. Blocking: call it in a thread from the loop.

    ``no_lock_age_s`` is the age at which a ``run-`` directory with no lock file goes; ``None`` never removes
    one (a spool that does not create lockless runs has none that is not somebody's live run)."""
    now = time.time() if now is None else now
    removed = unprobed = 0
    if not os.path.isdir(root):
        return 0
    for entry in os.scandir(root):
        if not entry.is_dir(follow_symlinks=False):
            continue
        age = _age(entry.path, now)
        if age is None:
            continue
        name = entry.name
        if name.startswith(RUN_PREFIX):
            state = owner_state(entry.path)
            unprobed += state == "error"
            doomed = (
                (state == "dead" and age > floor_s)
                or (state == "none" and no_lock_age_s is not None and age > no_lock_age_s)
                or (state == "unknown" and age > unlockable_age_s)
            )
        elif name.startswith(NEW_PREFIX):
            doomed = age > leftover_age_s and owner_state(entry.path) in ("dead", "none")
        elif name.startswith(TRASH_PREFIX):
            doomed = age > leftover_age_s
        else:
            continue
        if doomed and _remove_tree(entry.path):
            removed += 1
    if unprobed:
        logger.warning("the %s sweep skipped %d run directories whose lock could not be probed", label, unprobed)
    return removed


def spool_report(root: str, mountinfo: str = "/proc/self/mountinfo") -> dict[str, str]:
    """The file system the spool lives on: ``{"fstype", "mount"}`` ("unknown" when it cannot be read)."""
    unknown = {"fstype": "unknown", "mount": "unknown"}
    try:
        with open(mountinfo, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return unknown
    target = os.path.realpath(root)
    best: tuple[int, dict[str, str]] | None = None
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields, rest = left.split(), right.split()
        if not sep or len(fields) < 5 or not rest:
            continue
        mount = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")
        inside = target == mount or target.startswith(mount.rstrip("/") + "/")
        if inside and (best is None or len(mount) >= best[0]):
            best = (len(mount), {"fstype": rest[0], "mount": mount})
    return best[1] if best else unknown


def fstype_refusal(fstype: str) -> str | None:
    """Why a file system cannot hold the record spool, or ``None``."""
    if fstype.startswith(UNSAFE_FSTYPE_PREFIXES):
        return f"file system {fstype} cannot be trusted with flock"
    if fstype in MEMORY_FSTYPES:
        return f"file system {fstype} is memory-backed"
    return None


def _host_tag() -> str:
    return "".join(c if c.isalnum() or c in ".-" else "_" for c in socket.gethostname())[:40] or "host"


class RunDirs:
    """One process run's locked directory under *root*."""

    def __init__(
        self,
        root: str,
        *,
        host_in_name: bool = False,
        require_lock: bool = False,
        disk_full: Callable[[], BaseException] = SpoolFull,
    ) -> None:
        self.root = root
        self._disk_full = disk_full
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
        except OSError as e:
            if e.errno in DISK_FULL:
                raise self._disk_full() from e
            raise
        name = uuid.uuid4().hex
        if host_in_name:
            name = f"{_host_tag()}-{name}"
        self.dir = os.path.join(self.root, f"{RUN_PREFIX}{name}")
        self._lock_fd: int | None = None
        try:
            self._create_locked(os.path.join(self.root, f"{NEW_PREFIX}{name}"))
        except OSError as e:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            if require_lock:
                if e.errno in DISK_FULL:  # no room to make the run: a wait, never a reason to hold bodies in memory
                    raise self._disk_full() from e
                raise SpoolUnavailable(f"the spool run could not take its lock (errno {e.errno})") from e
            # A full disk here must not fail every push: run without the lock; the sweeper then keeps the
            # directory for the long age and the push that cannot write answers by itself.
            logger.warning("the push spool could not take its lock file (errno %s); running without it", e.errno)
            with contextlib.suppress(OSError):
                os.makedirs(self.dir, mode=0o700, exist_ok=True)

    def _create_locked(self, tmp: str) -> None:
        os.makedirs(tmp, mode=0o700)
        try:
            fd = os.open(os.path.join(tmp, ALIVE), os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
            if fcntl is not None:
                self._lock_fd = fd
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                os.close(fd)
            os.rename(tmp, self.dir)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def close(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._lock_fd)
            self._lock_fd = None


# ---- record spool ----------------------------------------------------------------------------------------

#: A dead owner's directory younger than this stays: the held lock proves liveness, so the floor is short.
RECORD_FLOOR_S: Final = 60.0
RECORD_SWEEP_INTERVAL_S: Final = 300.0
#: How soon a grant whose shrink could not be written is written again, by the sweep task, so an owner left idle does
#: not keep the overstated figure (and the other runs' admissions waiting on it) until its next reservation.
GRANT_RETRY_S: Final = 5.0
RECORD_LEFTOVER_AGE_S: Final = 3600.0
#: Worst case for a directory left by a crash: floor plus one sweep interval.
RECORD_DEAD_DIR_BOUND_S: Final = RECORD_FLOOR_S + RECORD_SWEEP_INTERVAL_S
DEFAULT_THRESHOLD_BYTES: Final = 16 * 1024 * 1024
BUDGET_CAP_BYTES: Final = 8 * 1024 ** 3
FREE_RESERVE_BYTES: Final = 2 * 1024 ** 3
#: A handle that outgrows its reservation (no length known up front) reserves in steps of this size.
GROW_STEP_BYTES: Final = 64 * 1024 * 1024
#: A body of unknown length is moved to a file once it passes this, below the threshold.
UNKNOWN_LENGTH_SPOOL_AT_BYTES: Final = 4 * 1024 * 1024
#: How long a record that found the spool full waits before it is delivered again.
REQUEUE_DELAY_S: Final = 30.0
_RETRY_CREATE_AFTER_S: Final = 60.0


def spool_threshold_bytes() -> int:
    """``INDEXING_SPOOL_THRESHOLD_BYTES``: a download at or above this is written to disk (default 16 MiB)."""
    value = env_int("INDEXING_SPOOL_THRESHOLD_BYTES", DEFAULT_THRESHOLD_BYTES)
    return value if value > 0 else DEFAULT_THRESHOLD_BYTES


def default_spool_dir() -> str:
    """A subdirectory of the service's data directory, never ``/tmp`` (mode 1777, often memory-backed)."""
    configured = os.environ.get("INDEXING_SPOOL_DIR")
    if configured:
        return configured
    data = os.environ.get("PIPESHUB_DATA_DIR") or "/data/pipeshub"
    if not os.path.isdir(data):
        data = os.path.join(os.path.expanduser("~"), ".pipeshub")
    return os.path.join(data, "indexing-spool")


def default_budget_bytes(root: str) -> int:
    """``INDEXING_SPOOL_BUDGET_BYTES``, else ``min(25 % of the free space, 8 GiB)``."""
    configured = env_int("INDEXING_SPOOL_BUDGET_BYTES", 0)
    if configured > 0:
        return configured
    try:
        st = os.statvfs(root)
        free = st.f_bavail * st.f_frsize
    except OSError:
        return 0
    return min(free // 4, BUDGET_CAP_BYTES)


def _free_bytes(root: str) -> int | None:
    try:
        st = os.statvfs(root)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


#: A file is hashed in pieces of this size, so a hash holds one piece and not the file.
HASH_CHUNK_BYTES: Final = 1024 * 1024


def hash_path(path: str, factory: Callable[[], hashlib._Hash] = hashlib.sha256) -> str:
    """Hex digest of the file at *path*, read in ``HASH_CHUNK_BYTES`` pieces. Blocking."""
    digest = factory()
    with open(path, "rb") as f:
        while piece := f.read(HASH_CHUNK_BYTES):
            digest.update(piece)
    return digest.hexdigest()


class SpoolHandle:
    """One record run's spool file. ``release()`` is synchronous and idempotent: it closes and unlinks the
    file and gives back the reservation. A handle is never put in a payload and never age-trimmed while live."""

    def __init__(self, spool: RecordSpool, path: str, fd: int, reserved: int) -> None:
        self._spool = spool
        self.path = path
        self._fd: int | None = fd
        self.reserved = reserved
        self.size = 0
        self.released = False
        self._lock = threading.Lock()
        # A write runs in a thread that a cancel does not stop. While one is in flight, release() leaves the fd and
        # the reservation to it, so the fd is never closed under it (its number could be reused) and a reservation
        # it grows after release() is still given back, exactly once.
        self._writing = False
        self._given_back = False
        # Hard links to the file under another name (a reader that decides the format by the extension), removed
        # with it.
        self._aliases: list[str] = []

    def write(self, data: bytes | memoryview | bytearray) -> None:
        """Append *data*. Blocking: call it in a thread from the loop."""
        with self._lock:
            if self.released or self._fd is None:
                raise SpoolUnavailable("the spool file is closed")
            self._writing = True
            fd = self._fd
        try:
            need = self.size + len(data)
            if need > self.reserved:
                self._spool._grow(self, need)
            try:
                view = memoryview(data)
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
            except OSError as e:
                if e.errno in DISK_FULL:
                    raise SpoolFull("the spool volume is full") from e
                raise
            self.size = need
            self._spool._note_written(len(data))
        finally:
            with self._lock:
                self._writing = False
                finish = self.released
            if finish:
                self._close_and_give_back()

    def _close_and_give_back(self) -> None:
        with self._lock:
            if self._writing or self._given_back:
                return
            self._given_back = True
            fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        self._spool._give_back(self.reserved, self.size)
        self.reserved = 0

    def close_writer(self) -> None:
        with self._lock:
            if self._fd is not None and not self._writing:
                with contextlib.suppress(OSError):
                    os.close(self._fd)
                self._fd = None

    def read_bytes(self) -> bytes:
        """The whole file. Blocking. The way for a parser that cannot read a file: one full copy in memory."""
        with open(self.path, "rb") as f:
            return f.read()

    def replace_content(self, data: bytes) -> None:
        """Put *data* in the file in place of what it holds. Blocking. Only for content no larger than what it
        replaces (a file taken out of the envelope around it), which the reservation already covers. A release
        that lands meanwhile is finished here, as for ``write``, so the accounting is given back once."""
        with self._lock:
            if self.released:
                raise SpoolUnavailable("the spool file is closed")
            self._writing = True
        try:
            shrink = self.size - len(data)
            if shrink < 0:
                raise ValueError("the replacement is larger than the spool file")
            with open(self.path, "r+b") as f:  # never creates: a released handle's file stays gone
                f.write(data)
                f.truncate()
            self.size = len(data)
            self._spool._give_back(0, shrink)
        finally:
            with self._lock:
                self._writing = False
                finish = self.released
            if finish:
                self._close_and_give_back()

    def read_head(self, nbytes: int) -> bytes:
        """The first *nbytes* of the file (fewer if it is shorter). Blocking."""
        with open(self.path, "rb") as f:
            return f.read(nbytes)

    def hash_file(self, factory: Callable[[], hashlib._Hash] = hashlib.sha256) -> str:
        """Hex digest of the whole file, read in ``HASH_CHUNK_BYTES`` pieces: the same digest as of its bytes,
        with no whole-file buffer. Blocking: call it in a thread from the loop."""
        return hash_path(self.path, factory)

    @contextlib.contextmanager
    def mapped(self) -> Iterator[memoryview]:
        """The file as a read-only memory map, for a reader that looks at a few places in it (the pages the kernel
        loads are file cache, not the process's own memory). Blocking."""
        with open(self.path, "rb") as f:
            if os.fstat(f.fileno()).st_size == 0:
                yield memoryview(b"")
                return
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            view = memoryview(mm)
            try:
                yield view
            finally:
                # A slice a reader still holds keeps the map open until it is dropped.
                with contextlib.suppress(BufferError):
                    view.release()
                with contextlib.suppress(BufferError):
                    mm.close()

    def link_as(self, suffix: str) -> str:
        """A path to the same file ending in *suffix* (a hard link, no copy), for a reader that decides the format
        from the name. Removed by ``release()``. ``OSError`` when the file system cannot link: read the bytes."""
        with self._lock:
            if self.released:
                raise SpoolUnavailable("the spool file is closed")
            if not suffix:
                return self.path  # no extension to add: the file itself (a link onto itself would fail)
            alias = f"{self.path}{suffix}"
            if alias not in self._aliases:
                os.link(self.path, alias)
                self._aliases.append(alias)
            return alias

    def release(self) -> None:
        """Remove the file and give back the reservation. Synchronous and never waits: safe in a ``finally`` on
        cancellation. A write still in flight (a cancelled thread) closes the fd and gives the reservation back
        when it ends."""
        with self._lock:
            if self.released:
                return
            self.released = True
        with contextlib.suppress(OSError):
            os.unlink(self.path)
        for alias in self._aliases:
            with contextlib.suppress(OSError):
                os.unlink(alias)
        self._close_and_give_back()


class RecordSpool(RunDirs):
    """The indexing service's record spool: a locked run directory plus a byte budget."""

    def __init__(self, root: str, *, budget_bytes: int | None = None, host_in_name: bool = True) -> None:
        super().__init__(root, host_in_name=host_in_name, require_lock=True)
        self.fstype = spool_report(root)
        self.budget = default_budget_bytes(root) if budget_bytes is None else budget_bytes
        self._reserved = 0
        # Bytes the handles have written: they are already out of the volume's free space, so the free-space check
        # counts only the reserved-but-unwritten rest.
        self._written = 0
        self._written_since_grant = 0
        self._grant_warned = False
        self._grant_unknown_warned = False
        # The grant file overstates what this run holds: its last shrink could not be written.
        self._grant_stale = False
        self._budget_lock = threading.Lock()
        self._sweeper: asyncio.Task[None] | None = None
        self._admission_fd: int | None = None
        try:
            if fcntl is not None:
                self._admission_fd = os.open(
                    os.path.join(root, ADMISSION_LOCK), os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600
                )
        except OSError as e:
            self.close()
            if e.errno in DISK_FULL:
                raise SpoolFull("the spool volume is full") from e
            raise SpoolUnavailable(f"the spool admission lock could not be opened (errno {e.errno})") from e

    def close(self) -> None:
        super().close()
        fd, self._admission_fd = getattr(self, "_admission_fd", None), None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    @property
    def reserved_bytes(self) -> int:
        return self._reserved

    @contextlib.contextmanager
    def _admission(self) -> Iterator[None]:
        """The volume-wide admission lock: held for one free-space check and one grant file write."""
        fd = self._admission_fd
        if fd is None or fcntl is None:
            yield
            return
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)

    def _others_outstanding(self) -> int:
        """What the other live runs on this volume have been granted and not yet written, from their grant files.

        A dead run (its lock can be taken) or one without a lock file counts nothing. A live run with no grant file
        has not reserved yet and counts nothing. A live run whose grant cannot be read, or a run whose lock cannot be
        probed, has a grant this check cannot see: ``_GrantUnknown``, so admission refuses rather than guess (the
        files are replaced atomically, so this is an I/O or permission fault, never a half-written number)."""
        total = 0
        try:
            entries = list(os.scandir(self.root))
        except OSError as e:
            raise _GrantUnknown(f"the spool root cannot be listed (errno {e.errno})") from e
        for entry in entries:
            if not entry.name.startswith(RUN_PREFIX) or entry.path == self.dir:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue  # removed since the listing: gone, holds nothing
            except OSError as e:
                raise _GrantUnknown("a spool run's directory cannot be inspected") from e
            state = owner_state(entry.path)
            if state == "error":
                raise _GrantUnknown("a spool run's lock cannot be probed")
            if state != "alive":
                continue
            try:
                with open(os.path.join(entry.path, GRANT), "rb") as f:
                    total += max(0, int(f.read(32).strip() or 0))
            except FileNotFoundError:
                continue  # a live run that has not reserved yet
            except (OSError, ValueError) as e:
                raise _GrantUnknown("a live spool run's grant cannot be read") from e
        return total

    def _publish_grant(self, *, strict: bool = False) -> None:
        """Write this run's outstanding grant for the other runs' admission checks. Atomic (a reader never sees half a
        number). Call with the budget lock held. *strict* (a grant that grows) raises the ``OSError``; a grant that
        shrinks only warns, since the file it leaves overstates, which keeps the others' checks safe."""
        outstanding = max(0, self._reserved - self._written)
        self._written_since_grant = 0
        tmp = os.path.join(self.dir, GRANT + ".tmp")
        try:
            with open(tmp, "w", encoding="ascii") as f:
                f.write(str(outstanding))
            os.replace(tmp, os.path.join(self.dir, GRANT))
        except OSError as e:
            if strict:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            self._grant_stale = True
            if not self._grant_warned:
                self._grant_warned = True
                logger.warning("the indexing spool could not write its grant file (errno %s)", e.errno)
            return
        self._grant_stale = False

    def retry_stale_grant(self) -> bool:
        """Write the grant again if its last shrink could not be written; whether it is still stale."""
        with self._budget_lock:
            if self._grant_stale:
                self._publish_grant()
            return self._grant_stale

    def reserve(self, nbytes: int) -> None:
        """Take *nbytes* of the budget, or raise ``SpoolBudgetFull``. Also refuses when the volume's free space
        after this record would drop under the reserve, counting what every live run on the volume has been granted
        and not yet written (under the volume's admission lock)."""
        with self._budget_lock:
            if self._reserved + nbytes > self.budget:
                raise SpoolBudgetFull("the spool budget is spent")
            with self._admission():
                # The others' grants are read before the free space, never after: a writer shrinks its grant only once
                # its bytes are on the volume, so any interleaving counts a write twice (refused early, safe) or once,
                # never neither.
                try:
                    others = self._others_outstanding()
                except _GrantUnknown as e:
                    # Room another live run may hold is room this one cannot grant: a wait, not a fallback.
                    if not self._grant_unknown_warned:
                        self._grant_unknown_warned = True
                        logger.warning("the indexing spool cannot read another run's grant; admissions wait: %s", e)
                    raise SpoolBudgetFull(str(e)) from e
                free = _free_bytes(self.root)
                # What is granted but not yet written is still to come out of the free space; what is written already has.
                promised = max(0, self._reserved - self._written) + others
                if free is not None and free - promised - nbytes < FREE_RESERVE_BYTES:
                    raise SpoolBudgetFull("the spool volume would drop under its free-space reserve")
                self._reserved += nbytes
                try:
                    # A grant the other runs cannot see is room they could grant again: an increase that cannot be
                    # published is not granted.
                    self._publish_grant(strict=True)
                except OSError as e:
                    self._reserved -= nbytes
                    if getattr(e, "errno", None) in DISK_FULL:
                        raise SpoolFull("the spool volume has no room for its grant file") from e
                    raise SpoolUnavailable(f"the spool could not publish its grant (errno {e.errno})") from e

    def _give_back(self, nbytes: int, written: int = 0) -> None:
        with self._budget_lock:
            self._reserved = max(0, self._reserved - nbytes)
            self._written = max(0, self._written - written)
            self._publish_grant()

    def _note_written(self, nbytes: int) -> None:
        with self._budget_lock:
            self._written += nbytes
            self._written_since_grant += nbytes
            if self._written_since_grant >= GROW_STEP_BYTES:
                self._publish_grant()  # the file only ever overstates between refreshes

    def _grow(self, handle: SpoolHandle, need: int) -> None:
        if need > self.budget:
            raise SpoolBodyTooLarge(f"the body is larger than the spool budget ({self.budget} bytes)")
        # A whole step where the budget has it, else what the body needs now (a step past the budget is a refusal
        # for room that is there).
        required = need - handle.reserved
        step = max(required, min(GROW_STEP_BYTES, self.budget - self._reserved))
        try:
            self.reserve(step)
        except SpoolBudgetFull:
            # The whole step was refused (budget or free space): ask for just what the body needs now.
            if step <= required:
                raise
            step = required
            self.reserve(step)
        handle.reserved += step

    def open_handle(self, size_hint: int | None, buffered: int = 0) -> SpoolHandle:
        """A new spool file for one record, with *size_hint* bytes reserved (a threshold's worth when unknown, or
        just the *buffered* bytes already held when only that much is granted).

        ``SpoolBudgetFull`` / ``SpoolFull``: no room, the record waits. ``SpoolUnavailable``: this file cannot be
        opened, so the record holds its body in memory instead (decided here, before any byte arrives). A length above the whole budget could never be granted, so
        it is ``SpoolUnavailable`` too, not a wait."""
        if size_hint and size_hint > self.budget:
            raise SpoolUnavailable(f"the record ({size_hint} bytes) is larger than the spool budget")
        if size_hint and size_hint > 0:
            want = size_hint
            self.reserve(want)
        else:
            want = min(spool_threshold_bytes(), self.budget)
            try:
                self.reserve(want)
            except SpoolBudgetFull:
                # Room for what is already held, if not for the threshold: the file grows by what each write needs.
                if not 0 < buffered < want:
                    raise
                want = buffered
                self.reserve(want)
        path = os.path.join(self.dir, f"{uuid.uuid4().hex}.rec")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0), 0o600)
        except OSError as e:
            self._give_back(want)
            if e.errno in DISK_FULL:
                raise SpoolFull("the spool volume is full") from e
            raise SpoolUnavailable(f"the spool file could not be opened (errno {e.errno})") from e
        return SpoolHandle(self, path, fd, want)

    def ensure_sweeper(self, interval_s: float = RECORD_SWEEP_INTERVAL_S) -> None:
        """Start, once per loop, the periodic sweep of other runs' dead directories. Call from the running loop.

        Only dead owners' directories are touched: nothing here trims a live run's files by age."""
        task = self._sweeper
        if task is not None and not task.done() and not task.get_loop().is_closed():
            return
        from app.core.org_context import spawn_detached

        self._sweeper = spawn_detached(_sweep_loop(self, interval_s), name="indexing-spool-sweep")

    def stop_sweeper(self) -> None:
        if self._sweeper is not None:
            with contextlib.suppress(RuntimeError):  # its loop may be closed at exit
                self._sweeper.cancel()
            self._sweeper = None

    def sweep(self, now: float | None = None) -> int:
        return sweep_runs(
            self.root,
            floor_s=RECORD_FLOOR_S,
            no_lock_age_s=None,
            unlockable_age_s=86400.0,
            leftover_age_s=RECORD_LEFTOVER_AGE_S,
            label="indexing spool",
            now=now,
        )


async def _sweep_loop(spool: RecordSpool, interval_s: float) -> None:
    loop = asyncio.get_running_loop()
    next_sweep = loop.time()
    while True:
        if loop.time() >= next_sweep:
            try:
                removed = await asyncio.to_thread(spool.sweep)
                if removed:
                    logger.info("the indexing spool sweep removed %d leftover entries", removed)
            except Exception as e:  # the timer must outlive any one failure
                logger.warning("the indexing spool sweep failed: %s", type(e).__name__)
            next_sweep = loop.time() + interval_s * random.uniform(0.9, 1.1)
        try:
            await asyncio.to_thread(spool.retry_stale_grant)
        except Exception as e:
            logger.warning("the indexing spool grant retry failed: %s", type(e).__name__)
        await asyncio.sleep(max(0.0, min(GRANT_RETRY_S, next_sweep - loop.time())))


def lock_selftest(spool: RecordSpool, timeout_s: float = 20.0) -> bool:
    """Whether a second process is refused the run's lock (a file system that grants ``flock`` to everyone would
    let a sibling sweep a live run). Run once at start, on the real directory."""
    if fcntl is None:
        return False
    code = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR)\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except BlockingIOError:\n"
        "    sys.exit(0)\n"
        "sys.exit(3)\n"
    )
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-c", code, os.path.join(spool.dir, ALIVE)],
            timeout=timeout_s, check=False, capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


# ---- the process's record spool, and its counters --------------------------------------------------------

class _State:
    """The process's one record spool and its counters."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.spool: RecordSpool | None = None
        self.disabled_reason: str | None = None
        self.retry_at = 0.0
        self.retry_full = False  # the last creation failed for want of room: the cooldown answers SpoolFull
        self.fallbacks = 0
        self.atexit_registered = False


_state = _State()


def _create_record_spool(root: str) -> RecordSpool:
    spool = RecordSpool(root)
    refusal = fstype_refusal(spool.fstype["fstype"])
    if refusal is None and not lock_selftest(spool):
        refusal = "a second process could take the run's lock"
    if refusal is not None:
        spool.close()
        raise SpoolUnavailable(refusal)
    return spool


def _reason_of(exc: BaseException) -> str:
    if isinstance(exc, (SpoolUnavailable, SpoolFull)) and str(exc):
        return str(exc)
    errno_ = getattr(exc, "errno", None)
    return f"{type(exc).__name__} (errno {errno_})" if errno_ is not None else type(exc).__name__


def get_record_spool() -> RecordSpool | None:
    """This process's record spool, made at first use, or ``None`` when it cannot be used (the record then holds its
    body in memory; see ``note_fallback``). A failure is retried after a minute.

    Blocking (it makes directories, runs the lock self-test in a child process and sweeps): call it in a thread
    from the loop. ``SpoolFull`` when the volume has no room to make the run, also while the retry waits: a full
    disk is a reason to wait, never to keep the body in memory."""
    st = _state
    with st.lock:
        if st.spool is not None:
            return st.spool
        if time.monotonic() < st.retry_at:
            if st.retry_full:
                raise SpoolFull(st.disabled_reason or "the spool volume is full")
            return None
        root = default_spool_dir()
        try:
            st.spool = _create_record_spool(root)
        except (SpoolUnavailable, SpoolFull, OSError) as e:
            # Shown in /health and the log: our own refusals are fixed text; an OSError's text names paths, so only
            # its type and errno go out.
            st.disabled_reason = _reason_of(e)
            st.retry_at = time.monotonic() + _RETRY_CREATE_AFTER_S
            st.retry_full = isinstance(e, SpoolFull) or getattr(e, "errno", None) in DISK_FULL
            if st.retry_full:
                logger.warning("the indexing spool cannot be made, the volume is full: %s", st.disabled_reason)
                raise SpoolFull(st.disabled_reason) from e
            logger.warning("the indexing spool is off, large downloads stay in memory: %s", st.disabled_reason)
            return None
        st.disabled_reason = None
        st.retry_full = False
        if not st.atexit_registered:
            atexit.register(close_record_spool)
            st.atexit_registered = True
        with contextlib.suppress(OSError):
            removed = st.spool.sweep()
            if removed:
                logger.info("the indexing spool sweep removed %d leftover entries", removed)
        logger.info(
            "the indexing spool is on %s (%s), budget %d bytes",
            st.spool.fstype["fstype"], st.spool.fstype["mount"], st.spool.budget,
        )
        return st.spool


def close_record_spool() -> None:
    """Remove this run's directory (shutdown)."""
    with _state.lock:
        spool, _state.spool = _state.spool, None
    if spool is not None:
        spool.stop_sweeper()
        spool.close()


def set_record_spool(spool: RecordSpool | None) -> None:
    """Install *spool* as the process's (tests, and a service that builds its own)."""
    with _state.lock:
        _state.spool = spool
        _state.retry_at = 0.0
        _state.retry_full = False


def note_fallback(reason: str) -> None:
    """A record that was to spool holds its body in memory: counted, and warned about once."""
    with _state.lock:
        _state.fallbacks += 1
        first = _state.fallbacks == 1
        _state.disabled_reason = _state.disabled_reason or reason
    if first:
        logger.warning("a large download is held in memory, the indexing spool is not usable: %s", reason)


def spool_fallback_total() -> int:
    return _state.fallbacks


def reset_counters() -> None:
    with _state.lock:
        _state.fallbacks = 0
        _state.disabled_reason = None
        _state.retry_at = 0.0
        _state.retry_full = False


def spool_status() -> dict[str, object]:
    """The ``/health`` field: whether the spool is usable, where, and how often it was bypassed."""
    st = _state
    spool = st.spool
    if spool is None:
        return {"enabled": False, "reason": st.disabled_reason or "not started", "fallbackTotal": st.fallbacks}
    return {
        "enabled": True,
        "dir": spool.dir,
        "fstype": spool.fstype["fstype"],
        "budgetBytes": spool.budget,
        "reservedBytes": spool.reserved_bytes,
        "fallbackTotal": st.fallbacks,
    }


# ---- the body of one download ----------------------------------------------------------------------------


async def _opened_in_thread(spool: RecordSpool, size: int | None, buffered: int = 0) -> SpoolHandle:
    """``spool.open_handle`` in a thread. A cancel does not stop the thread, so a handle it makes after that is
    released here: nobody else would own it."""
    from app.core.org_context import spawn_in_request

    async def open_in_thread() -> SpoolHandle:
        if buffered:
            return await asyncio.to_thread(spool.open_handle, size, buffered)
        return await asyncio.to_thread(spool.open_handle, size)

    task = spawn_in_request(open_in_thread(), name="indexing-spool-open")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        def release_late(done: asyncio.Future[SpoolHandle]) -> None:
            if not done.cancelled() and done.exception() is None:
                done.result().release()

        task.add_done_callback(release_late)
        raise


class BodySink:
    """Collects one download body: in memory below the threshold, in a spool file at or above it.

    ``begin`` is told the length when the response says it; with a length at or above the threshold the spool file
    is opened before any byte arrives, and that is where the fallback to memory is decided. With no length the body
    is held until it reaches the threshold and then moved to the file. ``SpoolFull`` (also mid-download) is never
    answered with memory. One sink per attempt: ``discard`` leaves nothing behind."""

    def __init__(self, *, size_hint: int | None = None, threshold: int | None = None) -> None:
        self.threshold = spool_threshold_bytes() if threshold is None else threshold
        # With no length known the size cannot be told up front: the body is moved to a file once it passes this
        # much (or the threshold, if lower), so memory stays a few MiB over idle whatever the body turns out to be.
        self._unknown_mark = min(self.threshold, UNKNOWN_LENGTH_SPOOL_AT_BYTES)
        self._length_known = False
        self._hint = size_hint
        self._mem: bytearray | None = bytearray()
        self.handle: SpoolHandle | None = None
        self._no_spool = False
        self.total = 0

    async def _open(self, size: int | None, buffered: int = 0) -> bool:
        """Open the file. The spool's creation and the file's open touch the file system (and the first one runs a
        child process), so both run in a thread; ``SpoolFull`` passes on, ``SpoolUnavailable`` is the memory fallback."""
        try:
            spool = await asyncio.to_thread(get_record_spool)
            if spool is None:
                note_fallback("no usable spool")
                return False
            # Before the open: a first open that is refused for room (SpoolFull) must still leave the periodic sweep
            # running, since the room may be held by a dead run's directory. On the loop: it makes a task.
            spool.ensure_sweeper()
            self.handle = await _opened_in_thread(spool, size, buffered)
        except SpoolUnavailable as e:
            note_fallback(str(e))
            return False
        return True

    async def begin(self, content_length: int | None) -> None:
        size = content_length if content_length and content_length > 0 else self._hint
        self._length_known = size is not None
        if size is not None and size >= self.threshold and not await self._open(size):
            self._no_spool = True

    async def write(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self.handle is not None:
            await asyncio.to_thread(self.handle.write, chunk)
            return
        assert self._mem is not None
        self._mem.extend(chunk)
        mark = self.threshold if self._length_known else self._unknown_mark
        if len(self._mem) >= mark and not self._no_spool:
            if not await self._open(None, len(self._mem)):
                self._no_spool = True
                return
            pending, self._mem = self._mem, bytearray()  # handed over as is: no bytes() copy of the held part
            try:
                await asyncio.to_thread(self.handle.write, pending)  # type: ignore[union-attr]
            finally:
                del pending

    def finish(self) -> bytes | SpoolHandle:
        if self.handle is not None:
            self.handle.close_writer()
            handle, self.handle = self.handle, None
            self._mem = None
            return handle
        mem, self._mem = self._mem, None
        return bytes(mem or b"")

    def discard(self) -> None:
        """Drop the partial body: the file is removed and the reservation given back. Safe to call twice."""
        self._mem = None
        handle, self.handle = self.handle, None
        if handle is not None:
            handle.release()
