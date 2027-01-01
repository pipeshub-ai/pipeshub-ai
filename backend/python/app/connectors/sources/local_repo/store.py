"""Server-side mirror of a repository a client pushes (standard library only).

Layout: ``<base>/<org>/<user>/<sha256(repoKey)[:32]>/{generations/gNNNNNN/, current, readers/, staging/, repo.json, files.json}``. A generation is
a complete, immutable tree of the committed files; ``current`` names the one the Local Repository connector walks. An upload (and a deletion) is
staged, and ``commit()`` builds the next generation beside the current one and switches ``current`` to it with one atomic rename, so a sync
(which reads one generation from start to end) sees the old tree or the new one and never a mix, and a commit that fails leaves the old one; the two JSON files (repo identity and generation; path -> sha256/size) live beside it
so the walk never sees them. Org and user come from the caller's token, never from the request; the client names a repository
only by an opaque key, so it cannot choose a path on the server.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import errno
import fcntl
import functools
import hashlib
import json
import logging
import math
import os
import random
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic as _monotonic
from time import perf_counter as _perf
from time import time_ns
from typing import TYPE_CHECKING, Any, TypeVar

from app.config import file_types
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import budget, code_rule
from app.connectors.sources.local_repo.manifest_db import (
    COMMITTED,
    MISSING,
    SCHEMA_VERSION,
    STAGED,
    ManifestDB,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

if TYPE_CHECKING:
    from app.modules.parsers.code_parser.gitattributes import LinguistExclusions

logger = logging.getLogger(__name__)

LOCAL_REPO_CONNECTOR_NAME = "Local Repository"
REPO_KEY = "repo_key"
BASE_ENV = "PIPESHUB_LOCAL_REPO_STORE"
KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")  # matched whole: `$` would also accept a trailing newline
SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")  # org and user ids from the token; still never trusted as a path
SHA_RE = re.compile(r"[0-9a-f]{64}")
MAX_PATH_BYTES = 1024
MIGRATE_LOCK_STALE_S = 6 * 3600  # far above one org's copy; refreshed after each org moved

MAX_BODY_BYTES = 10 * 1024 * 1024  # what Node's JSON parser and this service's body limit both accept for one request (a test reads both)
ENVELOPE_BYTES = 64 * 1024  # the keys and the repository's own framing around the files of one upload
ENTRY_BYTES = 130  # an entry of a manifest page besides its path: the keys, a 64-character sha and a size
# What the structured-data readers take (csv, tsv, json, yaml) and not the code parser: read with no size limit of the parser's (docs/indexing-service.md section 4.8).
UNPARSED_EXTENSIONS = frozenset(
    ext
    for ft in file_types.FILE_TYPES
    if ft.route in {file_types.Route.CSV, file_types.Route.TSV, file_types.Route.JSON, file_types.Route.YAML}
    for ext in ft.extensions
)
UNLIMITED = 2**62  # no fixed cap: what a push may take is the volume's budget (budget.py), and an operator may still set a limit
DEFAULT_LIMITS = {
    "maxFiles": UNLIMITED,
    "maxFileBytes": MAX_BODY_BYTES - ENVELOPE_BYTES,  # the transport's bound; each route's own limit is lower (file_limit)
    "maxBatchFiles": 100,
    "maxBatchBytes": 4 * 1024 * 1024,
    "maxManifestEntries": MAX_BODY_BYTES // ENTRY_BYTES,  # what a body can hold at the least an entry; the body limit is what binds
    "maxReposPerUser": 20,
    "maxUserBytes": UNLIMITED,  # placeholders: the byte quotas default to a share of the volume's capacity (``limits``), so one token cannot fill it
    "maxTotalBytes": UNLIMITED,
}
USER_SHARE = 4  # one user's repositories together may take a quarter of the volume's capacity unless an operator sets a quota
REPO_SHARE = 10  # and one repository a tenth of it

# What an older release reads as ``state_unreadable`` (valid JSON, not an object): it refuses to commit instead of publishing an empty tree.
_FICLONE = 0x40049409  # linux/fs.h
TOMBSTONE = b'["migrated to manifest.db"]'
# Generations kept at once: the current one and the ones live syncs still read. The sync's walk skips a file with more links than this plus
# the staged object and one spare, so the bound is derived from the retention, not chosen beside it (local_repo/connector.py).
MAX_RETAINED_GENERATIONS = 6
MAX_FILE_LINKS = MAX_RETAINED_GENERATIONS + 2
_DEADLINE_EVERY = 256  # entries judged between two looks at the clock
_DEFAULT_IGNORE = scan.IgnoreStack().extended("", scan.parse_ignore(scan.PUSHED_REPO_IGNORES))
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


class StoreError(ValueError):
    """A request the store refuses; ``reason`` is the stable code returned to the client."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StateReadFailed(StoreError):
    """``state_unreadable`` because the system could not read the file (an I/O, permission or descriptor error), not because of what it holds.
    Callers that may act on a damaged file (remove it) must not act on this one: the file may be sound, and what it says cannot be told."""

    def __init__(self) -> None:
        super().__init__("state_unreadable")


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _same_bytes(a: Path, b: Path) -> bool:
    """Whether two files hold the same bytes (size first, then a hash read in chunks)."""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        digests = []
        for path in (a, b):
            h = hashlib.sha256()
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            digests.append(h.digest())
        return digests[0] == digests[1]
    except OSError:
        return False  # cannot tell: treat as different, so the graph is rebuilt rather than left stale


_OWN_FS: dict[str, bool] = {}


def _own_filesystem(base: Path) -> bool:
    """Whether the store sits on a file system of its own (a mount point of its own): then ``syncfs`` waits only for the store's writers.

    ``PIPESHUB_LOCAL_REPO_SYNCFS`` overrides: ``1`` always, ``0`` never. Otherwise it is true when the store folder is on another device than its parent."""
    setting = (os.environ.get("PIPESHUB_LOCAL_REPO_SYNCFS") or "").strip().lower()
    if setting in ("1", "true", "yes"):
        return True
    if setting in ("0", "false", "no"):
        return False
    key = str(base)
    if key not in _OWN_FS:
        try:
            _OWN_FS[key] = os.stat(base).st_dev != os.stat(base.parent).st_dev
        except OSError:
            _OWN_FS[key] = False
    return _OWN_FS[key]


def _sync_files(paths: list[Path]) -> None:
    """``fdatasync`` each file, from a few threads."""
    from concurrent.futures import ThreadPoolExecutor

    def one(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fdatasync(fd)
        finally:
            os.close(fd)

    if paths:
        with ThreadPoolExecutor(min(8, len(paths))) as pool:
            list(pool.map(one, paths))


def _sync_folders(folders: set[Path]) -> None:
    """``fsync`` each folder, so the entries made in it are on disk."""
    for folder in folders:
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _syncfs(path: Path) -> bool:
    """``syncfs(2)`` on the file system holding ``path``: every written file of the batch is made durable by one call. False where the system has none."""
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        fn = libc.syncfs
    except (OSError, AttributeError):
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        return fn(fd) == 0
    finally:
        os.close(fd)


def _physical_of(db_file: Path) -> int:
    """One repository's physical bytes, from its database (the summary's rebuild reads these). A folder with no ``repo.json`` is a removed
    repository: it holds nothing, and its database is not opened (an open makes and removes SQLite's side files, which touches the folder)."""
    if not (db_file.parent / "repo.json").is_file():
        return 0
    try:
        with ManifestDB(db_file).read() as conn:
            return int(ManifestDB.get_meta(conn, "physical_bytes", "0") or 0)
    except FileNotFoundError:
        return 0  # removed since it was listed


def _clone_or_copy(src: Path, dest: Path) -> None:
    """A new inode with the bytes of ``src``: a reflink where the file system has them, else a copy."""
    try:
        with src.open("rb") as fin, dest.open("wb") as fout:
            try:
                fcntl.ioctl(fout.fileno(), _FICLONE, fin.fileno())
                return
            except OSError:
                pass
            shutil.copyfileobj(fin, fout, 1024 * 1024)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def read_json_object(path: Path) -> dict[str, Any]:
    """The JSON object in ``path``; ``{}`` only when the file does not exist. A file that cannot be read or decoded is ``StoreError('state_unreadable')``:
    an unreadable manifest is not an empty repository (an upload would replace it, a commit would sweep the files, a sync would retire the records)."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as exc:
        _warn("local_repo.manifest_unreadable", level=logging.ERROR)
        raise StateReadFailed from exc
    except ValueError as exc:
        _warn("local_repo.manifest_unreadable", level=logging.ERROR)
        raise StoreError("state_unreadable") from exc
    if not isinstance(data, dict):
        logger.error("local repo: a legacy manifest does not hold an object")
        raise StoreError("state_unreadable")
    return data


_derived: dict[str, tuple[int, int]] = {}


def _derived_quotas() -> tuple[int, int]:
    """The default per-user and per-repository byte quotas: a share of the capacity of the volume the store sits on, taken once per process for a
    store (at its first use), so a figure does not move while a push runs. Where the capacity cannot be read there is no derived cap."""
    base = store_base()
    key = str(base)
    if key not in _derived:
        probe = base
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            total = budget.statvfs(probe)[2]
        except OSError:
            total = 0
        _derived[key] = (total // USER_SHARE, total // REPO_SHARE) if total > 0 else (UNLIMITED, UNLIMITED)
    return _derived[key]


def limits() -> dict[str, int]:
    out = dict(DEFAULT_LIMITS)
    out["maxUserBytes"], out["maxTotalBytes"] = _derived_quotas()
    for name, env in (("maxFiles", "PIPESHUB_LOCAL_REPO_MAX_FILES"), ("maxFileBytes", "PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES"),
                      ("maxTotalBytes", "PIPESHUB_LOCAL_REPO_MAX_TOTAL_BYTES"), ("maxReposPerUser", "PIPESHUB_LOCAL_REPO_MAX_REPOS_PER_USER"),
                      ("maxUserBytes", "PIPESHUB_LOCAL_REPO_MAX_USER_BYTES")):
        try:  # noqa: SIM105
            out[name] = max(1, int(os.environ.get(env, out[name])))
        except ValueError:
            pass
    return out


def _legacy_base() -> Path:
    return Path(os.path.expanduser("~")) / "pipeshub-local-repos"


def store_base() -> Path:
    raw = os.environ.get(BASE_ENV)
    return Path(raw) if raw else _legacy_base()


def _count_entries(root: Path) -> int:
    return sum(len(dirs) + len(files) for _, dirs, files in os.walk(root, followlinks=False))


def _org_dirs(root: Path) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and SEGMENT_RE.fullmatch(p.name) and not p.name.startswith("."))


def _same_device(a: Path, b: Path) -> bool:
    return os.stat(a).st_dev == os.stat(b).st_dev


def _move_org(src: Path, dest: Path) -> None:
    """``src`` to ``dest``: a rename on one file system; else a copy under a hidden name, checked by entry count, renamed into place, and only
    then the source removed. A copy that fails or does not match is deleted and the source kept."""
    if _same_device(src, dest.parent):
        os.replace(src, dest)
        return
    partial = dest.parent / f".{dest.name}.moving"
    shutil.rmtree(partial, ignore_errors=True)
    try:
        shutil.copytree(src, partial, symlinks=True)
        if _count_entries(partial) != _count_entries(src):
            raise OSError(f"copy of {src} is incomplete")
        os.replace(partial, dest)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    shutil.rmtree(src)


def migrate_legacy_store(log: logging.Logger = logger) -> int:
    """Move the mirrors kept under ``~/pipeshub-local-repos`` into the configured store, once; the number of org folders moved.

    For a deployment that set ``PIPESHUB_LOCAL_REPO_STORE`` after mirrors were pushed: without the move their connectors and records would
    point at an empty store. An org folder the target already has is left in place (logged), so a second run and a run after a partial move
    both finish the rest. A failure leaves the source as it was and is retried at the next start. Call before the connectors start."""
    raw = os.environ.get(BASE_ENV)
    legacy = _legacy_base()
    if not raw or not legacy.is_dir() or legacy.is_symlink():
        return 0
    target = Path(raw)
    try:
        if target.exists() and target.resolve() == legacy.resolve():
            return 0
        orgs = _org_dirs(legacy)
        if not orgs:
            return 0
        target.mkdir(parents=True, exist_ok=True)
        lock = target / ".migrating"
        if lock.exists() and time.time() - lock.stat().st_mtime > MIGRATE_LOCK_STALE_S:
            log.warning("local repo: removing %s, left by a start that did not finish the move", lock)
            lock.unlink(missing_ok=True)
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            log.warning("local repo: %s exists, so another start is moving the mirrors from %s", lock, legacy)
            return 0
    except OSError as exc:
        log.error("local repo: cannot move the mirrors from %s to %s: %s", legacy, target, exc)
        return 0
    moved = 0
    try:
        for src in orgs:
            dest = target / src.name
            if dest.exists():
                log.warning("local repo: %s is already in %s; the copy in %s is left as it is", src.name, target, legacy)
                continue
            try:
                _move_org(src, dest)
            except OSError as exc:
                log.error("local repo: cannot move %s to %s (kept where it is, retried at the next start): %s", src, dest, exc)
                continue
            moved += 1
            with contextlib.suppress(OSError):
                os.utime(lock)
        if moved:
            log.info("local repo: moved the mirrors of %d org(s) from %s to %s", moved, legacy, target)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock)
    return moved


def clean_path(raw: Any) -> str:  # noqa: ANN401
    """The NFC form of a repo-relative path, or ``StoreError('invalid_path')``."""
    if not isinstance(raw, str) or not raw:
        raise StoreError("invalid_path")
    path = unicodedata.normalize("NFC", raw)
    if len(path.encode("utf-8", "surrogatepass")) > MAX_PATH_BYTES or "\\" in path or path.startswith("/") or path.endswith("/"):
        raise StoreError("invalid_path")
    for seg in path.split("/"):
        # 255 bytes is a file name's limit on the common file systems; longer would end in an OSError, a 500 for the whole batch.
        # '<' and '>' are markup: names are listed in lists and search results, and this API skips the sanitiser.
        # Format characters (category Cf: bidi overrides and isolates, zero-width marks) make a name read as another one in a list.
        if seg in ("", ".", "..", ".git") or any(ord(c) < 32 or ord(c) == 127 or c in "<>" or unicodedata.category(c) == "Cf" for c in seg) or len(seg.encode("utf-8", "surrogatepass")) > 255:
            raise StoreError("invalid_path")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise StoreError("invalid_path") from None
    return path


def is_ignored(path: str) -> bool:
    """The server's default ignore list (the same one the walk applies), for the file and each directory above it."""
    return _DEFAULT_IGNORE.path_ignored(path)


def _make_dirs_below(root: str, folder: str) -> None:
    """``os.makedirs(folder, exist_ok=True)`` that creates only what lies below ``root``, one level at a time without parents: when ``root`` is gone
    (the repository was removed while its build ran) it raises ``FileNotFoundError`` and makes nothing, where ``makedirs`` would make the path again."""
    node = root
    for part in folder[len(root):].strip("/").split("/"):
        if not part:
            continue
        node = f"{node}/{part}"
        try:
            os.mkdir(node)
        except FileExistsError:
            if not os.path.isdir(node):
                raise


def _lock_for(key: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


def _segment(value: str) -> str:
    if not isinstance(value, str) or not SEGMENT_RE.fullmatch(value) or value in (".", ".."):
        raise StoreError("invalid_identity")
    return value


def repo_dir(org_id: str, user_id: str, repo_key: str, base: Path | None = None) -> Path:
    if not KEY_RE.fullmatch(repo_key or ""):
        raise StoreError("invalid_key")
    return (base or store_base()) / _segment(org_id) / _segment(user_id) / hashlib.sha256(repo_key.encode()).hexdigest()[:32]


@contextlib.contextmanager
def _user_flock(user_dir: Path) -> Iterator[None]:
    """The user's quota lock: an ``flock`` on a file beside the user's folder (in the org folder), so removing the folder does not remove the lock
    a waiting batch holds a descriptor of (see ``Repo._user_file_lock``)."""
    user_dir.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(user_dir.parent / f".{user_dir.name}.quota.lock", os.O_RDWR | os.O_CREAT, 0o600)
    deadline = _monotonic() + LOCK_WAIT_SECONDS
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if _monotonic() > deadline:
                    raise StoreError("repository_busy") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _wait_from_env(name: str, default: float) -> float:
    """A lock wait in seconds; 0 tries once. A negative or non-finite value is ignored: ``nan`` and ``inf`` would wait for ever."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    logger.warning("local repo: %s is not a number of seconds of 0 or more; using %s", name, default)
    return default


# How long a request waits for a user's registration lock: well inside the gateway's timeout, with a repository lock's wait still to come.
REGISTRATION_LOCK_WAIT_SECONDS = _wait_from_env("PIPESHUB_LOCAL_REPO_REGISTRATION_LOCK_WAIT_SECONDS", 10)
# How long the clean-up of a deleted connector waits for it: it runs in the background, and the storage-release loop comes back to it.
EVENT_LOCK_WAIT_SECONDS = 60.0

_T = TypeVar("_T")
_REMOVAL_THREAD = "local-repo-removal"
# How many removals may wait for a busy repository at once, in this process. Each holds a thread until its wait ends, its caller gone or not, so
# the number is bounded here; one over it is refused as busy, which the client or the deletion's next pass retries.
REMOVAL_WAITERS = 8
_removal_slots = threading.BoundedSemaphore(REMOVAL_WAITERS)


def _registration_lock_path(user_dir: Path) -> Path:
    return user_dir.parent / f".{user_dir.name}.register.lock"


@contextlib.asynccontextmanager
async def registration_lock(user_dir: Path, wait: float, *, make_folder: bool = True) -> AsyncIterator[None]:
    """One user's registrations and repository removals, one at a time across the processes on the volume (``StoreError('repository_busy')`` after
    ``wait`` seconds).

    A registration makes its folder before its marker and names its connector last, with awaits in between, so neither the repository's lock (its
    file is inside the folder a removal deletes, and its thread lock cannot be held across an await) nor the marker protects it. Order: this
    lock, then the repository's, then the store's; never taken while one of those is held, and not reentrant.

    An ``flock`` on a file beside the user's folder, polled from the event loop: a waiter holds no executor thread, which the holder needs, and it
    works from any event loop.

    Only a registration makes the org folder. With ``make_folder`` False a missing one is ``_NoOrgFolder``: a removal that waited across an org
    purge must not bring the folder back."""
    path = _registration_lock_path(user_dir)
    deadline = _monotonic() + wait
    while (fd := _try_lock_file(path, make_folder=make_folder)) is None:
        if _monotonic() >= deadline:
            raise StoreError("repository_busy")
        # Uneven: polls at a fixed interval can fall in step with a holder that lets go at the same one, and then never find the lock free.
        await asyncio.sleep(random.uniform(0.01, 0.03))
    try:
        yield
    finally:
        _unlock_file(fd)


class _NoOrgFolder(Exception):
    """The folder of the lock file is gone, and everything under it."""


def _try_lock_file(path: Path, *, make_folder: bool) -> int | None:
    """A descriptor holding the lock of the file at ``path``, or None when it is held, or was removed while it was taken (an org being purged)."""
    try:
        if make_folder:
            path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:
        if make_folder:
            return None  # removed between the two: made again on the next poll
        raise _NoOrgFolder from None
    held = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = os.fstat(fd).st_ino == os.stat(path).st_ino
    except (BlockingIOError, FileNotFoundError):
        pass
    finally:
        if not held:
            _unlock_file(fd)
    return fd if held else None


def _unlock_file(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)  # not left to close(): a child forked meanwhile shares the open file, and would keep it locked
    finally:
        os.close(fd)


async def finish_in_thread(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:  # noqa: ANN401
    """``asyncio.to_thread`` that does not return, cancelled or not, before ``fn`` has: for a store call made under ``registration_lock``, which
    must not be released while the call still changes the folder."""
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    running = asyncio.get_running_loop().run_in_executor(None, call)  # not a task: a loop shutting down does not cancel it
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        await _outlast(running)
        raise


async def _outlast(running: asyncio.Future[Any]) -> None:
    """Wait for ``running`` to end, however often this is cancelled meanwhile."""
    while not running.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait([running])
    if not running.cancelled():
        running.exception()  # seen: the cancellation is what is raised


def _is_gone(path: Path) -> bool:
    """Nothing is at ``path``. Not ``Path.exists()``: a folder that cannot be read is not a folder that is gone."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def remove_if_free(repo: Repo, fn: Callable[..., _T], *args: Any) -> tuple[_T] | None:  # noqa: ANN401
    """Run ``fn``, a removal of ``repo``'s folder, unless somebody holds the repository's lock now (None): for a caller that holds the user's
    registration lock, which it must not keep while it waits for this one."""
    with repo.lock_if_free() as free:
        return (fn(*args),) if free else None


async def remove_under_registration_lock(repo: Repo, fn: Callable[..., _T], *args: Any, wait: float | None = None) -> _T | bool:  # noqa: ANN401
    """Run ``fn``, a removal of ``repo``'s folder, while no registration of its user is under way. Every removal a request or an event makes goes
    through here.

    The repository's own lock is only tried while the user's is held, so a long commit of this repository does not hold up the user's other ones.
    When it is busy the removal lets the user's go and waits for the repository's as a writer does, for up to ``LOCK_WAIT_SECONDS``
    (``_remove_as_a_writer``): writers that hand it to each other would starve a removal that only looked now and then. The lock is not
    first-come: writers that take it again with no gap at all can still hold a removal off until its wait ends.

    With no folder there is nothing to remove: no lock is taken (no file is made for a key that was never there) and ``fn`` is not called, so a
    registration that makes the folder just after is left alone.

    Once ``fn`` has removed something, its bytes are accounted before this returns or raises, a cancellation included."""
    if not _is_gone(repo.dir):
        removed: list[bool] = []

        def removal(*given: Any) -> _T:  # noqa: ANN401
            out = fn(*given)
            if out:
                removed.append(True)  # noted in the thread that did it: the awaiting call may be cancelled before it sees the answer
            return out

        seconds = REGISTRATION_LOCK_WAIT_SECONDS if wait is None else wait
        deadline = None
        try:
            while True:
                left = seconds if deadline is None else max(0.0, min(seconds, deadline - _monotonic()))
                async with registration_lock(repo.dir.parent, left, make_folder=False):
                    done = await finish_in_thread(remove_if_free, repo, removal, *args)
                if done is None:
                    deadline = _monotonic() + LOCK_WAIT_SECONDS if deadline is None else deadline
                    if _monotonic() >= deadline:
                        raise StoreError("repository_busy")
                    done = await _remove_as_a_writer(repo, deadline, removal, args)
                if done is not None:
                    return done[0]
        except _NoOrgFolder:
            pass  # purged since the look, or while this waited
        finally:
            if removed:  # its bytes, when ``destroy`` found the store's lock busy: waited for with the user's lock released
                await finish_in_thread(repo.forget_removed)
    await finish_in_thread(repo.forget_removed)
    return True


async def _remove_as_a_writer(repo: Repo, deadline: float, fn: Callable[..., _T], args: tuple[Any, ...]) -> tuple[_T] | None:
    """Wait for the repository's lock as a writer does (``repository_busy`` at ``deadline``) and, holding it, run ``fn`` if the user's registration
    lock is free. That lock is only tried here, against the usual order, so nothing can deadlock: a registration that holds it gets the repository's
    lock as soon as this lets go, and None says to start again from the user's.

    A cancellation before ``fn`` has started means it never runs; one after that is raised only when ``fn`` has ended. The wait has a thread of its
    own: it cannot be interrupted without losing the waiter's turn, so a cancelled one stays until it gets the lock or ``deadline``, and in the
    default executor enough of them would stop every other call that needs a thread. At most ``REMOVAL_WAITERS`` such threads live at once,
    cancelled ones included; with none to spare, or no thread to be had, the removal is ``repository_busy`` at once."""
    claim = threading.Lock()  # taken once: by the thread as it starts ``fn``, or by a cancellation, after which ``fn`` cannot start
    ended: concurrent.futures.Future[tuple[_T] | None] = concurrent.futures.Future()

    def locked() -> tuple[_T] | None:
        with repo._lock:
            fd = _try_lock_file(_registration_lock_path(repo.dir.parent), make_folder=False)
            if fd is None:
                return None
            try:
                return (fn(*args),) if claim.acquire(blocking=False) else None
            finally:
                _unlock_file(fd)

    def run() -> None:
        try:
            try:
                done = waiting_until(deadline, locked)
            finally:
                slots.release()  # before the answer: whoever has it finds the place free
        except BaseException as exc:  # handed to the awaiting call, whatever it is
            ended.set_exception(exc)
        else:
            ended.set_result(done)

    slots = _removal_slots
    if not slots.acquire(blocking=False):
        raise StoreError("repository_busy")
    try:
        threading.Thread(target=contextvars.copy_context().run, args=(run,), name=_REMOVAL_THREAD).start()
    except BaseException as exc:
        slots.release()
        if isinstance(exc, RuntimeError):  # no thread can be started now
            raise StoreError("repository_busy") from exc
        raise
    running = asyncio.wrap_future(ended)
    running.add_done_callback(lambda done: done.cancelled() or done.exception())  # seen, also when nobody awaits it any more
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        if not claim.acquire(blocking=False):
            await _outlast(running)
        raise


def remove_user_dir(org_id: str, user_id: str, base: Path | None = None) -> bool:
    """Delete everything a user pushed in an org, once their connectors are deleted. True when something was there.

    The user's quota lock (a file beside the folder, so it survives the removal) is held while the folder goes: a batch of another process that is in
    the middle of a push finishes first, and one that waits for the lock finds the repository gone and is refused (``Repo.store`` checks under it)."""
    user_dir = (base or store_base()) / _segment(org_id) / _segment(user_id)
    if not user_dir.is_dir():
        return False
    root = base or store_base()
    with _user_flock(user_dir):
        shutil.rmtree(user_dir)
    try:  # the removed repositories are not held any more: the summary says so (rebuilt from what remains), apart from the removal itself
        with _store_lock(root):
            budget.rebuild_summary(root, _physical_of)
    except (OSError, StoreError, sqlite3.Error):
        _warn("local_repo.summary_rebuild_failed")
        with contextlib.suppress(OSError):
            (root / budget.SUMMARY).unlink(missing_ok=True)
    return True


def find_by_connector(org_id: str, connector_id: str, base: Path | None = None) -> list[Repo]:
    """The mirrors in ``org_id`` that belong to ``connector_id``, found by the connector id each repo.json records.

    For a connector whose owner or repository key cannot be read from its own record: the org is a path segment, so no other org's files are
    looked at. A repo.json that cannot be read is skipped with a log line (it cannot be said to belong to anyone)."""
    org_dir = (base or store_base()) / _segment(org_id)
    found: list[Repo] = []
    for meta_file in org_dir.glob("*/*/repo.json") if org_dir.is_dir() else ():
        try:
            meta = read_json_object(meta_file)
        except StoreError:
            continue
        if meta.get("connectorId") == connector_id and isinstance(meta.get("repoKey"), str):
            found.append(Repo(org_id, meta_file.parent.parent.name, meta["repoKey"], base))
    return found


def org_dir_bytes(org_id: str, base: Path | None = None) -> int:
    """Bytes stored under the org's directory (mirrors of every user and repository), 0 when there is none."""
    org_dir = (base or store_base()) / _segment(org_id)
    return sum(f.stat().st_size for f in org_dir.rglob("*") if f.is_file() and not f.is_symlink()) if org_dir.is_dir() else 0


def remove_org_dir(org_id: str, base: Path | None = None) -> bool:
    """Remove the org's whole directory, mirrors whose connector is already gone included; False when there was none."""
    org_dir = (base or store_base()) / _segment(org_id)
    if not org_dir.is_dir():
        return False
    shutil.rmtree(org_dir)
    return True


GENERATION_RE = re.compile(r"g\d{6,12}")
EMPTY_GENERATION = "g000000"  # what a new repository has until its first commit
# A sync marks the generation it reads; a mark older than this is a sync that died, and no longer keeps its generation.
# shortcut: a sync that really runs longer than this loses its generation to the next commit; upgrade by refreshing the mark while it runs.
READER_TTL_SECONDS = 6 * 3600


@dataclass
class Diff:
    upload: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unchanged: int = 0
    rejected: list[dict[str, str]] = field(default_factory=list)
    processed: int = 0  # how many entries of the page were judged (all of them unless a deadline cut the page short)
    deleted_processed: int = 0  # how many of the page's deletions were applied
    upload_bytes: int = 0  # the sizes the entries asked to upload said (what the push still has to send)


_flock_state: dict[str, list[Any]] = {}  # per repository directory: [depth, fd]; changed only by the thread that holds the thread lock
LOCK_WAIT_SECONDS = _wait_from_env("PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS", 60)


# Set by ``waiting_until``: when the repository-lock waits of this thread end.
_lock_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("local_repo_lock_deadline", default=None)


def waiting_until(deadline: float, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:  # noqa: ANN401
    """Run ``fn`` so that a busy repository lock is ``repository_busy`` at ``deadline`` (a ``time.monotonic`` time) rather than after
    ``LOCK_WAIT_SECONDS``. For the thread that runs it, and any started there with a copy of its context."""
    token = _lock_deadline.set(deadline)
    try:
        return fn(*args, **kwargs)
    finally:
        _lock_deadline.reset(token)


class _RepoLock:
    """A repository's lock: the thread lock of this process (reentrant) and, outermost, an ``flock`` on a file in its directory, so a second process on
    the same volume waits for the first and gives up cleanly (``StoreError('repository_busy')``) after ``LOCK_WAIT_SECONDS`` instead of racing it."""

    def __init__(self, key: str, directory: Path) -> None:
        self.key, self.directory, self.thread = key, directory, _lock_for(key)

    def __enter__(self) -> _RepoLock:
        deadline = _lock_deadline.get()
        if deadline is None:
            self.thread.acquire()
            return self._entered(LOCK_WAIT_SECONDS)
        # One timed wait, not several short ones: each new one is one more chance for a writer to get in ahead. The lock refuses a longer
        # timeout than ``TIMEOUT_MAX``.
        if not self.thread.acquire(timeout=min(max(0.0, deadline - _monotonic()), threading.TIMEOUT_MAX)):
            raise StoreError("repository_busy")
        return self._entered(max(0.0, deadline - _monotonic()))

    def enter_if_free(self) -> bool:
        """Take it as ``with`` does, but only if nobody holds it now; True when it was taken."""
        if not self.thread.acquire(blocking=False):
            return False
        try:
            self._entered(0)
        except StoreError as exc:
            if exc.reason != "repository_busy":
                raise
            return False
        return True

    def _entered(self, wait: float) -> _RepoLock:
        """The rest of taking it, once this thread holds the thread lock, which is let go when it fails."""
        try:
            state = _flock_state.setdefault(self.key, [0, None])
            if state[0] == 0:
                state[1] = self._take(wait)
            state[0] += 1
        except BaseException:
            self.thread.release()
            raise
        return self

    def _take(self, wait: float) -> int | None:
        if not self.directory.is_dir():
            return None  # nothing to protect yet: the first write makes the directory under the thread lock
        fd = os.open(self.directory / ".repo.lock", os.O_RDWR | os.O_CREAT, 0o600)
        deadline = _monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if _monotonic() >= deadline:
                    os.close(fd)
                    raise StoreError("repository_busy") from None
                time.sleep(0.02)

    def __exit__(self, *exc: object) -> None:
        state = _flock_state[self.key]
        state[0] -= 1
        if state[0] == 0 and state[1] is not None:
            try:
                fcntl.flock(state[1], fcntl.LOCK_UN)
            finally:
                os.close(state[1])
                state[1] = None
        self.thread.release()

    def acquire(self) -> bool:  # the thread-lock API, for code that calls it directly
        self.__enter__()
        return True

    def release(self) -> None:
        self.__exit__()


@contextlib.contextmanager
def _store_lock(base: Path, wait: float | None = None) -> Iterator[None]:
    """The store-wide lock for a short section; a wait that runs out is ``repository_busy`` (a 503 the client retries), not an exception of the OS."""
    try:
        with budget.store_lock(base, LOCK_WAIT_SECONDS if wait is None else wait):
            yield
    except BlockingIOError:
        raise StoreError("repository_busy") from None


def _warn(event: str, *, level: int = logging.WARNING, **fields: object) -> None:
    """The failure being handled, as one line with its class and the ids in fields: no driver text, no query, no path (which names the org and the user).
    Call it inside an ``except`` block."""
    exc = sys.exc_info()[1]
    if exc is not None:
        log_failure(logger, event, exc, include_error_text=False, level=level, stacklevel=2, **fields)


class _Reservation:
    """What a batch was promised: released when it ends, and the repository's bytes in the summary updated, each in a short store-wide section."""

    def __init__(self, base: Path, name: str) -> None:
        self.base, self.name, self.held = base, name, None

    def __enter__(self) -> _Reservation:
        return self

    def __exit__(self, exc_type: object, *rest: object) -> None:
        # The batch's rows are committed by now: a cache that cannot be updated (a full disk) must not turn that into a failure the client would
        # retry as "not changed". The grant expires by itself, and the summary is rebuilt from the databases when it does not match its checksum.
        try:
            with _store_lock(self.base):
                budget.clear_reservation(self.base, self.name)
                if exc_type is None and self.held is not None:
                    budget.set_repo_bytes(self.base, self.name, self.held, _physical_of)
        except (OSError, StoreError, sqlite3.Error):
            if exc_type is not None:
                return  # the batch's own error is the one to raise
            _warn("local_repo.summary_update_failed")
            with contextlib.suppress(OSError):
                (self.base / budget.SUMMARY).unlink(missing_ok=True)


# What a commit decides, kept in the database (not in repo.json) from the versioned-rows release on, and the meta key each is stored under.
COMMIT_FIELDS = {"generation": "c_generation", "committedAt": "c_committed_at", "codeChangedAt": "c_code_changed_at",
                 "pendingCodeChange": "c_pending_code_change"}


class _Build:
    """The background build of one repository in this process: a thread, a flag for its end, and the error that ended it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.error: BaseException | None = None
        self.thread: threading.Thread | None = None
        self.guard = threading.Lock()
        self.cond = threading.Condition()  # told when an epoch publishes and when the run ends: what ``wait_commit`` sleeps on
        self.finished = False  # the build has published (or failed): a callback added now would never be called
        self.incarnation: str | None = None  # which repository this run builds (a repository deleted and registered again is another one)
        self.on_published: list[tuple[int, Callable[[], None]]] = []  # (the epoch it waits for, the call)


_repairing = threading.local()  # set while this thread re-derives a repository, so the write transactions of that work do not check again
_builds: dict[str, _Build] = {}
_builds_guard = threading.Lock()
# The calls of a commit whose build failed, per repository: the build that replaces it (the next commit, or a status read that restarts a queued one)
# takes them over, so a push that is published late is still handed to the connector.
_orphans: dict[str, tuple[str | None, list[tuple[int, Callable[[], None]]]]] = {}  # per repository: (its incarnation, the calls)


def _park(key: str, incarnation: str | None, entries: list[tuple[int, Callable[[], None]]]) -> None:
    """Keep calls for the next build of the repository (under ``_builds_guard``); calls of another incarnation are dropped."""
    held = _orphans.get(key)
    kept = held[1] if held and held[0] == incarnation else []
    _orphans[key] = (incarnation, kept + list(entries))


def _now_ms() -> int:
    return time_ns() // 1_000_000


class Repo:
    """One mirrored repository. Methods are blocking (file I/O); call them from a thread."""

    def __init__(self, org_id: str, user_id: str, key: str, base: Path | None = None) -> None:
        self.key, self.dir = key, repo_dir(org_id, user_id, key, base)
        self.generations = self.dir / "generations"
        self.staging = self.dir / "staging"  # the layout of the release before the database (read once, at the import)
        self.objects = self.dir / "objects"  # staged bytes, by sha
        self._lock = _RepoLock(str(self.dir), self.dir)
        # One lock per (org, user), taken BEFORE a repository's own lock wherever both are needed (so no pair of threads can wait on each other):
        # the per-user quota is read and then spent across several of the user's repositories.
        self._user_lock = _lock_for(f"user:{self.dir.parent}")
        self.limits = limits()
        # Set by a caller that may change only the repository of this connector: ``diff``, ``store``, a commit and the restart of a cut-off build are
        # then refused, as on a removed repository, once another connector's stands under the key. Each checks it under the repository's lock, which other processes take too.
        self.only_connector_id: str | None = None

    def _belongs_to(self, connector_id: str | None) -> bool:
        """Whether the repository is the connector's (None: whichever it is). Call it under the repository's lock."""
        return connector_id is None or read_json_object(self.dir / "repo.json").get("connectorId") == connector_id

    def _refuse_another_connectors(self) -> None:
        if not self._belongs_to(self.only_connector_id):
            raise FileNotFoundError(str(self.dir))

    # ------------------------------------------------------------ state
    def exists(self) -> bool:
        return (self.dir / "repo.json").is_file()

    def meta(self) -> dict[str, Any]:
        """``repo.json`` (name, connector, key, ...) with the commit's own fields (generation, committedAt, codeChangedAt, pendingCodeChange) from the
        database, where the commit writes them in the same transaction as the rows (after the first open by the versioned-rows release).

        A folder with no ``repo.json`` is not opened: ``{}`` when it has no database (never registered), ``FileNotFoundError`` when it has one (removed,
        as ``_db_open`` answers)."""
        out = read_json_object(self.dir / "repo.json")
        db = ManifestDB(self.dir / "manifest.db")
        if not out and not self.exists():
            if db.exists():
                raise FileNotFoundError(str(self.dir))
            return out
        if db.exists():
            try:
                with db.read() as conn:
                    if ManifestDB.get_meta(conn, "schema_version"):
                        for key, name in COMMIT_FIELDS.items():
                            value = ManifestDB.get_meta(conn, name)
                            if value is not None:
                                out[key] = json.loads(value)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    if not self.exists():
                        raise FileNotFoundError(str(self.dir)) from exc  # a repository being removed
                    raise StoreError("state_unreadable") from exc  # the table of the repository's own state is gone: refused like every other read of it
                raise
            except sqlite3.DatabaseError as exc:  # not a database at all
                self._refuse_damaged(exc)
                raise
        return out

    def _refuse_damaged(self, exc: sqlite3.DatabaseError) -> None:
        """``state_unreadable`` for a file that is not a database (the base class only: locked, full, a constraint or a defect are not damage); else returns."""
        if type(exc) is sqlite3.DatabaseError:
            log_failure(logger, "local_repo.database_unreadable", exc, include_error_text=False, repo_key=self.key, error_class="state_unreadable")
            raise StoreError("state_unreadable") from exc

    # ------------------------------------------------------------ the manifest database
    def _db(self, *, create: bool = False) -> ManifestDB | None:
        """The repository's manifest database, or ``FileNotFoundError`` for a repository that went while it was opened (what looks damaged while a removal
        is under way is a removed repository, not a damaged one); see ``_db_open``."""
        try:
            return self._db_open(create=create)
        except StoreError as exc:
            if exc.reason == "state_unreadable" and not self.exists():
                raise FileNotFoundError(str(self.dir)) from exc
            raise
        except sqlite3.DatabaseError as exc:
            self._refuse_damaged(exc)  # locked, full, no such table, a constraint: not a damaged file, and re-raised below
            raise

    def _db_open(self, *, create: bool = False) -> ManifestDB | None:
        """The repository's manifest database, after any ``files.json`` of an older release has been taken in (see ``_take_in_legacy``).

        None when the repository has neither (a read of a repository that was never written); ``create`` makes it.

        A folder with no ``repo.json`` is a removed repository (a removal under way, or what a failed one left): its database is not opened at all,
        and nothing is read from it or written to it (an open makes and removes SQLite's side files, which touches the folder and restarts the
        janitor's grace period). See ``_removed``."""
        legacy = self.dir / "files.json"
        db = ManifestDB(self.dir / "manifest.db", guard=self._guard, create=False)
        if not self.exists():
            return self._removed(db, create=create)
        if db.exists() and self._legacy_taken_in(legacy) and not self.staging.exists():  # a leftover of the older layout is removed once, under the lock
            try:
                if not self._versioned_work(db):
                    return db  # the usual open: decided from reads, so a read never waits for an upload batch or a commit
            except FileNotFoundError:
                pass  # removed since: the locked path below decides
        with self._lock:
            if not self.exists():  # the removal took the marker since the look above (it holds this lock from before that until its rmtree ends)
                return self._removed(db, create=create)
            if legacy.is_file():
                db.create = True  # the database of a legacy repository is made from its files.json
                try:
                    self._take_in_legacy(db, legacy)
                finally:
                    db.create = False
            elif not db.exists():
                if not create:
                    return None
                self.dir.mkdir(parents=True, exist_ok=True)
                db.create = True
                try:
                    with db.tx() as conn:  # the database is made by a write, never by a read
                        ManifestDB.set_meta(conn, "incarnation", uuid.uuid4().hex)  # which repository this is: a build is bound to it
                finally:
                    db.create = False
            if db.exists():
                if not legacy.exists():
                    # The release before the database treats a missing ``files.json`` as an empty repository and its next commit would publish nothing:
                    # a repository made on this release has the marker from the start, so a rollback is refused until ``export_for_downgrade``.
                    self._write_json("files.json", json.loads(TOMBSTONE))
                self._open_versioned(db)  # an earlier release can write at any time during a rolling restart (three values read, nothing written)
            return db

    def _removed(self, db: ManifestDB, *, create: bool) -> None:
        """``_db_open`` of a folder with no marker. A write, or a read of a folder that still has a database (what a removal left), is
        ``FileNotFoundError``: the repository was removed. A read of a folder with no database is None: it was never written."""
        if create or db.exists():
            raise FileNotFoundError(str(self.dir))

    @staticmethod
    def _legacy_taken_in(legacy: Path) -> bool:
        """Whether there is nothing of ``files.json`` left to import: no file, or exactly the tombstone that stays after the import (it keeps an older
        release from reading the repository as empty). Any other ``files.json`` is a manifest an older release wrote after a downgrade."""
        try:
            with legacy.open("rb") as f:
                return f.read(len(TOMBSTONE) + 2).strip() == TOMBSTONE
        except FileNotFoundError:
            return False  # not taken in: the locked path writes the marker an older release refuses at
        except OSError:
            return False

    def _guard(self, conn: sqlite3.Connection) -> Callable[[], None] | None:
        """Run by every write transaction once it holds the write lock: the check for an earlier writer, on the same connection and before the write.

        An earlier release that wrote after this call looked (it does not take part in this process's locks) is found here, while it cannot write
        again: the transaction is rolled back, the repository is re-derived (``_rederive``), and the write starts over."""
        if getattr(_repairing, "on", False):
            return None  # the re-derivation's own transaction
        version = ManifestDB.get_meta(conn, "schema_version")
        if version is None or int(version) > SCHEMA_VERSION:
            return None  # not adopted yet, or too new: ``_open_versioned`` decides
        seq, e1_seq = (int(ManifestDB.get_meta(conn, k, "0") or 0) for k in ("change_seq", "e1_seq"))
        epoch, e1_epoch = (int(ManifestDB.get_meta(conn, k, "0") or 0) for k in ("committed_epoch", "e1_epoch"))
        e1_repo = int(ManifestDB.get_meta(conn, "e1_repo_generation", "-1") or -1)
        stored = read_json_object(self.dir / "repo.json")
        if seq <= e1_seq and epoch == e1_epoch and int(stored.get("generation", 0)) == e1_repo:
            return None

        def repair() -> None:
            self._rederive(ManifestDB(self.dir / "manifest.db", guard=self._guard, create=False), read_json_object(self.dir / "repo.json"))

        return repair

    def _versioned_work(self, db: ManifestDB) -> tuple[str, ...]:
        """What opening this database must do, decided from reads alone (no repository lock, no write lock, no wait): ``adopt``, ``rederive``,
        ``recount``, or nothing. Raises for a database a newer release wrote.

        An earlier writer is noticed from everything its writes change: ``change_seq`` beyond ``e1_seq`` (its uploads, removals, import), a
        ``committed_epoch`` other than ``e1_epoch`` (its commit, which it also resumes by itself from a janitor), or a ``repo.json`` generation other
        than ``e1_repo_generation`` (its commit writes the generation there)."""
        stored = read_json_object(self.dir / "repo.json")
        with db.read() as conn:
            missing = ManifestDB.missing_objects(conn)
            if missing & set(ManifestDB.STATE_TABLES):
                raise StoreError("state_unreadable")  # the rows of the repository are gone: never made again empty (a sync would take every file for removed)
            version = ManifestDB.get_meta(conn, "schema_version")
        if version is not None and int(version) > SCHEMA_VERSION:
            raise StoreError("state_newer_release")  # written by a release newer than this one: not touched, nothing is written to it
        if version is not None and "history" in missing:
            raise StoreError("state_unreadable")  # the superseded versions are gone from a database that has them
        if missing:
            db.prepare_nowait()  # an index, a trigger or a table that holds nothing of its own is missing: made now if the write lock is free, else by the first write
        with db.read() as conn:
            seq, e1_seq = (int(ManifestDB.get_meta(conn, k, "0") or 0) for k in ("change_seq", "e1_seq"))
            epoch, e1_epoch = (int(ManifestDB.get_meta(conn, k, "0") or 0) for k in ("committed_epoch", "e1_epoch"))
            e1_repo = int(ManifestDB.get_meta(conn, "e1_repo_generation", "-1") or -1)
            counted = ManifestDB.get_meta(conn, "refs_built") is not None
        if not counted and version is not None and db.prepare_nowait():  # a database made before the counts: counted now if nobody holds the write lock, else by the first write
            counted = True
        work: list[str] = []
        if counted:
            with db.read() as conn:
                refs_seq = int(ManifestDB.get_meta(conn, "refs_seq", "0") or 0)
            if seq > refs_seq:
                work.append("recount")
        if version is None:
            work.append("adopt")
        elif seq > e1_seq or epoch != e1_epoch or int(stored.get("generation", 0)) != e1_repo:
            work.append("rederive")
        return tuple(work)

    def _open_versioned(self, db: ManifestDB) -> None:
        """Each open of a repository's database: adopt it (a database the earlier release made), or check that no earlier release
        wrote to it since, and re-derive what it left if one did. The caller holds the repository lock."""
        stored = read_json_object(self.dir / "repo.json")
        work = self._versioned_work(db)
        if "recount" in work:
            # A release that does not count distinct objects wrote here since: its figure for the counter (per row, over what the triggers keep) is
            # wrong, and its removals subtracted twice. ``refs`` itself is right (the triggers ran under it too), so the counter is set from it.
            with db.tx() as conn:
                seq = int(ManifestDB.get_meta(conn, "change_seq", "0") or 0)
                ManifestDB.set_meta(conn, "physical_bytes", ManifestDB.refs_recount(conn)[1])
                ManifestDB.set_meta(conn, "refs_seq", seq)
        if "adopt" in work:
            self._adopt(db, stored)
        elif "rederive" in work:
            self._rederive(db, stored)

    def _adopt(self, db: ManifestDB, stored: dict[str, Any]) -> None:
        """Take a database the earlier release made (or a new one) into the versioned layout: the commit's fields move into it, committed rows are
        born at the current generation, and the trackers start from what is there."""
        generation = int(stored.get("generation", 0))
        with db.tx() as conn:
            if ManifestDB.get_meta(conn, "schema_version"):
                return
            for key, name in COMMIT_FIELDS.items():
                default = {"pendingCodeChange": False}.get(key, 0)
                ManifestDB.set_meta(conn, name, json.dumps(stored.get(key, default)))
            conn.execute("UPDATE files SET born = ? WHERE state = ? AND born = 0", (generation, COMMITTED))
            if ManifestDB.get_meta(conn, "incarnation") is None:  # a database made from files.json has none yet: which repository this is, for the builds bound to it
                ManifestDB.set_meta(conn, "incarnation", uuid.uuid4().hex)
            ManifestDB.set_meta(conn, "e1_seq", ManifestDB.get_meta(conn, "change_seq", "0"))
            ManifestDB.set_meta(conn, "e1_epoch", ManifestDB.get_meta(conn, "committed_epoch", "0"))
            ManifestDB.set_meta(conn, "e1_repo_generation", generation)
            ManifestDB.set_meta(conn, "schema_version", SCHEMA_VERSION)

    def _rederive(self, db: ManifestDB, stored: dict[str, Any]) -> None:
        """An earlier release wrote to this repository after the versioned rows did: derive again what its writes left, in one transaction.

        It commits a **new generation**, the larger of the database's and ``repo.json``'s plus one, so no generation number ever names two contents:
        every committed row is born at it, every version still pending in ``history`` died at it, every lease is deleted (their renewal is refused,
        and a sync that held one fails without deleting anything), the counters are recounted, ``committedAt`` and ``codeChangedAt`` take the larger
        of the two stores, and a full sync is asked for (the delta a cursor could give is not to be trusted)."""
        with self._lock:
            _repairing.on = True
            try:
                self._rederive_locked(db, stored)
            finally:
                _repairing.on = False

    def _rederive_locked(self, db: ManifestDB, stored: dict[str, Any]) -> None:
        with self._lock:
            # What the tree serves is what the new generation must equal. A path the earlier release uploaded again and did not commit is a
            # staged (or missing) row over a committed version it never kept: its served version is read from the tree and kept in history.
            served: list[tuple[str, str, int, int]] = []
            current = self.current_tree()
            with db.read() as conn:
                others = [r[0] for r in conn.execute("SELECT path FROM files WHERE state != ?", (COMMITTED,))]
            for path in others:
                src = current / path if current else None
                if src is not None and src.is_file() and not src.is_symlink():
                    data = src.read_bytes()
                    digest = hashlib.sha256(data).hexdigest()
                    obj = self._object(digest)
                    if not obj.is_file():
                        obj.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.link(src, obj)
                        except OSError:
                            _clone_or_copy(src, obj)
                    served.append((path, digest, len(data), src.stat().st_mtime_ns))
            with db.tx() as conn:
                self._rederive_rows(conn, stored, served)

    def _rederive_rows(self, conn: sqlite3.Connection, stored: dict[str, Any], served: list[tuple[str, str, int, int]]) -> None:
        g = max(ManifestDB.generation(conn), int(stored.get("generation", 0))) + 1
        conn.execute("UPDATE files SET born = ? WHERE state = ?", (g, COMMITTED))
        conn.execute("UPDATE history SET died = ? WHERE died IS NULL", (g,))  # what was pending before the rollback is over
        for path, digest, size, mtime in served:  # and what the tree serves with no committed row to say so is read from history at g
            conn.execute("INSERT OR REPLACE INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                         (path, digest, size, budget.physical(size), mtime, g))
        conn.execute("DELETE FROM pins")
        conn.execute("DELETE FROM sync_cursor")  # a cursor's generation no longer names what it read
        count, total = ManifestDB.recount(conn)
        ManifestDB.set_meta(conn, "physical_bytes", ManifestDB.refs_recount(conn)[1])  # the earlier release wrote its own figure over the one the triggers keep
        ManifestDB.set_meta(conn, "refs_seq", ManifestDB.get_meta(conn, "change_seq", "0"))
        ManifestDB.set_meta(conn, "file_count", count)
        ManifestDB.set_meta(conn, "total_bytes", total)
        for key, name in (("committedAt", "c_committed_at"), ("codeChangedAt", "c_code_changed_at")):
            kept = int(json.loads(ManifestDB.get_meta(conn, name, "0") or 0))
            ManifestDB.set_meta(conn, name, json.dumps(max(kept, int(stored.get(key, 0) or 0))))
        if stored.get("pendingCodeChange"):
            ManifestDB.set_meta(conn, "c_pending_code_change", json.dumps(stored["pendingCodeChange"]))
        ManifestDB.set_meta(conn, "c_generation", json.dumps(g))
        ManifestDB.set_meta(conn, "collected_horizon", g)  # the generations before it cannot be reproduced after an earlier writer
        ManifestDB.set_meta(conn, "full_sync_reason", "earlier_writer")
        ManifestDB.set_meta(conn, "e1_seq", ManifestDB.get_meta(conn, "change_seq", "0"))
        ManifestDB.set_meta(conn, "e1_epoch", ManifestDB.get_meta(conn, "committed_epoch", "0"))
        ManifestDB.set_meta(conn, "e1_repo_generation", int(stored.get("generation", 0)))

    def _take_in_legacy(self, db: ManifestDB, legacy: Path) -> None:
        """Make the database authoritative over ``files.json``, importing it first when the database has not seen this exact file.

        The database is authoritative only when ``files.json`` is the tombstone, or its sha256 is what the database imported (``imported_from``).
        Any other ``files.json`` (a release without the database pushed after a downgrade) is a manifest the database has not seen: it is imported
        again, classifying each entry by where its bytes are. The file is then kept as ``files.json.migrated`` and replaced by a tombstone that the
        older release reads as ``state_unreadable``: it refuses to commit instead of treating a missing file as an empty repository."""
        try:
            raw = legacy.read_bytes()
        except OSError as exc:
            raise StoreError("state_unreadable") from exc
        if raw.strip() == TOMBSTONE:
            if not db.exists():
                raise StoreError("state_unreadable")  # a tombstone with nothing behind it
            shutil.rmtree(self.staging, ignore_errors=True)  # a migration cut off after its rows left the older layout behind
            return
        digest = hashlib.sha256(raw).hexdigest()
        known = False
        if db.exists():
            with db.read() as conn:
                known = ManifestDB.get_meta(conn, "imported_from") == digest
        if not known:
            self._import_legacy(db, raw, digest)
        shutil.rmtree(self.staging, ignore_errors=True)  # the older layout: its bytes are in objects/ now (repeated when a restart cut the import short)
        migrated = self.dir / "files.json.migrated"
        tmp = self.dir / ".files.json.migrated.tmp"
        tmp.write_bytes(raw)
        os.replace(tmp, migrated)
        self._write_json("files.json", json.loads(TOMBSTONE))

    def _import_legacy(self, db: ManifestDB, raw: bytes, digest: str) -> None:
        """Replace the rows with the entries of an older release's ``files.json``, each classified by where its bytes are.

        ``staging/<path>`` present: the entry is staged and its bytes are moved to ``objects/<sha>`` (so a same-size change that was never
        committed is not taken for the committed file). Else the file is in the current generation at the recorded size: committed. Else the
        row is known but its bytes are not held: missing, and the next diff asks for them."""
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            _warn("local_repo.manifest_unreadable", level=logging.ERROR)
            raise StoreError("state_unreadable") from exc
        if not isinstance(data, dict):
            logger.error("local repo: a legacy manifest does not hold an object")
            raise StoreError("state_unreadable")
        tree = self.current_tree()
        rows: list[tuple[str, str, int, int, int]] = []
        served: list[tuple[str, str, int, int, int]] = []  # versions the tree serves under a staged replacement: (path, sha, size, blocks, mtime_ns)
        written: list[Path] = []
        for path, value in data.items():
            try:
                sha, size = str(value[0]), int(value[1])
                clean_path(path)
            except (TypeError, ValueError, IndexError, StoreError) as exc:
                raise StoreError("state_unreadable") from exc
            staged = self.staging / path
            if staged.is_file() and not staged.is_symlink():
                content = staged.read_bytes()
                sha, size = hashlib.sha256(content).hexdigest(), len(content)
                blocks = self._put_object(sha, content, written)
                rows.append((path, sha, size, blocks, STAGED))
            elif tree is not None and self._is_committed_copy(tree / path, sha, size):
                rows.append((path, sha, size, 0, COMMITTED))
            else:
                rows.append((path, sha, size, 0, MISSING))
        if tree is not None:
            # What the generation serves and no committed row says (a staged replacement or deletion of the older release, a row whose staged bytes
            # were lost, a path it never listed): the snapshot of the current generation must list it, or a sync would read it as a deletion. Each
            # such file is kept in ``history`` until a commit publishes what is staged.
            committed = {r[0] for r in rows if r[4] == COMMITTED}
            for folder, _dirs, names in os.walk(tree):
                for name in names:
                    file = Path(folder) / name
                    rel = file.relative_to(tree).as_posix()
                    if rel in committed or file.is_symlink():
                        continue
                    try:
                        body = file.read_bytes()
                    except OSError:
                        continue
                    served_digest = hashlib.sha256(body).hexdigest()
                    served.append((rel, served_digest, len(body), self._put_object(served_digest, body, written), file.stat().st_mtime_ns))
        self._make_durable(written)
        with db.tx() as conn:
            conn.execute("DELETE FROM files")
            conn.executemany("INSERT INTO files (path, sha, size, blocks, state) VALUES (?, ?, ?, ?, ?)", rows)
            conn.execute("DELETE FROM history")
            conn.execute("DELETE FROM pins")  # what a lease or a cursor read at the generation is no longer what the rows say: the renewal is refused and the next sync is full
            conn.execute("DELETE FROM sync_cursor")
            conn.execute("UPDATE files SET born = ? WHERE state = ?", (ManifestDB.generation(conn), COMMITTED))
            for version in served:
                conn.execute("INSERT OR REPLACE INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                             (*version, ManifestDB.generation(conn)))
            ManifestDB.set_meta(conn, "file_count", len(rows))
            ManifestDB.set_meta(conn, "total_bytes", sum(r[2] for r in rows))
            ManifestDB.set_meta(conn, "imported_from", digest)
            ManifestDB.bump_seq(conn)
        shutil.rmtree(self.staging, ignore_errors=True)  # the older layout, now in objects/

    @staticmethod
    def _is_committed_copy(file: Path, sha: str, size: int) -> bool:
        """Whether ``file`` (in the current generation) holds the bytes the older manifest names: the size and the hash both match. A size alone is
        not proof: the older release can have unlinked a staged same-size replacement after a failed manifest write, leaving the manifest naming
        bytes the tree does not serve."""
        try:
            if not file.is_file() or file.is_symlink() or file.stat().st_size != size:
                return False
            digest = hashlib.sha256()
            with file.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
            return digest.hexdigest() == sha
        except OSError:
            return False

    def manifest(self) -> dict[str, list[Any]]:
        """Every path with ``[sha, size]`` (a whole read: for tests and the downgrade export, never on the push path)."""
        db = self._db()
        if db is None:
            return {}
        with db.read() as conn:
            return {p: [sha, int(size)] for p, sha, size in conn.execute("SELECT path, sha, size FROM files ORDER BY path")}

    def file_count(self) -> int:
        db = self._db()
        if db is None:
            return 0
        with db.read() as conn:
            return ManifestDB.counters(conn)[0]

    def iter_paths(self) -> Iterator[str]:
        """Every path, in order, read in pages."""
        db = self._db()
        after = ""
        while db is not None:
            with db.read() as conn:
                page = ManifestDB.paths(conn, after)
            if not page:
                return
            yield from page
            after = page[-1]

    def staged_bytes(self, path: str) -> bytes | None:
        """The bytes held in staging for ``path`` (its row is staged), or None."""
        db = self._db()
        if db is None:
            return None
        with db.read() as conn:
            row = ManifestDB.row(conn, path)
        if row is None or row[3] != STAGED:
            return None
        try:
            return self._object(row[0]).read_bytes()
        except OSError:
            return None

    def _object(self, sha: str) -> Path:
        return self.objects / sha[:2] / sha

    def _reusable_object(self, sha: str, size: int) -> bool:
        """Whether the object of ``sha`` is held at the size of the incoming bytes, so storing them again writes nothing new (``_put_object`` checks
        the hash and writes it again when it is damaged). A committed row whose staged object was removed at its commit has nothing to reuse."""
        dest = self._object(sha)
        try:
            return dest.is_file() and not dest.is_symlink() and dest.stat().st_size == size
        except OSError:
            return False

    def _put_object(self, sha: str, data: bytes, written: list[Path]) -> int:
        """Make sure the bytes are under their sha (a temporary name, then a rename) and return their size on disk.

        Nothing is synced here: a batch is made durable once, by ``_make_durable``, before its rows are committed. ``written`` collects EVERY object
        the batch names, those that already existed too: a retried batch whose objects survived a crash has not made them durable, and an object that
        is there may be short or damaged, so its size and hash are checked before it is trusted and it is written again when they differ."""
        dest = self._object(sha)
        if dest.parent.is_symlink():
            raise StoreError("invalid_path")  # never write through a link planted where the bytes go
        if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == len(data) and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
            written.append(dest)
            return os.stat(dest).st_blocks * 512
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmpdir = self.dir / "tmp"  # outside the tree, so the walk never sees a half-written file
        tmpdir.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=tmpdir)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        written.append(dest)
        return os.stat(dest).st_blocks * 512

    def _make_durable(self, written: list[Path]) -> None:
        """Make the objects a batch names durable before any row names them (group commit).

        By default one ``fdatasync`` per object, from a few threads, and one ``fsync`` of each folder that holds one, of ``objects/`` and of the
        repository folder: the cost is the batch's own. ``syncfs`` flushes every dirty page of the file system, other writers' included, so it is used
        only where the store has a file system of its own (``_own_filesystem``). A crash before this returns leaves objects no row names (the janitor
        and the next commit remove them) and no committed row."""
        if not written:
            return
        if _own_filesystem(self.dir.parents[2]) and _syncfs(self.objects):
            return
        _sync_files(written)
        _sync_folders({p.parent for p in written} | {self.objects, self.dir})

    # ------------------------------------------------------------ generations
    def current_tree(self) -> Path | None:
        """The directory of the current generation, resolved to a real folder under this repository's ``generations/``; None before the first.

        The pointer is read as a name and checked against the generation pattern and against the resolved location, so neither a damaged
        pointer nor a link planted in place of a generation can lead anywhere else."""
        try:
            name = (self.dir / "current").read_text("utf-8").strip()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StoreError("state_unreadable") from exc
        if not GENERATION_RE.fullmatch(name):
            raise StoreError("state_unreadable")
        path = self.generations / name
        real = path.resolve()
        if path.is_symlink() or not real.is_dir() or real.parent != self.generations.resolve():
            raise StoreError("state_unreadable")
        return real

    @property
    def tree(self) -> Path:
        """The current generation (a path that does not exist before the first commit)."""
        return self.current_tree() or self.generations / "none"

    def _ensure_generation(self) -> None:
        """A new repository starts with an empty generation, so its first sync has a root to walk."""
        if (self.dir / "current").exists():
            return
        self.generations.mkdir(parents=True, exist_ok=True)
        first = self.generations / EMPTY_GENERATION
        first.mkdir(exist_ok=True)
        self._point_at(first.name)

    def _point_at(self, name: str) -> None:
        """Switch ``current`` with one atomic rename: a reader sees the old name or the new one."""
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".current.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(name)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.dir / "current")
            _sync_folders({self.dir})  # the switch is on disk before any row says the new generation is the one
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def pin(self) -> tuple[Path, Any]:
        """The current generation and a ``release`` function: while the mark is held, a commit does not remove that generation.

        The connector pins one generation at the start of a sync and reads only that one until it is done. The pointer is read and the mark
        made under the repository lock, so a commit cannot remove the generation between the two."""
        with self._lock:
            try:
                left = self.leftover()
            except OSError as exc:  # a folder that cannot be listed: refused like any unreadable state (its error names the store path)
                raise StateReadFailed from exc
            if left:
                raise FileNotFoundError(str(self.dir))  # a removal's leftover: no reader mark is made in what is left (a repository never pushed is not_pushed)
            tree = self.current_tree()
            if tree is None:
                raise StoreError("not_pushed")
            readers = self.dir / "readers"
            readers.mkdir(exist_ok=True)
            mark = readers / f"{tree.name}.{uuid.uuid4().hex}"
            mark.touch()
        return tree, lambda: mark.unlink(missing_ok=True)

    def _read_generations(self) -> set[str]:
        """Names of the generations a live sync is reading; marks of syncs that died are cleaned away."""
        live: set[str] = set()
        readers = self.dir / "readers"
        for mark in readers.glob("*.*") if readers.is_dir() else ():
            try:
                if time.time() - mark.stat().st_mtime > READER_TTL_SECONDS:
                    mark.unlink(missing_ok=True)
                else:
                    live.add(mark.name.split(".", 1)[0])
            except OSError:
                live.add(mark.name.split(".", 1)[0])  # cannot tell: keep it
        return live

    def _retire_old_generations(self, keep: str) -> None:
        """Remove every generation but ``keep`` that no sync is reading. Best effort (logged): the commit has already succeeded."""
        read = sorted(self._read_generations() - {keep}, reverse=True)  # newest first
        in_use = set(read[: MAX_RETAINED_GENERATIONS - 1]) | {keep}  # past the cap the oldest are let go: a sync that still reads one fails visibly
        for old in self.generations.iterdir():
            if old.name in in_use or old.is_symlink() or old.name.startswith(".build-"):  # a half-built generation is the build lock's business
                continue
            try:
                target = old
                if not old.name.startswith(".gone-"):
                    # Moved out of its name in one step before its files go: a sync that walked it and then looks for it finds it gone, and never a
                    # half-removed tree that reads as a repository with fewer files.
                    gone = self.generations / f".gone-{old.name}"
                    shutil.rmtree(gone, ignore_errors=True)
                    os.rename(old, gone)
                    target = gone
                shutil.rmtree(target)
            except OSError:
                _warn("local_repo.old_generation_not_removed", repo_key=self.key)

    def _write_json(self, name: str, data: Any, *, durable: bool = False) -> None:  # noqa: ANN401
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=f".{name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
                if durable:
                    f.flush()
                    os.fsync(f.fileno())  # the new bytes are on disk before the name points at them
            os.replace(tmp, self.dir / name)
            if durable:
                _sync_folders({self.dir})  # and the replacement of the name is
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def leftover(self) -> bool:
        """A folder with contents and no marker: what a removal that failed after taking the marker left, whatever its ``rmtree`` had taken by then
        (``files.json`` alone, or only ``.removing``, is one too). Only the lock files a refused call can make do not count.

        A folder that is there but cannot be listed is neither: whether a removal left it cannot be told, so the ``OSError`` is raised (logged), never
        answered as "no folder"."""
        if self.exists():
            return False
        try:
            entries = list(self.dir.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return False  # no folder
        except OSError:
            _warn("local_repo.folder_unlistable", level=logging.ERROR, repo_key=self.key)
            raise
        return any(p.name not in (".repo.lock", ".build.lock") for p in entries)

    def removal_connector_id(self) -> str | None:
        """The connector a removal that did not finish was removing (``.removing``, written before the marker was taken), if it named one."""
        try:
            value = json.loads((self.dir / ".removing").read_text("utf-8")).get("connectorId")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and value else None

    def clear_leftover(self) -> bool:
        """Remove a leftover of a removal (the same removal ``destroy`` does), under the repository lock; False when the folder is not a leftover."""
        with self._lock:
            if not self.leftover():
                return False
            return self.destroy()

    @contextlib.contextmanager
    def lock_if_free(self) -> Iterator[bool]:
        """The repository lock for the block when nobody holds it now; False, and no lock, when somebody does."""
        if not self._lock.enter_if_free():
            yield False
            return
        try:
            yield True
        finally:
            self._lock.release()

    def remove_unclaimed(self) -> bool:
        """Remove what stands under the key unless a connector claims it, deciding under the repository lock (the same removal ``destroy`` does).

        For a DELETE that can name no connector. A folder with no marker (what a removal left, whatever it holds, lock files or nothing included) goes,
        and so does a repository whose marker names no connector or cannot be decoded: a damaged or half-registered repository stays deletable. A
        repository whose marker names a connector is left, and the answer is False: it was registered under the key since the caller looked. The
        look is made under the lock because a look made before it can miss that registration. A removal that fails is ``StoreError('remove_failed')``;
        a marker the system cannot read (``StateReadFailed``) is raised and nothing is removed, since whether it names a connector cannot be told."""
        with self._lock:
            if self.exists():
                try:
                    claimed = read_json_object(self.dir / "repo.json").get("connectorId")
                except StateReadFailed:
                    raise
                except StoreError:
                    claimed = None  # a marker that cannot be decoded names no connector
                if claimed:
                    return False
            return self.destroy()

    def save_meta(self, **updates: Any) -> dict[str, Any]:  # noqa: ANN401
        with self._lock:
            if self.leftover():
                raise StoreError("removal_incomplete")  # what a removal that failed after taking the marker left: a new marker would adopt its contents
            self._ensure_generation()
            commit = {k: v for k, v in updates.items() if k in COMMIT_FIELDS}
            db = ManifestDB(self.dir / "manifest.db")
            kept = bool(commit) and db.exists() and self._versioned(db)
            if kept:  # the commit's fields live in the database
                with db.tx() as conn:
                    for key, value in commit.items():
                        ManifestDB.set_meta(conn, COMMIT_FIELDS[key], json.dumps(value))
            file_updates = {k: v for k, v in updates.items() if not (kept and k in COMMIT_FIELDS)}
            stored = read_json_object(self.dir / "repo.json")
            meta = {**{"repoKey": self.key, "generation": 0, "committedAt": 0}, **stored, **file_updates}
            self._write_json("repo.json", meta)
            return {**meta, **commit} if kept else meta

    @staticmethod
    def _versioned(db: ManifestDB) -> bool:
        with db.read() as conn:
            return bool(ManifestDB.get_meta(conn, "schema_version"))

    def update_meta(self, *, incarnation: str | None = None, only_connector_id: str | None = None, **updates: Any) -> bool:  # noqa: ANN401
        """``save_meta`` for a repository that still exists: False, and nothing written, when it was removed. A sync that ends after its repository was
        removed must not make it again (``save_meta`` starts a new repository). With ``incarnation``, only while the repository under the key is still
        that one: a write meant for a removed repository never lands on the one registered again in its place; with ``only_connector_id``, only while
        it still belongs to that connector."""
        with self._lock:
            if not self.exists() or not self.is_incarnation(incarnation) or not self._belongs_to(only_connector_id):
                return False
            self.save_meta(**updates)
            return True

    def commit(self) -> dict[str, Any]:
        """Publish what is staged as one new generation: the tree the sync walks becomes exactly the files the manifest lists.

        The next generation is built beside the current one (a hard link of each unchanged file, a hard link of each staged one, so it costs no
        bytes the quota does not already count) and ``current`` is switched to it with one atomic rename. A sync reads one generation from start
        to end: it sees the old tree or the new one, never a mix; and a commit that fails before the switch leaves the old generation serving and
        the staged files in place, so it can simply be repeated.

        Whether the commit changes code is decided by comparing what it publishes with the generation it replaces (a code path added, removed or
        with other bytes): staging and dropping a file, or sending the bytes already published, changes nothing. A commit that changes code
        records ``pendingCodeChange`` (the name of the generation it is about to switch to) before the switch, and the metadata write that follows
        the switch clears it, so a repeat after a failure between the two (when the old generation is no longer there to compare with) still
        asks for the graph build. A leftover that names a generation which never became current is ignored.
        """
        status = self.request_commit()
        self.wait_commit(status["requestedEpoch"], incarnation=status["incarnation"])  # the epoch this call was given, not a later one another caller queued
        return self.meta()

    # ------------------------------------------------------------ asynchronous commit
    def commit_status(self) -> dict[str, Any]:
        """``{state, epoch, committedEpoch, reason, heartbeatAt, progress}`` of the repository's commits; a build that was cut off (the process
        restarted) is started again here, from a fresh snapshot of the rows: it publishes what is staged then, as any build that starts late does."""
        return self._commit_status_and_incarnation()[0]

    def _commit_status_and_incarnation(self) -> tuple[dict[str, Any], str | None]:
        """``commit_status`` and the incarnation of the repository it was read from, in one snapshot."""
        # Liveness is read before the state: a build records its failure before it ends, so a run that ends between the two reads cannot leave a
        # stale "queued" beside "not alive" and start a second build.
        alive = self._build_alive()
        db = self._db()
        if db is None:
            return {"state": "idle", "epoch": 0, "committedEpoch": 0, "reason": None, "heartbeatAt": None, "progress": {"done": 0, "total": 0}}, None
        with db.read() as conn:
            conn.execute("BEGIN")  # one snapshot: the fields below agree with each other whatever a commit queues meanwhile
            incarnation = ManifestDB.get_meta(conn, "incarnation")
            get = lambda k, d="0": ManifestDB.get_meta(conn, k, d)  # noqa: E731
            out = {"state": get("commit_state", "idle"), "epoch": int(get("commit_epoch")), "committedEpoch": int(get("committed_epoch")),
                   "reason": get("commit_reason", "") or None, "heartbeatAt": int(get("commit_heartbeat")) or None,
                   "progress": {"done": int(get("commit_done")), "total": int(get("commit_total"))}}
        if out["epoch"] > out["committedEpoch"] and out["state"] in ("queued", "building") and not alive:
            # Resumable: a process that died mid-build left the delta in the database.
            if self.only_connector_id is None:
                self._start_build()
            else:
                with self._lock:
                    self._refuse_another_connectors()
                    self._start_build()
        return out, incarnation

    def _build_alive(self) -> bool:
        with _builds_guard:
            run = _builds.get(str(self.dir))
            return run is not None and not run.done.is_set()

    def _start_build(self) -> _Build:
        incarnation = None
        with contextlib.suppress(Exception):  # the worker's own open reports a database that cannot be read
            incarnation = self._incarnation(self._db())  # read under the repository lock, before the registry's: destroy() takes them in that order
        with _builds_guard:
            run = _builds.get(str(self.dir))
            if run is not None and not run.done.is_set():
                return run
            run = _Build()
            run.incarnation = incarnation
            _builds[str(self.dir)] = run
            parked = _orphans.pop(str(self.dir), None)
            run.on_published = parked[1] if parked and parked[0] == incarnation else []
            # The worker runs in a copy of the caller's context, so the fields bound to the request that asked for the commit are on its log lines.
            run.thread = threading.Thread(target=contextvars.copy_context().run, args=(self._run_builds, run), name=f"local-repo-commit-{self.key[:8]}", daemon=True)
            try:
                run.thread.start()
            except BaseException:
                # No thread (the process is out of them): the run must not stay listed as alive, or no later status read or janitor pass would
                # start another. The queued epoch is in the database and is retried.
                run.finished = True
                if run.on_published:  # the calls this run inherited go back to the queue for the worker that starts next
                    _park(str(self.dir), run.incarnation, run.on_published)
                    run.on_published = []
                run.done.set()
                if _builds.get(str(self.dir)) is run:
                    del _builds[str(self.dir)]
                raise
            return run

    def _attach(self, epoch: int, on_published: Callable[[], None] | None, incarnation: str | None = None) -> None:
        """Make sure a worker will build ``epoch`` and, with ``on_published``, that the call is made once it is published. A worker that has decided
        to end (``finished``) is waited for and a new one started: the worker's last look at the queue and its retirement are one step under
        ``run.guard``, so every epoch queued before that step is built by it and every one after finds it finished. With ``incarnation``, the
        call is dropped, and no worker started, once that repository is gone: a build of a replacement never publishes this epoch."""
        if incarnation is not None and not self._still(incarnation):
            return
        while True:
            run = self._start_build()
            current = None
            with contextlib.suppress(Exception):
                current = self._incarnation(self._db())  # the repository lock, not under the run's
            with run.guard:
                if run.incarnation is not None and current is not None and run.incarnation != current:
                    run.finished = True  # a worker of the repository that was removed: it ends with its own failure, and this epoch gets a worker of its own
                if incarnation is not None and current is not None and current != incarnation:
                    return  # replaced since the check above
                if not run.finished:
                    if on_published is not None:
                        run.on_published.append((epoch, on_published))
                    return
            run.done.wait()
            if isinstance(run.error, FileNotFoundError) and not self.exists():
                return  # the repository was removed: every further worker would end the same way, and its calls go with it (``_settle``)

    def _still(self, incarnation: str) -> bool:
        """Whether ``incarnation`` still stands under the key: False once removed or replaced, True when that cannot be read (the worker's own
        open reports it)."""
        try:
            return self.current_incarnation() == incarnation
        except FileNotFoundError:
            return False
        except Exception:
            return True

    def request_commit(self, on_published: Callable[[], None] | None = None, *, incarnation: str | None = None) -> dict[str, Any]:
        """Ask for what is staged to be published, and return at once with the epoch to wait for.

        A commit gets the next epoch when rows changed since the build that is running took its snapshot (``change_seq`` beyond the snapshot's),
        else it joins the build that is running; on an idle repository it always asks for a new generation. The build runs in the background
        (``_run_builds``) and is resumable: its state is in the database. ``on_published`` is called, from the build's thread, when that build has
        published what it was asked for (a caller that waited and saw it published has nothing to wait for; one that did not is told then).
        With ``incarnation``, the commit is queued only on that repository: ``FileNotFoundError``, and nothing queued, once another stands under the
        key (``on_published`` would otherwise be told of a build of the replacement)."""
        expected = incarnation
        if not self.exists():
            raise FileNotFoundError(str(self.dir))  # removed: nothing is queued, and the lock file is not made again in what a removal left
        with self._lock:
            self._refuse_another_connectors()
            if expected is not None and not self.is_incarnation(expected):
                raise FileNotFoundError(str(self.dir))
            db = self._db(create=True)
            self._ensure_generation()
            with db.tx() as conn:
                get = lambda k, d="0": int(ManifestDB.get_meta(conn, k, d) or d)  # noqa: E731
                incarnation = ManifestDB.get_meta(conn, "incarnation")
                if expected is not None and incarnation != expected:
                    raise FileNotFoundError(str(self.dir))
                requested, done = get("commit_epoch"), get("committed_epoch")
                epoch = requested if requested > done and get("change_seq") <= get("snapshot_seq", "-1") else requested + 1
                ManifestDB.set_meta(conn, "commit_epoch", epoch)
                if ManifestDB.get_meta(conn, "commit_state") in (None, "idle", "failed"):
                    ManifestDB.set_meta(conn, "commit_state", "queued")
                    ManifestDB.set_meta(conn, "commit_reason", "")
        if expected is None:
            self._attach(epoch, on_published)
        else:
            self._attach(epoch, on_published, incarnation)
        queued = {"state": "queued", "epoch": epoch, "committedEpoch": 0, "reason": None, "heartbeatAt": None, "progress": {"done": 0, "total": 0}}
        try:
            out = self._status_of_a_repository_that_may_be_going(incarnation)
        except FileNotFoundError:
            out = queued
        if out["epoch"] < epoch:
            # The repository was removed after this commit was queued, while the build it started was already running (a removed repository reads
            # as one that was never written). The commit was accepted: whoever waits for the epoch is told the repository is gone (``wait_commit``).
            out = queued
        out["requestedEpoch"] = epoch  # the one this call asked for: another commit may have queued a later one by now, and this call waits for its own
        # Which repository accepted it: one removed and registered again under the same key is another, whose epochs and metadata are not this call's.
        out["incarnation"] = incarnation
        return out

    def _status_of_a_repository_that_may_be_going(self, incarnation: str | None = None) -> dict[str, Any]:
        """``commit_status``, with what a read of a repository whose removal is half made raises (its database gone under the read: an I/O error)
        reported as the removal it is, ``FileNotFoundError``. With ``incarnation``, a status read from another repository under the same key (this one
        removed and the key registered again) is that removal too."""
        try:
            if incarnation is None:
                return self.commit_status()
            status, current = self._commit_status_and_incarnation()
        except sqlite3.Error:
            if self.exists():
                raise
            raise FileNotFoundError(str(self.dir)) from None
        if current != incarnation:
            raise FileNotFoundError(str(self.dir))
        return status

    def commit_status_of(self, incarnation: str | None) -> dict[str, Any]:
        """``commit_status`` of the repository ``incarnation`` names; ``FileNotFoundError`` once it was removed (another may stand under the key)."""
        return self._status_of_a_repository_that_may_be_going(incarnation)

    def current_incarnation(self) -> str | None:
        """Which repository stands under the key now; ``FileNotFoundError`` when none does. A database that cannot be read raises: unlike the
        workers' best-effort ``_incarnation``, an unreadable one is not taken for another repository."""
        try:
            db = self._db()
            if db is None:
                raise FileNotFoundError(str(self.dir))
            with db.read() as conn:
                incarnation = ManifestDB.get_meta(conn, "incarnation")
        except sqlite3.Error:
            if self.exists():
                raise
            raise FileNotFoundError(str(self.dir)) from None
        # A removal deletes files in listing order: its registration can be gone while the database is still read.
        if not self.exists():
            raise FileNotFoundError(str(self.dir))
        return incarnation

    def ensure_incarnation(self) -> str | None:
        """``current_incarnation`` for a caller about to commit: a registered repository that has no database yet gets it now (its first commit
        would make it), so its commit is bound like any other. ``FileNotFoundError`` when none is registered; a removed one is not made again."""
        with self._lock:
            if not self.exists():
                raise FileNotFoundError(str(self.dir))
            self._refuse_another_connectors()
            self._db(create=True)
            return self.current_incarnation()

    def is_incarnation(self, incarnation: str | None) -> bool:
        """Whether the repository under this key is still the one ``incarnation`` names (None names whichever is there); False once it was
        removed, even while the removal is half made."""
        if incarnation is None:
            return True
        try:
            return self.current_incarnation() == incarnation
        except FileNotFoundError:
            return False

    def meta_of(self, incarnation: str | None) -> dict[str, Any] | None:
        """``meta`` of the repository ``incarnation`` names, read under the repository lock with the check; None once another stands under the key."""
        with self._lock:
            if not self.exists() or not self.is_incarnation(incarnation):
                return None
            return self.meta()

    def wait_commit(self, epoch: int, timeout: float | None = None, incarnation: str | None = None) -> bool:
        """Wait until ``epoch`` is published; True when it is. A build that failed raises the error that stopped it. A caller is woken when its epoch
        publishes, not only when the worker ends (which can be a later, larger epoch's build). With ``incarnation`` (``request_commit``'s), a
        repository registered again under the key after this one was removed is this one's removal: its epochs never publish this call's files."""
        with _builds_guard:
            run = _builds.get(str(self.dir))
        if run is not None and None not in (run.incarnation, incarnation) and run.incarnation != incarnation:
            run = None  # a build of the repository registered in this one's place: it never publishes this call's epoch, and its end is not this one's
        published = False
        if run is not None:
            end = None if timeout is None else _monotonic() + timeout
            with run.cond:
                while not run.done.is_set():
                    try:
                        if self._status_of_a_repository_that_may_be_going(incarnation)["committedEpoch"] >= epoch:
                            published = True
                            break
                    except FileNotFoundError:
                        pass  # removed while it builds: the worker ends with its own failure, which is raised below once it is done (not while the removal is half made)
                    remaining = None if end is None else end - _monotonic()
                    if remaining is not None and remaining <= 0:
                        break
                    run.cond.wait(1.0 if remaining is None else min(remaining, 1.0))  # bounded: another process may publish without telling this one
        try:
            status = self._status_of_a_repository_that_may_be_going(incarnation)
        except FileNotFoundError:
            if run is not None and not run.done.is_set() and not published:
                return False  # timed out while the removal is half made and its build still runs: not done yet, as in the loop above
            if run is not None and run.error is not None:
                raise run.error from None
            raise
        if status["committedEpoch"] >= epoch:
            return True
        if published:
            # The loop saw the epoch published, and this read no longer does: the repository was removed in between (the worker wakes its waiters
            # before it ends the run, and a removed repository reads as one never written). That is the removal, not a wait still to finish; a False
            # would send ``commit`` on to read the missing manifest as an empty one.
            if run is not None and run.error is not None:
                raise run.error
            raise FileNotFoundError(str(self.dir))
        if run is not None and run.done.is_set() and run.error is not None:
            raise run.error
        if timeout is None and status["state"] == "failed":
            raise StoreError(status["reason"] or "commit_failed")
        if (run is None or run.done.is_set()) and not (self.exists() and self.is_incarnation(incarnation)):
            # the repository was removed and its build has ended and been forgotten (so there is no error to raise); a removed repository has no
            # state to read, which must not look like a commit that is still to come
            raise FileNotFoundError(str(self.dir))
        return False

    @staticmethod
    def _row_still_staged(db: ManifestDB, path: str | None, sha: str | None) -> bool:
        if path is None or sha is None:
            return True  # not told which row: do not guess that it went
        with db.read() as conn:
            row = ManifestDB.row(conn, path)
        return row is not None and row[0] == sha and row[3] == STAGED

    def _take_build_lock(self) -> int | None:
        """The build lock of this repository (a non-blocking ``flock``): held for as long as a build runs, so the janitor of another process can tell a
        live build from a dead one's leftovers. None when another process is building."""
        fd = os.open(self.dir / ".build.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
            return None

    def _wait_build_lock(self, db: ManifestDB) -> int | None:
        """Take the build lock, waiting while a diff, a janitor or another process's build holds it (each holds it briefly or builds what this
        one would), and give up only when no commit is pending any more."""
        while True:
            fd = self._take_build_lock()
            if fd is not None:
                return fd
            with db.read() as conn:
                if int(ManifestDB.get_meta(conn, "commit_epoch", "0") or 0) <= int(ManifestDB.get_meta(conn, "committed_epoch", "0") or 0):
                    return None
            time.sleep(0.05)

    def _commit_pending(self) -> bool:
        db = ManifestDB(self.dir / "manifest.db")
        if not db.exists():
            return False
        with db.read() as conn:
            # A build that failed is not waiting for anything: it stays as it is until a client commits again, and the janitor must not stop for it.
            return (int(ManifestDB.get_meta(conn, "commit_epoch", "0") or 0) > int(ManifestDB.get_meta(conn, "committed_epoch", "0") or 0)
                    and ManifestDB.get_meta(conn, "commit_state", "idle") != "failed")


    def _incarnation(self, db: ManifestDB) -> str | None:
        """Which repository this database is: made with it, so a repository deleted and registered again under the same key is another one."""
        if db is None:
            return None
        try:
            with db.read() as conn:
                return ManifestDB.get_meta(conn, "incarnation")
        except sqlite3.Error:
            return None

    def _epochs(self, db: ManifestDB) -> tuple[int, int]:
        with db.read() as conn:
            return int(ManifestDB.get_meta(conn, "commit_epoch", "0") or 0), int(ManifestDB.get_meta(conn, "committed_epoch", "0") or 0)

    def _run_builds(self, run: _Build) -> None:
        lock_fd: int | None = None
        try:
            # Opening the database and the build lock are part of the build: a failure here (a full disk cannot even open the lock file) is a failed
            # build, recorded like any other, and the thread still ends the run, so a status read or the janitor starts another when space is back.
            db = self._db()
            if db is None:
                raise FileNotFoundError(str(self.dir))  # removed between the request and the thread
            lock_fd = self._wait_build_lock(db)
            if lock_fd is None:  # nothing left to build: whoever held the lock published it
                return
            while True:
                requested, done = self._epochs(db)
                if done >= requested:
                    with run.guard:
                        requested, done = self._epochs(db)  # the last look and the retirement are one step: a commit that queued before it is built here
                        if done >= requested:
                            run.finished = True  # and one that queues after it finds this run finished and gets a worker of its own
                            break
                    continue
                try:
                    self._build_epoch(db, requested)
                except StoreError as exc:
                    # A row deleted or replaced while the build ran took its object with it: the next snapshot no longer names it, so the build is
                    # repeated. It is repeated only when a fresh read shows the failing row is gone or is another version; a row that is still
                    # staged at that sha with no object is bytes that were lost, and that is a failure to report.
                    if exc.reason != "staged_bytes_missing" or self._row_still_staged(db, getattr(exc, "path", None), getattr(exc, "sha", None)):
                        raise
                    continue
                with run.cond:
                    run.cond.notify_all()  # the callers waiting for this epoch
                self._call_published(run, requested)  # an epoch that is published is told at once, whatever a later one does
        except BaseException as error:  # the failure is recorded and raised to whoever waits; the thread must not die silently
            exc = error
            if isinstance(exc, StoreError) and exc.reason == "state_unreadable" and not self.exists():
                exc = FileNotFoundError(str(self.dir))  # what looks damaged under a removal is the removal (see ``_db``)
            run.error = exc
            if isinstance(exc, FileNotFoundError) and not self.exists():
                logger.info("local_repo.commit_removed", extra={"repo_key": self.key, "outcome": "removed"})  # a removal the user asked for, not a failure: no traceback
            else:
                log_failure(logger, "local_repo.commit_failed", exc, include_error_text=False, repo_key=self.key, reason=exc.reason if isinstance(exc, StoreError) else None)  # no text: it can be the repository directory (the org and the user) or a driver's
            try:
                if self.exists():  # a removed repository has no state to write, and taking its lock would make the lock file in the folder again
                    with self._lock:
                        failed_db = self._db()
                        if failed_db is None or (run.incarnation is not None and self._incarnation(failed_db) != run.incarnation):  # an incarnation that could not be read at the start is unknown, not another repository
                            failed_db = None  # the repository at this path is another one by now: its state is not this worker's to write
                        if failed_db is not None:
                            with failed_db.tx() as conn:
                                ManifestDB.set_meta(conn, "commit_state", "failed")
                                ManifestDB.set_meta(conn, "commit_reason", exc.reason if isinstance(exc, StoreError) else type(exc).__name__)
            except Exception:  # the failure cannot be written either (the disk is full): the epoch stays requested and unbuilt, so it is retried
                _warn("local_repo.failure_not_recorded", repo_key=self.key)
            if not isinstance(exc, Exception):
                raise  # an interrupt or an exit of the process ends the thread; it is not swallowed here (the run is still ended below)
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            with run.guard:
                run.finished = True
                leftover, run.on_published = run.on_published, []
            # The calls of a failed epoch are parked for the next build BEFORE the run is ended: an immediate retry starts its worker only after
            # ``done`` is set, and finds them. The calls themselves are made after, outside every lock.
            ready, attach = self._settle(leftover, run.error, run.incarnation)
            run.done.set()
            with run.cond:
                run.cond.notify_all()
            self._call(ready)
            for epoch, cb in attach:
                try:
                    self._attach(epoch, cb)
                except Exception:
                    _warn("local_repo.worker_not_started", repo_key=self.key)

    def _build_grant(self) -> tuple[Path, str]:
        """The ledger and the name of this repository's grant for the copies its build makes: not the name of an upload's grant, which an upload of the same
        repository replaces and clears."""
        base = self.dir.parents[2]
        return base, f"{self.dir.relative_to(base)}#build"

    def _admit_copies(self, snap: sqlite3.Connection) -> int:
        """Refuse the build (``insufficient_space``, nothing written) when the volume cannot take the files it is about to make; else promise them.

        The staged copies of one object share it; once committed, the first path takes the object's inode and every other path gets one of its own (a
        copy or a clone, which the counter counts as an inode either way). That growth is what the counter will rise by when the rows are committed.
        The promise is written in the same store-wide section as the check, so two builds cannot each find the room the other is about to take, and an
        upload sees it too. The build clears it when it ends (``_release_copies``); it expires by itself when the process dies."""
        extra = ManifestDB.commit_growth(snap)  # from the rows this build reads: a diff that lands after the snapshot does not change what it copies
        base, grant = self._build_grant()
        if extra <= 0:
            self._release_copies()  # a promise a crashed build of this repository left is not this build's to keep
            return 0
        with _store_lock(base):  # the free space and the promises of the others are read together
            budget.clear_reservation(base, grant)  # a promise this repository's earlier build left
            admitted = self._budget_now()
            promised = admitted.available - admitted.reserve - budget.reserved_by_others(base, grant)  # every grant but this build's own, an upload of this repository's too
            if extra <= promised:
                budget.write_reservation(base, grant, extra)
                return extra
        logger.warning("local repo: a commit needs room for %d bytes of copies and the volume has not got it", extra)
        raise StoreError("insufficient_space")

    def _release_copies(self) -> None:
        base, grant = self._build_grant()
        try:
            with _store_lock(base):
                budget.clear_reservation(base, grant)
        except (OSError, StoreError, sqlite3.Error):
            _warn("local_repo.promise_not_cleared", repo_key=self.key)

    def _settle_copies(self, promised: int, copied: int) -> None:
        """Lower the build's promise by the bytes it has copied so far: those are in the volume's free space now, so they are not promised as well. What
        is still to be copied stays promised whatever the order of the paths. The write also renews the promise, which expires with a build that stops
        reporting."""
        base, grant = self._build_grant()
        with contextlib.suppress(OSError, StoreError, sqlite3.Error), _store_lock(base):
            budget.write_reservation(base, grant, max(promised - copied, 0))

    @staticmethod
    def _call_now(callbacks: list[Callable[[], None]]) -> None:
        for callback in callbacks:
            try:
                callback()
            except Exception:  # a callback must not end its thread
                _warn("local_repo.callback_failed")

    def _call(self, callbacks: list[Callable[[], None]]) -> None:
        """Make the calls on a thread of their own: a call that waits for a slow broker (a sync submission) must not hold the next epoch's build."""
        if not callbacks:
            return
        try:
            threading.Thread(target=contextvars.copy_context().run, args=(self._call_now, callbacks), name=f"local-repo-calls-{self.key[:8]}", daemon=True).start()
        except RuntimeError:
            self._call_now(callbacks)  # no thread to be had: made here

    def _call_published(self, run: _Build, published: int) -> None:
        with run.guard:
            ready = [cb for epoch, cb in run.on_published if epoch <= published]
            run.on_published = [(epoch, cb) for epoch, cb in run.on_published if epoch > published]
        self._call(ready)

    def _settle(self, leftover: list[tuple[int, Callable[[], None]]], error: BaseException | None, incarnation: str | None = None) -> tuple[list[Callable[[], None]], list[tuple[int, Callable[[], None]]]]:
        """What a worker that is ending still owes: ``(calls to make now, calls to attach to a new worker)``. The calls of epochs already published are
        made; those of a later epoch go to a worker of their own, and those of an epoch whose build failed wait for the next build of the repository
        (parked here, before the run ends) and are made when that one publishes."""
        if not leftover:
            return [], []
        try:
            db = self._db()
            if db is None or (incarnation is not None and self._incarnation(db) != incarnation):
                return [], []  # the repository at this path is another one by now: the calls are not its own
            committed = self._epochs(db)[1]
        except Exception:  # the database cannot be read: the calls wait for the next build of this repository
            _warn("local_repo.calls_not_settled", repo_key=self.key)
            with _builds_guard:
                _park(str(self.dir), incarnation, leftover)
            return [], []
        ready = [cb for epoch, cb in leftover if epoch <= committed]
        waiting = [(epoch, cb) for epoch, cb in leftover if epoch > committed]
        if error is None:
            return ready, waiting
        removed = isinstance(error, FileNotFoundError) or getattr(error, "reason", None) == "repository_removed"
        if waiting and not removed:  # the calls of a repository that is gone are dropped with it
            with _builds_guard:
                _park(str(self.dir), incarnation, waiting)
        return ready, []

    def _build_epoch(self, db: ManifestDB, epoch: int) -> None:
        meta = self.meta()
        current = self.current_tree()
        carried = current is not None and meta.get("pendingCodeChange") == current.name  # a commit that switched but did not finish
        with db.read() as snap:
            # One snapshot for the sequence and the rows: the rows this build places are exactly those at ``snapshot_seq``, so an upload that lands
            # after this point stays staged until a commit asks for it (the next epoch), however soon after it lands.
            snap.execute("BEGIN")
            seq = ManifestDB.get_meta(snap, "change_seq", "0")
            incarnation = ManifestDB.get_meta(snap, "incarnation")
            total = ManifestDB.counters(snap)[0]
            with db.tx() as conn:
                ManifestDB.set_meta(conn, "snapshot_seq", seq)
                ManifestDB.set_meta(conn, "commit_state", "building")
                ManifestDB.set_meta(conn, "commit_heartbeat", _now_ms())
                ManifestDB.set_meta(conn, "commit_done", 0)
                ManifestDB.set_meta(conn, "commit_total", total)
            promised = self._admit_copies(snap)  # the inodes this build makes for paths that share bytes are bytes the volume must have, before the first is written
            self._snapshot = snap
            try:
                new_name, built, lost = self._build_generation(db, self._progress(db, (lambda done, copied: self._settle_copies(promised, copied)) if promised else None))
            finally:
                self._snapshot = None
                if promised:
                    self._release_copies()
        # Decided from the rows this build read (the staged ones it placed, and the paths of its snapshot), not from rows read at another moment: a
        # push that lands while this runs is built by the next epoch, and is then a change against the generation this one publishes.
        changed = self._changes_code(db, current, built, self._built_paths)
        with self._lock:  # the switch, the rows and the objects change together; a push waits for this, not for the build
            if not self.exists():
                raise FileNotFoundError(str(self.dir))  # removed while it was built: nothing is switched, and no folder is made again
            if self._incarnation(db) != incarnation:
                # The repository was deleted (and perhaps registered again under the key) while this built: its generation went with the folder, and
                # the one now at this path is another repository's.
                raise StoreError("repository_removed")
            meta = self.meta()
            if changed and meta.get("pendingCodeChange") != new_name and not self.update_meta(pendingCodeChange=new_name):
                raise FileNotFoundError(str(self.dir))
            self._point_at(new_name)
            updates: dict[str, Any] = {"generation": int(meta.get("generation", 0)) + 1, "committedAt": int(time.time() * 1000)}
            if changed or carried:
                updates["codeChangedAt"] = updates["committedAt"]  # the code graph owes a build after this commit
            updates["pendingCodeChange"] = False
            self._mark_committed(db, built, lost, generation=updates["generation"], fields=updates, epoch=epoch, snapshot_paths=self._built_paths)  # one transaction
            self._retire_old_generations(new_name)

    @staticmethod
    def _progress(db: ManifestDB, renew: Callable[[int, int], None] | None = None) -> Any:  # noqa: ANN401
        last = [0.0]

        def report(done: int, copied: int = 0) -> None:
            now = _monotonic()
            if done % 2000 and now - last[0] < 10:
                return
            last[0] = now
            if renew is not None:
                renew(done, copied)  # the build's promise of room is lowered by what it has written, and lasts as long as the build reports
            with db.tx() as conn:
                ManifestDB.set_meta(conn, "commit_done", done)
                ManifestDB.set_meta(conn, "commit_heartbeat", _now_ms())

        return report

    def _staged_rows(self, db: ManifestDB) -> list[tuple[str, str]]:
        with db.read() as conn:
            return [(p, sha) for p, sha in conn.execute("SELECT path, sha FROM files WHERE state = ?", (STAGED,))]

    def _changes_code(self, db: ManifestDB, current: Path | None, built: list[tuple[str, str]] | None = None,
                      paths: set[str] | None = None) -> bool:
        """Whether publishing the manifest changes the code records of ``current``.

        Only files that become code records count (``code_rule.is_code_record``, the rule the sync itself applies): a change to a file the sync
        leaves out (``dist/``, ``third_party/``, a minified or generated file) moves nothing the code graph holds. A file that becomes a code
        record, stops being one, is added or removed, or has other bytes, is a change. Each tree is judged by its own root ``.gitattributes``, so a
        commit that only changes that file's linguist rules changes the code when it turns a code file in or out."""
        def code(path: Path, rel: str, rules: LinguistExclusions) -> bool:
            return code_rule.is_code_record(rel, lambda: code_rule.read_head(path), rules)

        old_rules = code_rule.read_linguist(current)
        attrs = code_rule.GITATTRIBUTES
        def rejudged(rel: str) -> bool:
            return (old_rules.excludes(rel), old_rules.forces_in(rel)) != (new_rules.excludes(rel), new_rules.forces_in(rel))

        staged_rows = dict(built if built is not None else self._staged_rows(db))  # path -> sha of what this commit places
        with db.read() as conn:
            published = paths if paths is not None else {r[0] for r in conn.execute("SELECT path FROM files")}
        new_rules = code_rule.linguist_at(self._published_source(attrs, current, staged_rows) if attrs in published else None)
        rules_moved = old_rules != new_rules
        # The staged rows are what changes; when the linguist rules moved, every published path is judged again by them.
        for path in sorted(published if rules_moved else staged_rows):
            sha = staged_rows.get(path)
            staged = self._object(sha) if sha is not None else None
            is_staged = staged is not None and staged.is_file() and not staged.is_symlink()
            if sha is not None and not is_staged:
                continue  # not held: the build fails for it, nothing to compare
            if not is_staged and not (rules_moved and rejudged(path)):
                continue  # not staged and judged the same: it carries over from the current generation as it is
            old = (current / path) if current else None
            held = old is not None and _regular(old)
            had = held and code(old, path, old_rules)
            now = code(staged, path, new_rules) if is_staged else held and code(old, path, new_rules)
            if had != now or (now and is_staged and not _same_bytes(staged, old)):
                return True
        with db.read() as conn:
            for dirpath, _dirs, files in os.walk(current, followlinks=False) if current else ():
                rel_dir = os.path.relpath(dirpath, current).replace(os.sep, "/")
                for name in files:
                    rel = name if rel_dir == "." else f"{rel_dir}/{name}"
                    gone = (rel not in paths) if paths is not None else ManifestDB.row(conn, rel) is None
                    if gone and code(Path(dirpath, name), rel, old_rules):
                        return True
        return False

    def _published_source(self, path: str, current: Path | None, staged_rows: dict[str, str]) -> Path | None:
        """The file a commit publishes for ``path``: the staged object of its row, else the current generation's; None when neither is held."""
        sha = staged_rows.get(path)
        staged = self._object(sha) if sha is not None else None
        if staged is not None and staged.is_file() and not staged.is_symlink():
            return staged
        committed = (current / path) if current else None
        return committed if committed is not None and _regular(committed) else None

    def _place(self, src: Path | str, dest: Path | str, *, own_inode: bool) -> bool:
        """Put the bytes of ``src`` at ``dest`` in the new generation, as an inode no other path of any generation shares.

        A committed file is linked from the current generation (its own inode already). A staged object is linked only while nothing else holds it
        (``st_nlink == 1``); otherwise, and when links are refused, it is cloned (reflink) or copied, so identical files never pile up links on
        one inode, which the sync's walk would then skip (it leaves out files with more than ``MAX_LINKS``)."""
        if not own_inode or os.stat(src).st_nlink == 1:
            try:
                os.link(src, dest)
                return False
            except OSError:  # no hard links here: a copy costs time and transient space
                pass
        _clone_or_copy(Path(src), Path(dest))
        return True

    def _build_generation(self, db: ManifestDB, progress: Any = None) -> tuple[str, list[tuple[str, str]], list[str]]:  # noqa: ANN401
        """Build ``generations/gNNNNNN`` from the rows: a staged row's object, a committed row's file in the current generation.

        Returns the name, the staged ``(path, sha)`` that were placed, and the committed paths whose file was not in the current generation (their
        rows become missing, so the diff asks for them again). A staged row whose object is gone fails the commit: it is never served from the
        older copy of the path."""
        if not self.exists():
            raise FileNotFoundError(str(self.dir))  # removed since the worker opened its database: a removal takes ``repo.json`` first (``destroy`` unlinks it before ``rmtree``)
        self.generations.mkdir(exist_ok=True)  # not parents: a repository removed meanwhile (FileNotFoundError) is never made again
        for stale in self.generations.glob(".build-*"):  # left by a commit that died
            shutil.rmtree(stale, ignore_errors=True)
        numbers = [int(p.name[1:]) for p in self.generations.iterdir() if GENERATION_RE.fullmatch(p.name)]
        number = max(numbers, default=-1) + 1
        build = self.generations / f".build-{number:06d}"
        build.mkdir()
        current = self.current_tree()
        built: list[tuple[str, str]] = []
        lost: list[str] = []
        self._built_paths = paths = set()
        build_root, current_root = str(build), (str(current) if current else None)
        real_build = os.path.realpath(build_root)
        link = os.link
        copies: list[Path] = []  # files made by copying: new bytes, which must be synced (a link shares an inode that is already durable)
        copied = 0  # the volume bytes those copies took so far: what the build's promise of room is lowered by
        try:
            snapshot = getattr(self, "_snapshot", None)
            with (contextlib.nullcontext(snapshot) if snapshot is not None else db.read()) as conn:
                made_dirs: set[str] = set()
                for n, (path, sha, state) in enumerate(conn.execute("SELECT path, sha, state FROM files ORDER BY path")):
                    if progress is not None:
                        progress(n, copied)
                    if state == MISSING:
                        continue  # the diff asks for it again: it is not placed, so it is not in the published set (a removal is seen from the tree)
                    dest = f"{build_root}/{path}"
                    folder = dest.rpartition("/")[0]
                    if folder not in made_dirs:
                        _make_dirs_below(build_root, folder)  # never above the build folder: a repository removed meanwhile is not made again
                        if not os.path.realpath(folder).startswith(real_build + os.sep) and os.path.realpath(folder) != real_build:
                            raise StoreError("invalid_path")
                        made_dirs.add(folder)
                    if state == STAGED:
                        src = self._object(sha)
                        if not src.is_file() or src.is_symlink():
                            missing = StoreError("staged_bytes_missing")
                            missing.path, missing.sha = path, sha  # which row, so a retry can check whether it is still the one that is staged
                            raise missing
                        if self._place(src, dest, own_inode=True):
                            copies.append(Path(dest))
                            copied += budget.physical(os.stat(dest).st_size)
                        built.append((path, sha))
                        paths.add(path)
                        continue
                    if current_root is None:
                        lost.append(path)
                        continue
                    try:  # a committed file already has its own inode in the current generation: one link, no stat of the source
                        link(f"{current_root}/{path}", dest, follow_symlinks=False)
                    except FileNotFoundError:
                        lost.append(path)
                        continue
                    except OSError:  # no hard links here
                        _clone_or_copy(Path(f"{current_root}/{path}"), Path(dest))
                        copies.append(Path(dest))
                        copied += budget.physical(os.stat(dest).st_size)
                    paths.add(path)  # only what was placed counts as published
            # The new generation is on disk (its files, every folder and the entry in generations/) before ``current`` can name it and before any
            # row says its files are committed: on a file system that does not order these (a journal that only logs the inode it was asked about)
            # a crash could otherwise leave rows that name a file the served generation does not hold.
            folders = {Path(build_root)}
            for folder in made_dirs:
                node = Path(folder)
                while node != Path(build_root) and node not in folders:
                    folders.add(node)
                    node = node.parent
            self._built_dirs = len(folders)
            _sync_files(copies)
            _sync_folders(folders)
            name = f"g{number:06d}"
            os.rename(build, self.generations / name)
            _sync_folders({self.generations})
        except BaseException:
            shutil.rmtree(build, ignore_errors=True)
            raise
        return name, built, lost

    def _mark_committed(self, db: ManifestDB, built: list[tuple[str, str]], lost: list[str], *, generation: int | None = None,
                        fields: dict[str, Any] | None = None, epoch: int | None = None, snapshot_paths: set[str] | None = None) -> None:
        """Rows become committed only now, after their link was made and the generation switched, and only if the row is still the one that was
        built (compare-and-set on path, sha and state), **in one transaction with everything else the commit decides**: the versions it supersedes
        die at the new generation, its ``generation``, ``committedAt`` and ``codeChangedAt`` and the epoch are written. A crash leaves all of it or
        none. Under the repository lock, so an upload that is writing an object and its row cannot lose the object to the cleanup that follows."""
        with self._lock:
            with db.tx() as conn:
                born = generation if generation is not None else ManifestDB.generation(conn)
                beaten = []  # built rows whose path was uploaded again while the build ran: the compare-and-set did not take them
                for p, sha in built:
                    if conn.execute("UPDATE files SET state = ?, born = ? WHERE path = ? AND sha = ? AND state = ?", (COMMITTED, born, p, sha, STAGED)).rowcount == 0:
                        beaten.append((p, sha))
                conn.executemany("UPDATE files SET state = ? WHERE path = ? AND state = ?", [(MISSING, p, COMMITTED) for p in lost])
                # The version a beaten path was built at is what the tree serves at this generation: keep it readable, pending, like any version
                # a later upload supersedes (the next commit closes it).
                for p, sha in beaten:
                    obj = self._object(sha)
                    st = obj.stat() if obj.is_file() else None
                    if st is not None:
                        conn.execute("INSERT OR IGNORE INTO history (path, sha, size, blocks, mtime_ns, born, died) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                                     (p, sha, st.st_size, st.st_blocks * 512, st.st_mtime_ns, born))
                # Close only the versions THIS commit superseded: a path it built (its new version is the one that became served), or a path that was
                # already gone when the build read its rows. A version superseded by a push that landed after the snapshot stays pending, because
                # the replacement is not part of this generation: the tree still serves the old one.
                built_paths = {p for p, _ in built}
                for p, b in conn.execute("SELECT path, born FROM history WHERE died IS NULL AND born < ?", (born,)).fetchall():
                    if snapshot_paths is None or p in built_paths or p not in snapshot_paths:
                        conn.execute("UPDATE history SET died = ? WHERE path = ? AND born = ?", (born, p, b))
                for key, value in (fields or {}).items():
                    ManifestDB.set_meta(conn, COMMIT_FIELDS[key], json.dumps(value))
                if epoch is not None:
                    ManifestDB.set_meta(conn, "committed_epoch", epoch)
                    ManifestDB.set_meta(conn, "e1_epoch", epoch)
                    ManifestDB.set_meta(conn, "dir_count", getattr(self, "_built_dirs", 0))
                    ManifestDB.set_meta(conn, "pending_upload_bytes", 0)
                    requested = int(ManifestDB.get_meta(conn, "commit_epoch", "0"))
                    ManifestDB.set_meta(conn, "commit_state", "queued" if requested > epoch else "idle")
            try:  # the epoch is published: what is left to clean is the janitor's to repeat, and is not this commit's failure
                self.gc_history(db)
                self._process_candidates(db, in_build=True)
            except Exception:
                _warn("local_repo.cleanup_after_publication_failed", repo_key=self.key)
            self._refresh_summary(db)  # publication and the history collection changed the counter (every path of one object now has its own file)

    def janitor(self) -> dict[str, int]:
        """Clear what a crash or a restart left: half-built generations, staged objects no row names, generations no sync reads, old temporary files.

        Every step is safe to repeat and to be cut off. It takes the repository lock (no push or publish runs meanwhile) and removes half-built
        generations only when it can take the build lock, which a running build, in any process, holds. A build that was cut off is started again
        from the database (``commit_status``)."""
        out = {"builds": 0, "objects": 0, "generations": 0, "temporary": 0}
        if self._db() is None:
            return out
        if self._commit_pending():
            # A commit is waiting for its build, which the janitor leaves alone and comes back to. A build that died with its process is started
            # again here (a restart is when the janitor runs), not left until some client reads the status.
            self.commit_status()
            return out
        with self._lock:
            fd = self._take_build_lock()  # held while this stage works: no build starts, and none runs, in any process
            try:
                if fd is not None:  # with a build running, its half-built generation and the objects its snapshot names are left to it
                    for stale in self.generations.glob(".build-*") if self.generations.is_dir() else ():
                        shutil.rmtree(stale, ignore_errors=True)
                        out["builds"] += 1
                current = self.current_tree()
                if current is not None and fd is not None:  # a running build may have published a generation and not yet switched to it: not ours to retire
                    before = {p.name for p in self.generations.iterdir()}
                    self._retire_old_generations(current.name)
                    out["generations"] = len(before - {p.name for p in self.generations.iterdir()})
                tmp = self.dir / "tmp"
                for leftover in tmp.iterdir() if tmp.is_dir() else ():
                    with contextlib.suppress(OSError):
                        if time.time() - leftover.stat().st_mtime > 3600:
                            leftover.unlink()
                            out["temporary"] += 1
                if fd is not None:  # bounded work: the history that nothing reads, and the objects named in the candidates table
                    db = self._db()
                    self.gc_history(db)
                    self._process_candidates(db, in_build=True)
            finally:
                if fd is not None:
                    os.close(fd)
        # The two slow stages take their locks a piece at a time and remember where they stopped (a cursor in the database), so no pass is
        # O(the repository) and a commit never waits for a whole sweep.
        share = JANITOR_MIN_SLICE_SECONDS / 2  # each slow stage has a share of its own, so repair progresses however much sweeping there is
        out["objects"] = self._sweep_objects(_monotonic() + share)
        if not self._commit_pending():
            self.repair_objects(until=_monotonic() + share)
        self.commit_status()  # a build a dead process left unfinished is started again
        return out

    # ------------------------------------------------------------ what this user holds
    def _user_dir(self) -> Path:
        return self.dir.parent

    def user_repos(self) -> int:
        return sum(1 for d in self._user_dir().glob("*/repo.json")) if self._user_dir().is_dir() else 0

    def user_bytes(self) -> int:
        """What the user's repositories hold in all, this one included: one counter per repository (an older release's ``files.json`` is summed).

        A repository of the user that cannot be read is left out of the sum (and logged): it is that repository's own problem, and it must not stop
        the user's pushes to the others. This repository's own state is not skipped: it is read by the push itself, and refused there."""
        total = 0
        for d in self._user_dir().iterdir() if self._user_dir().is_dir() else ():
            legacy, dbfile = d / "files.json", d / "manifest.db"
            if not (d / "repo.json").is_file():
                continue  # removed (or what a failed removal left): it holds nothing for the quota, and its database is not opened
            try:
                raw = legacy.read_bytes() if legacy.is_file() else None
                if raw is not None and raw.strip() != TOMBSTONE:
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise StoreError("state_unreadable")
                    total += sum(int(v[1]) for v in data.values())
                elif dbfile.is_file():
                    with ManifestDB(dbfile).read() as conn:
                        total += ManifestDB.counters(conn)[1]
            except FileNotFoundError:
                continue  # removed since it was listed
            except (TypeError, ValueError, IndexError, KeyError, AttributeError, OSError, sqlite3.Error, StoreError) as exc:
                if d == self.dir:
                    raise StoreError("state_unreadable") from exc
                _warn("local_repo.quota_repo_unreadable")
        return total

    # ------------------------------------------------------------ changes
    def _build_running(self) -> bool:
        """Whether a build of this repository runs now, in any process: the build lock is held."""
        fd = self._take_build_lock()
        if fd is None:
            return True
        os.close(fd)
        return False

    def _drop_unreferenced(self, shas: list[str], db: ManifestDB) -> None:
        """Remove the objects of removed or replaced rows once no row, current or superseded, names them (after the rows were committed).

        Not while a build runs: its snapshot may still name them; they stay in ``gc_candidates``, and the commit that follows the build takes them."""
        if shas and not self._build_running():
            self._remove_candidates(db)

    def _remove_candidates(self, db: ManifestDB) -> None:
        """``_process_candidates`` after the rows were committed: the result of the call that committed them is not lost to a failure of the cleanup, which
        stays in ``gc_candidates`` for the next pass."""
        try:
            self._process_candidates(db)
        except (OSError, sqlite3.Error):
            _warn("local_repo.object_cleanup_failed", repo_key=self.key)

    def _process_candidates(self, db: ManifestDB, *, limit: int = 2000, in_build: bool = False) -> int:
        """Unlink the objects in ``gc_candidates`` that no row names any more, then forget the candidate. Under the repository lock, re-checking each.

        A crash between the unlink and the deletion of the candidate leaves a candidate whose object is gone, which the next pass drops. Nothing lists
        the object folders."""
        if not in_build and self._build_running():
            return 0
        removed = 0
        with self._lock:
            with db.read() as conn:
                try:
                    candidates = [r[0] for r in conn.execute("SELECT sha FROM gc_candidates LIMIT ?", (limit,))]
                except sqlite3.OperationalError as exc:
                    if "no such table" not in str(exc):
                        raise
                    return 0  # not made yet (another process is repairing the schema, or the first write will): nothing is waiting to be removed
            for sha in candidates:
                with db.tx() as conn:
                    if not ManifestDB.sha_in_use(conn, sha):
                        try:
                            self._object(sha).unlink(missing_ok=True)
                        except OSError:  # the rows are committed: the candidate stays for the next pass, and the caller's result is still returned
                            _warn("local_repo.object_unlink_failed", repo_key=self.key)
                            continue
                        removed += 1
                    conn.execute("DELETE FROM gc_candidates WHERE sha = ?", (sha,))
        return removed

    def horizon(self, conn: sqlite3.Connection) -> int:
        """The newest generation whose history may be collected: no live lease and no sync cursor reads an older one, nor the current generation."""
        found = [ManifestDB.generation(conn)]
        found += [int(r[0]) for r in conn.execute("SELECT g FROM pins WHERE lease_until >= ?", (time.time(),))]
        found += [int(r[0]) for r in conn.execute("SELECT g_synced FROM sync_cursor")]
        return min(found)

    def gc_history(self, db: ManifestDB) -> int:
        """Delete the versions that died at or before the horizon, in one transaction, and name the bytes whose last reference that was as candidates."""
        with self._lock, db.tx() as conn:
            horizon = self.horizon(conn)
            shas = {r[0] for r in conn.execute("SELECT sha FROM history WHERE died IS NOT NULL AND died <= ?", (horizon,))}
            removed = conn.execute("DELETE FROM history WHERE died IS NOT NULL AND died <= ?", (horizon,)).rowcount
            # Every generation below the horizon can no longer be read whole: a version that was live at one of them may be gone. Recorded, so a
            # reader that held no lease (or whose lease ran out) is refused instead of being given a snapshot with holes in it.
            if int(ManifestDB.get_meta(conn, "collected_horizon", "0") or 0) < horizon:
                ManifestDB.set_meta(conn, "collected_horizon", horizon)
            for sha in shas:
                if not ManifestDB.sha_in_use(conn, sha):
                    conn.execute("INSERT OR IGNORE INTO gc_candidates (sha) VALUES (?)", (sha,))
        return removed

    # ------------------------------------------------------------ leases, cursors and snapshots
    def pin_lease(self, seconds: float, owner: str = "") -> tuple[int, int]:
        """Read the current generation and take a lease on it in one transaction, so no commit or collection sits between the read and the mark."""
        db = self._db() if self.exists() else None  # the usual case takes no repository lock, so a lease does not wait behind an upload or a commit
        if db is None:
            with self._lock:  # only to make the database of a repository that has none yet, decided under the lock so a destroy cannot land between
                if not self.exists():
                    raise FileNotFoundError(str(self.dir))  # a repository removed under the sync is not made again by its lease
                db = self._db(create=True)
        with db.tx() as conn:  # the database is not created here: one removed since is FileNotFoundError
            g = ManifestDB.generation(conn)
            cur = conn.execute("INSERT INTO pins (g, lease_until, owner) VALUES (?, ?, ?)", (g, time.time() + seconds, owner))
            return int(cur.lastrowid), g

    def renew_lease(self, lease_id: int, seconds: float) -> bool:
        """Extend a lease that has not expired. A lease that has expired is not renewed: what it read may already have been collected."""
        # No repository lock, as ``pin_lease``: a renewal must not wait behind an upload or a commit, or fail when another process holds the lock.
        try:
            db = self._db()  # not created: a repository removed under the sync stays removed, and its lease is gone with it
            if db is None:
                return False
            with db.tx() as conn:
                now = time.time()
                done = conn.execute("UPDATE pins SET lease_until = ? WHERE id = ? AND lease_until >= ?", (now + seconds, lease_id, now)).rowcount
        except FileNotFoundError:
            return False
        # A removal takes the marker before anything else: a marker still there after the write means the removal had not begun when it landed, and
        # one gone means the sync that holds this lease must stop, not go on retiring records.
        return bool(done) and self.exists()

    def release_lease(self, lease_id: int) -> None:
        with contextlib.suppress(FileNotFoundError):  # removed: ``_db`` opens nothing in a folder with no marker, and its rows are nobody's to change
            db = self._db()
            if db is not None:
                with db.tx() as conn:
                    conn.execute("DELETE FROM pins WHERE id = ?", (lease_id,))

    def set_cursor(self, connector_id: str, g_synced: int, fingerprint: str = "") -> None:
        db = self._db(create=True)  # FileNotFoundError for a folder with no marker: no cursor is kept for what a removal left
        with db.tx() as conn:
            conn.execute("INSERT INTO sync_cursor (connector_id, g_synced, fingerprint) VALUES (?, ?, ?) "
                         "ON CONFLICT(connector_id) DO UPDATE SET g_synced = excluded.g_synced, fingerprint = excluded.fingerprint",
                         (connector_id, g_synced, fingerprint))

    def drop_cursor(self, connector_id: str) -> None:
        with contextlib.suppress(FileNotFoundError):  # removed: its cursors went with it
            db = self._db()
            if db is not None:
                with db.tx() as conn:
                    conn.execute("DELETE FROM sync_cursor WHERE connector_id = ?", (connector_id,))

    def generation(self) -> int:
        db = self._db()
        if db is None:
            return 0
        with db.read() as conn:
            return ManifestDB.generation(conn)

    def snapshot_entries(self, g: int, page: int = 1000) -> Iterator[tuple[str, str, int, int]]:
        """Generation ``g`` as ``(path, sha, size, mtime_ns)``, in path order, in pages that are each a short read, so the WAL can checkpoint while a
        long sync reads. Two rows for one path stop it (``StoreError('snapshot_duplicate')``): the caller must not delete anything on that."""
        after = ""
        while (db := self._db()) is not None:  # each page re-checks for an earlier writer: one that wrote since the last page moves the horizon
            with db.read() as conn:
                # The horizon and the page are read in one transaction: a collection that lands between two autocommit statements would leave the
                # page without rows that were live at ``g`` and not raise.
                conn.execute("BEGIN")
                try:
                    if self._guard(conn) is not None:
                        raise StoreError("generation_collected")  # an earlier release wrote since this call looked: what g holds is not to be trusted
                    if int(ManifestDB.get_meta(conn, "collected_horizon", "0") or 0) > g:
                        raise StoreError("generation_collected")  # its history was collected: nothing holds it; the caller runs a full sync
                    try:
                        rows = ManifestDB.snapshot_page(conn, g, after, page)
                    except ValueError as exc:
                        raise StoreError("snapshot_duplicate") from exc
                finally:
                    conn.execute("ROLLBACK")
            if not rows:
                return
            yield from rows
            after = rows[-1][0]

    def _sweep_objects(self, until: float) -> int:
        """Remove objects no row names, one object folder at a time from where the last pass stopped, until ``until`` (a ``time.monotonic`` value).

        Each folder is swept under the repository lock and the build lock and then let go. An object is judged by an indexed look-up of its sha, not
        by a set of every sha of the repository, and nothing lists the whole object tree. These are the objects no batch ever named (a killed one's)."""
        db = self._db()
        if db is None or not self.objects.is_dir():
            return 0
        with db.read() as conn:
            after = ManifestDB.get_meta(conn, "sweep_cursor", "") or ""
        shards = sorted(d.name for d in self.objects.iterdir() if d.is_dir())
        todo = [n for n in shards if n > after] or shards  # past the cursor; wrapped to the first when it is at the end
        removed, last, done = 0, after, True
        for name in todo:
            if _monotonic() > until or self._commit_pending():
                done = False
                break
            with self._lock:
                fd = self._take_build_lock()
                if fd is None:
                    done = False
                    break  # a build runs: its objects are not for the sweep
                try:
                    try:
                        listing = list((self.objects / name).iterdir())
                    except FileNotFoundError:
                        listing = []  # another process's sweep removed the empty folder between the listing of folders and this lock
                    for obj in listing:
                        with db.read() as conn:
                            used = ManifestDB.sha_in_use(conn, obj.name)
                        if not used:
                            try:
                                obj.unlink(missing_ok=True)
                            except OSError:
                                _warn("local_repo.object_unlink_failed", repo_key=self.key)  # the next pass tries again
                                continue
                            removed += 1
                    with contextlib.suppress(OSError):
                        (self.objects / name).rmdir()
                finally:
                    os.close(fd)
            last = name
        with db.tx() as conn:
            ManifestDB.set_meta(conn, "sweep_cursor", last if not done else "")
        return removed

    def resend_paths(self) -> set[str]:
        """Paths whose record the next sync must send again whatever it thinks of them (their object was made again)."""
        db = self._db()
        if db is None:
            return set()
        with db.read() as conn:
            try:
                return {r[0] for r in conn.execute("SELECT path FROM resend")}
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    return set()  # a database made before the table: nothing is waiting to be sent again (the first write makes it)
                raise

    def clear_resend(self, paths: set[str]) -> None:
        if not paths:
            return
        with contextlib.suppress(FileNotFoundError):  # removed: a removed repository's rows are nobody's to change
            db = self._db()
            if db is not None:
                with db.tx() as conn:
                    conn.executemany("DELETE FROM resend WHERE path = ?", [(p,) for p in paths])

    def lease_seconds(self) -> float:
        """How long a sync's lease lasts between renewals: three times the longest a renewal gap could be at this repository's measured cost of reading
        a file (a first sync has no measurement and starts from the cost of a manifest entry), never under a minute. The lease is renewed by a timer
        every third of it, so this is how long a stalled sync is held for, not how long a sync may run."""
        db = self._db()
        files, per_file = 0, 0.005
        if db is not None:
            with db.read() as conn:
                files = ManifestDB.counters(conn)[0]
                measured = float(ManifestDB.get_meta(conn, "sync_seconds_per_file", "0") or 0)
                diff_s, diff_n = float(ManifestDB.get_meta(conn, "diff_seconds", "0") or 0), float(ManifestDB.get_meta(conn, "diff_entries", "0") or 0)
            per_file = measured or (diff_s / diff_n * 20 if diff_n else per_file)
        gap = 0.0
        if db is not None:
            with db.read() as conn:
                gap = float(ManifestDB.get_meta(conn, "lease_gap_seconds", "0") or 0)
        # the longest silent stretch is a tenth of the sync's work, the lease covers three of them, and never less than twice a gap a lease was lost in
        return max(60.0, 3 * per_file * files / 10, 2 * gap)

    def note_lease_gap(self, seconds: float) -> None:
        """A lease was lost after this long without a renewal getting through: the next lease must outlast it, or a sync whose phase always runs that
        long would fail every time."""
        with contextlib.suppress(FileNotFoundError):  # removed: its database is nobody's to write
            db = self._db()
            if db is not None:
                with db.tx() as conn:
                    kept = float(ManifestDB.get_meta(conn, "lease_gap_seconds", "0") or 0)
                    ManifestDB.set_meta(conn, "lease_gap_seconds", max(kept, seconds))

    def note_sync_cost(self, seconds: float) -> None:
        """Remember what a sync cost per file, so the next lease is sized from it."""
        with contextlib.suppress(FileNotFoundError):  # removed: as ``note_lease_gap``
            db = self._db()
            if db is not None:
                with db.tx() as conn:
                    files = max(ManifestDB.counters(conn)[0], 1)
                    ManifestDB.set_meta(conn, "sync_seconds_per_file", seconds / files)

    def snapshot_row(self, g: int, path: str) -> tuple[str, int, int] | None:
        """``(sha, size, mtime_ns)`` of ``path`` at generation ``g``, or None: one point read (the committed row born by ``g``, else the version of
        ``history`` that was live at ``g``). Refuses a generation whose history was collected."""
        db = self._db()
        if db is None:
            return None
        with db.read() as conn:
            if int(ManifestDB.get_meta(conn, "collected_horizon", "0") or 0) > g:
                raise StoreError("generation_collected")
            row = conn.execute("SELECT sha, size, mtime_ns FROM files WHERE path = ? AND state = 0 AND born <= ?", (path, g)).fetchone()
            if row is None:
                row = conn.execute("SELECT sha, size, mtime_ns FROM history WHERE path = ? AND born <= ? AND (died IS NULL OR died > ?) "
                                   "ORDER BY born DESC LIMIT 1", (path, g, g)).fetchone()
        return (row[0], int(row[1]), int(row[2])) if row else None

    def open_object(self, sha: str, size: int | None = None) -> int:
        """Open the object of ``sha`` read-only and return the descriptor, or raise ``StoreError('object_missing')``.

        It is the store's own file: the path is built from a validated sha under ``objects/``, opened one component at a time with ``O_NOFOLLOW``
        from a directory descriptor, on the same device as the store, and a size that is not the row's is refused. No link-count rule applies."""
        if not SHA_RE.fullmatch(sha):
            raise StoreError("object_missing")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        dirflag = getattr(os, "O_DIRECTORY", 0)
        try:
            root = os.open(self.objects, os.O_RDONLY | dirflag)
        except OSError as exc:
            raise StoreError("object_missing") from exc
        try:
            shard = os.open(sha[:2], os.O_RDONLY | dirflag | nofollow, dir_fd=root)
            try:
                fd = os.open(sha, os.O_RDONLY | os.O_NONBLOCK | nofollow, dir_fd=shard)  # a FIFO in its place must not block the open
            finally:
                os.close(shard)
        except OSError as exc:
            raise StoreError("object_missing") from exc
        finally:
            os.close(root)
        try:
            st = os.fstat(fd)
            ok = stat.S_ISREG(st.st_mode) and st.st_dev == os.stat(self.objects).st_dev and (size is None or st.st_size == size)
            if ok:
                os.set_blocking(fd, True)
                return fd
        except BaseException as exc:  # the repository went between the open and the check: the descriptor must not outlive this call
            os.close(fd)
            if isinstance(exc, OSError):
                raise StoreError("object_missing") from exc
            raise
        os.close(fd)
        raise StoreError("object_missing")

    def report_damaged_object(self, sha: str) -> None:
        """An object whose bytes are not its sha: take it away, so the repair pass finds the committed row without its object and makes it again from
        the verified tree file (or marks the row missing, and the diff asks for it). It is never served again meanwhile.

        A reader reports the bytes it opened, and a valid upload may have replaced the object since: under the repository lock (which an upload holds
        while it replaces it) the object that is there now is read again, and taken away only when it is still not its sha."""
        obj = self._object(sha)
        with self._lock:
            try:
                if hashlib.sha256(obj.read_bytes()).hexdigest() == sha:
                    return  # the object at this path is whole: what was reported was an earlier file of this name
            except FileNotFoundError:
                return
            except OSError:
                pass  # unreadable is damaged
            obj.unlink(missing_ok=True)

    def repair_objects(self, scan: int = 1000, until: float | None = None) -> int:
        """Re-create the object of a committed row whose object is missing or the wrong size, by linking the tree file after its sha is verified.

        Objects of committed rows are kept from the versioned-rows release on; a store that the earlier release ran (or a rollback to it) has none, or
        has lost some. A tree file whose bytes do not match the row makes the row ``missing``, so the diff asks for it again. At most ``scan`` rows are
        looked at per call, in path order from a cursor kept in the database (a keyset read, never a scan of the table); the cursor wraps at the end."""
        db = self._db()
        current = self.current_tree()
        if db is None or current is None:
            return 0
        fixed = 0
        with self._lock:
            with db.read() as conn:
                after = ManifestDB.get_meta(conn, "repair_cursor", "") or ""
                rows = [(p, sha, size) for p, sha, size in conn.execute(
                    "SELECT path, sha, size FROM files WHERE state = ? AND path > ? ORDER BY path LIMIT ?", (COMMITTED, after, scan))]
            looked = 0
            for path, sha, size in rows:
                if until is not None and looked and _monotonic() > until:
                    break  # this stage's share of the slice is used; the cursor keeps the place
                looked += 1
                obj = self._object(sha)
                if obj.is_file() and obj.stat().st_size == size:
                    continue
                src = current / path
                try:
                    data = src.read_bytes() if src.is_file() and not src.is_symlink() else None
                except OSError:
                    data = None
                if data is None or hashlib.sha256(data).hexdigest() != sha:
                    # Not re-makeable here: the row stays committed (the path stays in every generation it was in, and its record is kept, as for any file
                    # that cannot be read), and the diff asks the client for the bytes again.
                    with db.tx() as conn:
                        conn.execute("INSERT OR REPLACE INTO damaged (path, sha) VALUES (?, ?)", (path, sha))
                    continue
                with db.tx() as conn:  # first: the record may have been indexed from other bytes (or not at all), so the next sync sends it again. An object that
                    conn.execute("INSERT OR IGNORE INTO resend (path) VALUES (?)", (path,))  # is made and whose request was not recorded would pass
                    conn.execute("DELETE FROM damaged WHERE path = ?", (path,))  # the size check of the next pass, and the request would be lost
                obj.parent.mkdir(parents=True, exist_ok=True)
                obj.unlink(missing_ok=True)
                try:
                    os.link(src, obj)
                except OSError:
                    _clone_or_copy(src, obj)
                fixed += 1
            with db.tx() as conn:
                done_all = looked == len(rows) and len(rows) < scan
                ManifestDB.set_meta(conn, "repair_cursor", "" if done_all else rows[looked - 1][0] if looked else "")
        return fixed

    def diff(self, files: list[dict[str, Any]], complete: bool, deleted: list[str], *, deadline: float | None = None) -> Diff:  # noqa: FBT001
        """Compare a page of the client's manifest with the stored one.

        The rows change only for removals, in one transaction; the staged objects of the removed rows are unlinked after it commits, so a stop, a
        crash or an error in between leaves rows that never name bytes the store has lost (the older order served the old committed bytes under
        the new hash). With a ``deadline`` (``time.monotonic()`` value) a page that is not ``complete`` stops once it passes: ``processed`` says how
        many of its entries were judged, and ``deleted_processed`` how many deletions were applied; the client sends the rest again. A
        ``complete`` page is never cut short: what it does not list is removed, which needs all of it."""
        out, lim = Diff(), self.limits
        doomed: list[str] = []
        with self._lock:
            if not self.exists():
                raise FileNotFoundError(str(self.dir))  # removed: the rows of what is left are nobody's to change
            self._refuse_another_connectors()
            started = _perf()
            db = self._db()
            if db is None:
                db = self._db(create=True)
            out.deleted_processed = len(deleted)
            with db.tx() as conn:
                before = {r[0] for r in conn.execute("SELECT path FROM files")} if complete else set()
                for n, raw in enumerate(deleted):
                    if deadline is not None and not complete and n % _DEADLINE_EVERY == _DEADLINE_EVERY - 1 and time.monotonic() > deadline:
                        out.deleted_processed, out.processed = n, 0
                        break
                    try:
                        path = clean_path(raw)
                    except StoreError as exc:
                        out.rejected.append({"path": str(raw)[:200], "reason": exc.reason})
                        continue
                    if self._drop_row(conn, path, doomed):
                        out.deleted.append(path)
                else:
                    self._judge(out, conn, files, complete, deadline, before, doomed, lim)
                asked = out.upload_bytes  # added as each entry was accepted, under its normalized path: the unjudged rest of a page is not scanned
                if out.processed:  # the measured cost of a manifest entry, for the page size the server advertises
                    ManifestDB.set_meta(conn, "diff_seconds", float(ManifestDB.get_meta(conn, "diff_seconds", "0") or 0) + (_perf() - started))
                    ManifestDB.set_meta(conn, "diff_entries", int(ManifestDB.get_meta(conn, "diff_entries", "0") or 0) + out.processed)
                if asked:  # what this push still has to send, for the reserve (cleared when it is published)
                    ManifestDB.set_meta(conn, "pending_upload_bytes", int(ManifestDB.get_meta(conn, "pending_upload_bytes", "0") or 0) + asked)
            self._drop_unreferenced(doomed, db)
            if doomed:
                self._refresh_summary(db)  # the bytes that went are not held any more: the store's summary says so, apart from the diff's own result
        return out

    def _refresh_summary(self, db: ManifestDB) -> None:
        """Set this repository's entry in the store's byte summary from its counter, under the store-wide lock. Best effort: a summary that cannot be
        written is dropped and rebuilt from the databases."""
        base = self.dir.parents[2]
        try:
            with db.read() as conn:
                held = int(ManifestDB.get_meta(conn, "physical_bytes", "0") or 0)
            with _store_lock(base):
                budget.set_repo_bytes(base, str(self.dir.relative_to(base)), held, _physical_of)
        except (OSError, StoreError, sqlite3.Error):
            _warn("local_repo.summary_update_failed")
            with contextlib.suppress(OSError):
                (base / budget.SUMMARY).unlink(missing_ok=True)

    @staticmethod
    def _drop_row(conn: sqlite3.Connection, path: str, doomed: list[str]) -> bool:
        row = ManifestDB.row(conn, path)
        if row is None:
            return False
        ManifestDB.supersede(conn, path)  # a committed version stays readable by the snapshots that read it, until the commit closes it
        conn.execute("DELETE FROM files WHERE path = ?", (path,))
        ManifestDB.bump(conn, -1, -row[1])
        ManifestDB.bump_seq(conn)
        if row[3] == STAGED:
            doomed.append(row[0])
            conn.execute("INSERT OR IGNORE INTO gc_candidates (sha) VALUES (?)", (row[0],))
        return True

    def _judge(self, out: Diff, conn: sqlite3.Connection, files: list[dict[str, Any]], complete: bool, deadline: float | None,  # noqa: FBT001
               before: set[str], doomed: list[str], lim: dict[str, int]) -> None:
        listed: set[str] = set()
        tree = self.tree  # one generation for the whole call: the pointer read and its stats are per call, not per entry
        room = lim["maxFiles"] - ManifestDB.counters(conn)[0]
        out.processed = len(files)
        for n, entry in enumerate(files):
            if deadline is not None and not complete and n % _DEADLINE_EVERY == _DEADLINE_EVERY - 1 and time.monotonic() > deadline:
                out.processed = n
                return
            try:
                path = clean_path(entry.get("path"))
            except StoreError as exc:
                out.rejected.append({"path": str(entry.get("path"))[:200], "reason": exc.reason})
                continue
            sha, size = entry.get("sha256"), entry.get("size")
            if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or not isinstance(size, int) or size < 0:
                out.rejected.append({"path": path, "reason": "invalid_path"})
                continue
            if is_ignored(path):
                out.rejected.append({"path": path, "reason": "ignored"})
                continue
            if size > self.file_limit(path):
                out.rejected.append({"path": path, "reason": "too_large"})
                continue
            listed.add(path)
            cur = ManifestDB.row(conn, path)
            if cur and cur[0] == sha and ((cur[3] == STAGED and self._object(sha).is_file())
                                          or (cur[3] == COMMITTED and (tree / path).is_file() and not ManifestDB.is_damaged(conn, path))):
                out.unchanged += 1
                continue
            if not cur:
                if room <= 0:
                    out.rejected.append({"path": path, "reason": "too_many_files"})
                    continue
                room -= 1
            out.upload.append(path)
            out.upload_bytes += size
        if complete:
            for path in sorted(before - listed - set(out.deleted)):
                if self._drop_row(conn, path, doomed):
                    out.deleted.append(path)

    def _user_file_lock(self) -> contextlib.AbstractContextManager[None]:
        """An ``flock`` on the user's folder, held for a batch: two processes on the volume (a rolling restart) cannot each read the same quota and
        both spend it. Other users' batches do not wait for it. A wait that runs out is ``repository_busy``, like the repository lock's."""
        return _user_flock(self._user_dir())

    def store(self, files: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, str]]]:
        """Stage a batch: each file's bytes are written and synced under their sha, then one transaction records the rows and the counters."""
        stored: list[str] = []
        rejected: list[dict[str, str]] = []
        lim = self.limits
        written: list[Path] = []
        started = _perf()
        base = self.dir.parents[2]
        name = str(self.dir.relative_to(base))
        estimate = sum(budget.physical(len(str(e.get("content") or "").encode("utf-8", "replace"))) for e in files)
        # The user's quota is read and then spent: the user's lock (this process's threads, and any other process on the volume) is held across it.
        # The repository's own lock carries the batch; the store-wide lock below is held only for short sections.
        with self._user_lock, self._user_file_lock(), self._lock:
            if not self.exists():
                raise FileNotFoundError(str(self.dir))  # removed (a purge of the user's folder) while this batch waited: nothing is made again
            self._refuse_another_connectors()
            db = self._db(create=True)
            self.objects.mkdir(parents=True, exist_ok=True)
            user_total = self.user_bytes()
            self._process_candidates(db)  # bytes no row names any more are gone from the disk before this batch is admitted against it
            building = self._build_running()  # a build's snapshot may still name what an upload replaces: no credit for bytes that stay on disk
            with _store_lock(base):  # admission: promise this batch part of the free bytes, so a batch of another repository cannot spend the same
                admitted = self._budget_now()  # the free space is read here, with the promises of the others: a batch that finished meanwhile has been counted
                try:
                    promised = admitted.available - admitted.reserve - budget.reserved_by_others(base, name)
                    room = max(min(estimate, promised), 0)
                    budget.write_reservation(base, name, room)
                except budget.LedgerUnreadable:
                    raise StoreError("repository_busy") from None  # the promises of the others are not known: nothing is admitted until they are (a retry)
            with _Reservation(base, name) as res, db.tx() as conn:
                count, total = ManifestDB.counters(conn)
                stored_bytes = 0
                renewed = _monotonic()
                for entry in files:
                    if _monotonic() - renewed > budget.RESERVATION_TTL_SECONDS / 3:
                        # A slow batch keeps its grant: it expires for a batch that died, and another repository must not be promised these bytes.
                        with contextlib.suppress(OSError, StoreError), _store_lock(base):
                            budget.renew_reservation(base, name)
                        renewed = _monotonic()
                    try:
                        path = clean_path(entry.get("path"))
                    except StoreError as exc:
                        rejected.append({"path": str(entry.get("path"))[:200], "reason": exc.reason})
                        continue
                    content = entry.get("content")
                    old = ManifestDB.row(conn, path)
                    old_size = old[1] if old else 0
                    if is_ignored(path):
                        reason = "ignored"
                    elif not isinstance(content, str) or "\x00" in content:
                        reason = "binary"
                    else:
                        try:
                            data = content.encode("utf-8")
                        except UnicodeEncodeError:
                            data = b""
                            reason = "binary"
                        else:
                            digest = hashlib.sha256(data).hexdigest()  # once: the checks below and the object use it
                            reason = ("too_large" if len(data) > self.file_limit(path)
                                      else "hash_mismatch" if digest != entry.get("sha256")
                                      else "too_many_files" if old is None and count >= lim["maxFiles"]
                                      else "too_large" if total - old_size + len(data) > lim["maxTotalBytes"]
                                      else "user_quota" if user_total - old_size + len(data) > lim["maxUserBytes"] else "")
                    if reason:
                        rejected.append({"path": path, "reason": reason})
                        continue
                    if ManifestDB.has_below(conn, path):
                        rejected.append({"path": path, "reason": "invalid_path"})  # a directory with files in it; the client sends those deletions first
                        continue
                    shared = ManifestDB.has_object(conn, digest) and self._object(digest).is_file()  # bytes some row names, and whose object is there, cost nothing more
                    growth = 0 if shared else budget.physical(len(data))
                    if (not building and old is not None and old[3] == STAGED and old[0] != digest
                            and ManifestDB.ref_count(conn, old[0]) == 1):
                        growth = max(growth - budget.physical(old[1]), 0)  # the staged bytes this upload replaces are named by no other row: they go (a swap needs no more room, but it never adds room: the bytes are still on the disk until they are removed)
                    if growth > 0 and growth > room:
                        rejected.append({"path": path, "reason": "insufficient_space"})  # the volume cannot take it without eating into the reserve
                        continue
                    sha = digest
                    try:
                        blocks = self._put_object(sha, data, written)
                    except StoreError as exc:
                        rejected.append({"path": path, "reason": exc.reason})
                        continue
                    except OSError as exc:
                        if exc.errno != errno.ENOSPC:
                            raise
                        rejected.append({"path": path, "reason": "insufficient_space"})  # the volume filled under this batch: this file waits, not a 500
                        continue
                    # A file where a directory is now needed goes away, but only now that the new file is stored: a refused upload removes nothing.
                    for i in range(1, len(path.split("/"))):
                        anc = "/".join(path.split("/")[:i])
                        gone = ManifestDB.row(conn, anc)
                        if gone is not None:
                            ManifestDB.supersede(conn, anc)
                            conn.execute("DELETE FROM files WHERE path = ?", (anc,))
                            if gone[3] == STAGED:
                                conn.execute("INSERT OR IGNORE INTO gc_candidates (sha) VALUES (?)", (gone[0],))
                            count -= 1
                            total -= gone[1]
                            user_total -= gone[1]
                    ManifestDB.supersede(conn, path)  # the committed version this upload replaces, kept for the snapshots that read it
                    if old is not None and old[3] == STAGED and old[0] != sha:
                        conn.execute("INSERT OR IGNORE INTO gc_candidates (sha) VALUES (?)", (old[0],))  # the staged bytes it replaces are no longer named
                    if conn.execute("DELETE FROM damaged WHERE path = ?", (path,)).rowcount:  # new bytes for the path: whatever was wrong with the old ones is over
                        conn.execute("INSERT OR IGNORE INTO resend (path) VALUES (?)", (path,))  # and its record, which may be truncated or failed, is sent again
                    conn.execute("INSERT INTO files (path, sha, size, blocks, state, born, mtime_ns) VALUES (?, ?, ?, ?, ?, 0, ?) "
                                 "ON CONFLICT(path) DO UPDATE SET sha = excluded.sha, size = excluded.size, blocks = excluded.blocks, state = excluded.state, "
                                 "born = 0, mtime_ns = excluded.mtime_ns",
                                 (path, sha, len(data), blocks, STAGED, self._object(sha).stat().st_mtime_ns))
                    if old is None:
                        count += 1
                    total += len(data) - old_size
                    user_total += len(data) - old_size
                    room -= growth
                    stored_bytes += len(data)
                    stored.append(path)
                ManifestDB.set_meta(conn, "file_count", count)
                ManifestDB.set_meta(conn, "total_bytes", total)
                pending = int(ManifestDB.get_meta(conn, "pending_upload_bytes", "0") or 0)
                ManifestDB.set_meta(conn, "pending_upload_bytes", max(pending - stored_bytes, 0))
                ManifestDB.set_meta(conn, "ingest_bytes", int(ManifestDB.get_meta(conn, "ingest_bytes", "0") or 0) + stored_bytes)
                ManifestDB.set_meta(conn, "ingest_seconds", float(ManifestDB.get_meta(conn, "ingest_seconds", "0") or 0) + (_perf() - started))
                if stored:
                    ManifestDB.bump_seq(conn)
                self._make_durable(written)  # the bytes are on disk before the rows that name them are committed
                res.held = int(ManifestDB.get_meta(conn, "physical_bytes", "0") or 0)  # the summary takes it after the rows commit, in a short store-wide section
            self._remove_candidates(db)  # the bytes this batch replaced go now, not at some later pass; the rows are committed, so a failure here is not the batch's
        return stored, rejected

    def file_limit(self, path: str) -> int:
        """The most one file may hold, by the reader it will reach: the code parser's limit for what it reads, the transport's bound for what it does
        not (csv, tsv, json, yaml), and in every case an operator's ``PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES`` when one is set."""
        if os.environ.get("PIPESHUB_LOCAL_REPO_MAX_FILE_BYTES"):
            return self.limits["maxFileBytes"]
        transport = MAX_BODY_BYTES - ENVELOPE_BYTES
        if path.rpartition(".")[2].lower() in UNPARSED_EXTENSIONS:
            return transport
        from app.modules.parsers.code_parser import engine

        return min(transport, engine.MAX_FILE_SIZE_BYTES)

    def transport_limits(self, call_budget_seconds: float) -> dict[str, Any]:
        """What a client needs to size its calls: the body limit, the path bound, and the page that is certain to fit in both the body and the time.

        ``manifestPageSize`` is the count whose worst-case encoding (six bytes a path character) fits the body, and, once this repository has measured
        its diff cost, no more than half the call budget divided by that cost. A client may send more when its own encoded body fits ``maxBodyBytes``."""
        by_body = MAX_BODY_BYTES // (6 * MAX_PATH_BYTES + ENTRY_BYTES)
        cost, source = 0.0, "body"
        db = self._db()
        if db is not None:
            with db.read() as conn:
                seconds, entries = float(ManifestDB.get_meta(conn, "diff_seconds", "0") or 0), float(ManifestDB.get_meta(conn, "diff_entries", "0") or 0)
            cost = seconds / entries if entries > 0 else 0.0
        by_time = int(call_budget_seconds / 2 / cost) if cost > 0 else by_body
        return {"maxBodyBytes": MAX_BODY_BYTES, "maxPathBytes": MAX_PATH_BYTES, "manifestPageSize": max(1, min(by_body, by_time)),
                "manifestPageSource": "time" if by_time < by_body else source, "diffSecondsPerEntry": round(cost, 7)}

    def budget(self) -> budget.Budget:
        """What a push may still take from the volume, and the terms it is made of (reported with the limits). It samples the other writers into
        files every writer of the volume shares, so it is computed under the store-wide lock, like every other change to them. The repository's own
        numbers are read first, before that lock is taken: the repository lock comes before the store lock everywhere (an upload holds the one and
        waits for the other)."""
        inputs = self._budget_inputs()
        with _store_lock(self.dir.parents[2]):
            return self._compute_budget(*inputs)

    def _budget_now(self) -> budget.Budget:
        """``budget`` for a caller that already holds the store-wide lock (and the repository's)."""
        return self._compute_budget(*self._budget_inputs())

    def _budget_inputs(self) -> tuple[int, float, int, int]:
        db = self._db()
        pending, rate, own, dirs = 0, 0.0, 0, 0
        if db is not None:
            with db.read() as conn:
                get = lambda k: float(ManifestDB.get_meta(conn, k, "0") or 0)  # noqa: E731
                pending, own, dirs = int(get("pending_upload_bytes")), int(get("physical_bytes")), int(get("dir_count"))  # folders of the last generation built
                rate = get("ingest_bytes") / get("ingest_seconds") if get("ingest_seconds") > 0 else 0.0
        return pending, rate, own, dirs

    def _compute_budget(self, pending: int, rate: float, own: int, dirs: int) -> budget.Budget:
        base = self.dir.parents[2]
        return budget.compute(base=base, repo_dir_name=str(self.dir.relative_to(base)), own_physical=own, pending_bytes=pending, ingest_rate=rate,
                              largest_file=self.limits["maxFileBytes"], dir_count=dirs, physical_of=_physical_of)

    def export_for_downgrade(self) -> dict[str, Any]:
        """Write ``files.json`` for the release without the database: committed rows only, at their committed sha.

        Refused while any row is staged or any deletion is not yet committed (commit first): the older release looks for staged bytes at
        ``staging/<path>``, where these are not, and would publish the older file under the newer sha, or drop a file the published tree still serves.
        Rows whose bytes are not held (missing) are left out, so the older release's next commit
        drops those files from the tree until they are pushed again; they are listed in the result."""
        with self._lock:
            db = self._db()
            if db is None:
                if self.exists():
                    return {"exported": 0, "leftOutMissing": []}  # registered, nothing pushed: the older release reads no manifest as an empty repository, which it is
                raise StoreError("not_pushed")
            with db.read() as conn:
                if conn.execute("SELECT 1 FROM files WHERE state = ? LIMIT 1", (STAGED,)).fetchone():
                    raise StoreError("staged_rows")
                known = {p for (p,) in conn.execute("SELECT path FROM files")}
            current = self.current_tree()
            for dirpath, _dirs, names in os.walk(current, followlinks=False) if current else ():
                rel_dir = os.path.relpath(dirpath, current).replace(os.sep, "/")
                if any((name if rel_dir == "." else f"{rel_dir}/{name}") not in known for name in names):
                    raise StoreError("unpublished_deletions")  # a deletion not yet committed: the tree still serves the file, the rows no longer name it
            with db.read() as conn:
                rows = {p: [sha, int(size)] for p, sha, size in conn.execute("SELECT path, sha, size FROM files WHERE state = ?", (COMMITTED,))}
                missing = [r[0] for r in conn.execute("SELECT path FROM files WHERE state = ?", (MISSING,))]
            with db.tx() as conn:
                # The older release owns the manifest from here: what the database imported before no longer says what the database holds, so a later
                # ``files.json`` with the same bytes (the older release staging a file again) must be imported again, not taken for a known one.
                ManifestDB.set_meta(conn, "imported_from", "")
            self._write_json("files.json", rows, durable=True)  # the guide starts the older release next: a power loss must not leave the marker in its place
            with db.tx() as conn:
                ManifestDB.set_meta(conn, "downgraded_at", _now_ms())
            return {"exported": len(rows), "leftOutMissing": missing}

    def destroy(self, only_connector_id: str | None = None) -> bool:
        """Remove the mirror; False when it was left alone. A removal that fails is logged and raised as ``StoreError('remove_failed')``, never silent.

        ``only_connector_id``: remove it only while it still belongs to that connector. A delete that runs later (the connector's deletion is an
        event) must not take the files of a repository that was registered again under the same key in the meantime."""
        with self._lock:
            if self.exists() and not self._belongs_to(only_connector_id):  # no marker: the leftover of this removal
                logger.info("local repo: a repository now belongs to another connector; its files are left", extra={"repo_key": self.key})
                return False
            with _builds_guard:
                _orphans.pop(str(self.dir), None)  # a repository registered again under the key is not told about the one that was removed
            try:
                # The marker first: every writer that checks it (a build, a status read, a lease) sees the removal from its first step, not only
                # from the step ``rmtree`` happens to take it. (A failure after this leaves a folder with no marker, which the DELETE route and the
                # janitor remove as a leftover.)
                with contextlib.suppress(OSError, StoreError):  # the connector this removal belongs to, for a registration that meets a leftover of it
                    named = read_json_object(self.dir / "repo.json").get("connectorId") if self.exists() else None  # from the marker: no database is opened
                    if named:
                        (self.dir / ".removing").write_text(json.dumps({"connectorId": named}), "utf-8")
                with contextlib.suppress(FileNotFoundError):
                    (self.dir / "repo.json").unlink()
                for attempt in range(5):
                    try:
                        shutil.rmtree(self.dir)
                        break
                    except FileNotFoundError:
                        if not self.dir.exists():
                            break  # it was never there, or went while it was being removed
                        time.sleep(0.05)  # something in it went first: remove what is left
                    except OSError as exc:
                        # a read that was open when the database went can still write its log files into the folder as it is removed: remove again
                        if exc.errno != errno.ENOTEMPTY or attempt == 4:
                            raise
                        time.sleep(0.05)
                else:
                    shutil.rmtree(self.dir)  # still there after the retries: raise what stops it
                # Tried once: the caller can hold its user's registration lock, and every user of the volume shares this one.
                with contextlib.suppress(OSError, StoreError, sqlite3.Error), _store_lock(self.dir.parents[2], 0):
                    budget.forget_repo(self.dir.parents[2], str(self.dir.relative_to(self.dir.parents[2])), _physical_of)
            except FileNotFoundError:
                return True
            except OSError as exc:
                _warn("local_repo.remove_failed", level=logging.ERROR, repo_key=self.key)
                raise StoreError("remove_failed") from exc
            return True

    def forget_removed(self) -> None:
        """The accounting ``destroy`` leaves when the store lock was busy, or the folder already gone. The folder is looked at again under that
        lock, which every writer of the summary holds: a repository registered since is not forgotten, but counted by its own database."""
        base = self.dir.parents[2]
        with contextlib.suppress(OSError, ValueError, StoreError, sqlite3.Error), _store_lock(base):  # ValueError: a count that is not a number
            name, manifest = str(self.dir.relative_to(base)), self.dir / "manifest.db"
            if not _is_gone(self.dir):
                if not _is_gone(manifest):
                    budget.set_repo_bytes(base, name, _physical_of(manifest), _physical_of)
                    return
            else:
                with _builds_guard:
                    _orphans.pop(str(self.dir), None)
            budget.forget_repo(base, name, _physical_of)


JANITOR_CURSOR = ".janitor.json"
JANITOR_MIN_SLICE_SECONDS = 2.0  # a run always has this long, so a slow disk still moves the cursor
JANITOR_SLICE_REPOSITORIES = 50  # a run is sized to about this many repositories at the measured cost of one
JANITOR_BUDGET_SECONDS = float(os.environ.get("PIPESHUB_LOCAL_REPO_JANITOR_SECONDS") or 0)  # 0: derived from the measured cost per repository


SKELETON_GRACE_SECONDS = 600.0  # a folder with no repo.json is a registration in progress for this long, then a leftover


def _remove_skeletons(root: Path) -> int:
    """Remove the folders of repositories that have no ``repo.json`` and have not been touched for ``SKELETON_GRACE_SECONDS``: what a write racing a
    removal leaves behind (a lock file, an empty ``generations``). A repository being registered has a ``repo.json`` within moments, and one that is
    written to is touched, so neither is taken.

    Not while the store is being migrated (``.migrating``), and never a hidden folder (``.<org>.moving`` is a copy in progress). Each folder is looked
    at again under its own repository lock before it goes: a registration that finished, or began, since the first look is left alone."""
    if (root / ".migrating").exists():
        return 0
    removed = 0
    cutoff = time.time() - SKELETON_GRACE_SECONDS

    def newest(d: Path) -> float:
        return max([d.stat().st_mtime, *(p.stat().st_mtime for p in d.rglob("*"))])

    try:
        orgs = _org_dirs(root)
    except OSError:
        return 0
    for org in orgs:
        for user in _org_dirs(org):
            for d in sorted(user.iterdir()):
                try:
                    if d.name.startswith(".") or not d.is_dir() or d.is_symlink() or (d / "repo.json").exists() or newest(d) >= cutoff:
                        continue
                    with _RepoLock(str(d), d):  # the lock a registration holds while it writes: its folder is not taken from under it
                        if (d / "repo.json").exists() or newest(d) >= cutoff:
                            continue
                        shutil.rmtree(d)
                        removed += 1
                except (OSError, StoreError):
                    continue  # gone, in use or busy: the next run decides
    return removed


def janitor_all(base: Path | None = None, max_seconds: float | None = None, *, revalidate: bool = False) -> dict[str, int]:
    """Run the janitor over the repositories of the store, a slice at a time.

    A run starts after the repository the last one stopped at (a cursor in the store folder), so repositories past a run's time are reached by
    the next run and none is starved. The time of a run is ``max_seconds``, else derived from the measured cost of one repository (an average kept
    beside the cursor) for about ``JANITOR_SLICE_REPOSITORIES`` of them, never less than ``JANITOR_MIN_SLICE_SECONDS``. ``stopped`` is 1 when
    repositories are left for the next run. With ``revalidate`` (at start) the store's summary of what each repository holds is rebuilt from the
    repositories first: a crash between a batch and the summary write leaves it stale."""
    total = {"repositories": 0, "builds": 0, "objects": 0, "generations": 0, "temporary": 0, "stopped": 0}
    root = base or store_base()
    if revalidate:
        try:
            with _store_lock(root):
                budget.rebuild_summary(root, _physical_of)
        except (OSError, ValueError, sqlite3.Error, StoreError):
            total["unvalidated"] = 1  # the store lock was busy (or the summary could not be written): the caller asks for the revalidation again on its next pass
            _warn("local_repo.revalidation_not_run")
    try:
        cursor = json.loads((root / JANITOR_CURSOR).read_text("utf-8"))
        after, cost = str(cursor.get("after") or ""), float(cursor.get("cost") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        after, cost = "", 0.0
    seconds = max_seconds if max_seconds is not None else (JANITOR_BUDGET_SECONDS or max(JANITOR_MIN_SLICE_SECONDS, JANITOR_SLICE_REPOSITORIES * cost))
    _remove_skeletons(root)
    markers = sorted(root.glob("*/*/*/repo.json"))
    names = [str(m.parent.relative_to(root)) for m in markers]
    start = next((i for i, n in enumerate(names) if n > after), 0)  # past the cursor; wrapped to the first when the cursor is at the end
    order = markers[start:] + markers[:start]
    limit = _monotonic() + seconds
    last = after
    for marker in order:
        if _monotonic() > limit:
            total["stopped"] = 1
            break
        time.sleep(0)  # yield: a commit or a push on another repository is not held up for the whole slice
        began = _monotonic()
        try:
            key = read_json_object(marker).get("repoKey")  # a repo.json that is not an object is skipped like an unreadable one
            repo = Repo(marker.parent.parent.parent.name, marker.parent.parent.name, key, base=root)
            if repo.dir != marker.parent:
                continue
            done = repo.janitor()
        except (OSError, ValueError, StoreError, TypeError, sqlite3.Error):  # one damaged repository does not end the pass: the next one is visited
            _warn("local_repo.janitor_skipped")
            continue
        finally:
            last = str(marker.parent.relative_to(root))
            cost = cost * 0.8 + (_monotonic() - began) * 0.2 if cost else (_monotonic() - began)  # a running average of the cost of one repository
        total["repositories"] += 1
        for k, v in done.items():
            total[k] += v
    if not total["stopped"]:
        last = ""  # the whole store was visited: the next run starts at the beginning
    with contextlib.suppress(OSError):
        tmp = root / f".{JANITOR_CURSOR}.tmp"
        tmp.write_text(json.dumps({"after": last, "cost": cost}), "utf-8")
        os.replace(tmp, root / JANITOR_CURSOR)
    return total
