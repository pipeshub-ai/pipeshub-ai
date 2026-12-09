"""Server-side mirror of a repository a client pushes (standard library only).

Layout: ``<base>/<org>/<user>/<sha256(repoKey)[:32]>/{generations/gNNNNNN/, current, readers/, staging/, repo.json, files.json}``. A generation is
a complete, immutable tree of the committed files; ``current`` names the one the Local Repository connector walks. An upload (and a deletion) is
staged, and ``commit()`` builds the next generation beside the current one and switches ``current`` to it with one atomic rename, so a sync
(which reads one generation from start to end) sees the old tree or the new one and never a mix, and a commit that fails leaves the old one; the two JSON files (repo identity and generation; path -> sha256/size) live beside it
so the walk never sees them. Org and user come from the caller's token, never from the request; the client names a repository
only by an opaque key, so it cannot choose a path on the server.
"""
from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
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
from typing import TYPE_CHECKING, Any

from app.config import file_types
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import budget, code_rule
from app.connectors.sources.local_repo.manifest_db import (
    COMMITTED,
    MISSING,
    STAGED,
    ManifestDB,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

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


def _held(size: int, blocks: int) -> int:
    """What a row holds on disk: its recorded blocks, or the whole blocks of its size for a row that did not record them."""
    return max(blocks, budget.physical(size))


def _physical_of(db_file: Path) -> int:
    """One repository's physical bytes, from its database (the summary's rebuild reads these)."""
    with ManifestDB(db_file).read() as conn:
        return int(ManifestDB.get_meta(conn, "physical_bytes", "0") or 0)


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
    except (OSError, ValueError) as exc:
        logger.error("local repo: cannot read %s: %s", path, exc)
        raise StoreError("state_unreadable") from exc
    if not isinstance(data, dict):
        logger.error("local repo: %s does not hold an object", path)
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
def _user_flock(user_dir: Path, *, create: bool = True) -> Iterator[None]:
    """The user's quota lock: an ``flock`` on a file in the user's folder (see ``Repo._user_file_lock``)."""
    if create:
        user_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(user_dir / ".quota.lock", os.O_RDWR | os.O_CREAT, 0o600)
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


def remove_user_dir(org_id: str, user_id: str, base: Path | None = None) -> bool:
    """Delete everything a user pushed in an org, once their connectors are deleted. True when something was there.

    The user's quota lock is held while the folder goes (the lock file is in it): a batch of another process that is in the middle of a push finishes
    first, and one that waits for the lock finds the folder gone and is refused, instead of two processes holding a lock each."""
    user_dir = (base or store_base()) / _segment(org_id) / _segment(user_id)
    if not user_dir.is_dir():
        return False
    with _user_flock(user_dir, create=False):
        shutil.rmtree(user_dir)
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


_flock_state: dict[str, list[Any]] = {}  # per repository directory: [depth, fd]; changed only by the thread that holds the thread lock
LOCK_WAIT_SECONDS = float(os.environ.get("PIPESHUB_LOCAL_REPO_LOCK_WAIT_SECONDS") or 60)


class _RepoLock:
    """A repository's lock: the thread lock of this process (reentrant) and, outermost, an ``flock`` on a file in its directory, so a second process on
    the same volume waits for the first and gives up cleanly (``StoreError('repository_busy')``) after ``LOCK_WAIT_SECONDS`` instead of racing it."""

    def __init__(self, key: str, directory: Path) -> None:
        self.key, self.directory, self.thread = key, directory, _lock_for(key)

    def __enter__(self) -> _RepoLock:
        self.thread.acquire()
        try:
            state = _flock_state.setdefault(self.key, [0, None])
            if state[0] == 0:
                state[1] = self._take()
            state[0] += 1
        except BaseException:
            self.thread.release()
            raise
        return self

    def _take(self) -> int | None:
        if not self.directory.is_dir():
            return None  # nothing to protect yet: the first write makes the directory under the thread lock
        fd = os.open(self.directory / ".repo.lock", os.O_RDWR | os.O_CREAT, 0o600)
        deadline = _monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if _monotonic() > deadline:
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
def _store_lock(base: Path) -> Iterator[None]:
    """The store-wide lock for a short section; a wait that runs out is ``repository_busy`` (a 503 the client retries), not an exception of the OS."""
    try:
        with budget.store_lock(base, LOCK_WAIT_SECONDS):
            yield
    except BlockingIOError:
        raise StoreError("repository_busy") from None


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
            logger.warning("local repo: the store's byte summary could not be updated after a batch; it is rebuilt from the repositories", exc_info=True)
            with contextlib.suppress(OSError):
                (self.base / budget.SUMMARY).unlink(missing_ok=True)


class _Build:
    """The background build of one repository in this process: a thread, a flag for its end, and the error that ended it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.error: BaseException | None = None
        self.thread: threading.Thread | None = None
        self.guard = threading.Lock()
        self.finished = False  # the build has published (or failed): a callback added now would never be called
        self.incarnation: str | None = None  # which repository this run builds (a repository deleted and registered again is another one)
        self.on_published: list[tuple[int, Callable[[], None]]] = []  # (the epoch it waits for, the call)


_builds: dict[str, _Build] = {}
_builds_guard = threading.Lock()
# The calls of a commit whose build failed, per repository: the build that replaces it (the next commit, or a status read that restarts a queued one)
# takes them over, so a push that is published late is still handed to the connector.
_orphans: dict[str, list[tuple[int, Callable[[], None]]]] = {}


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

    # ------------------------------------------------------------ state
    def exists(self) -> bool:
        return (self.dir / "repo.json").is_file()

    def meta(self) -> dict[str, Any]:
        return read_json_object(self.dir / "repo.json")

    # ------------------------------------------------------------ the manifest database
    def _db(self, *, create: bool = False) -> ManifestDB | None:
        """The repository's manifest database, after any ``files.json`` of an older release has been taken in (see ``_take_in_legacy``).

        None when the repository has neither (a read of a repository that was never written); ``create`` makes it."""
        with self._lock:
            legacy = self.dir / "files.json"
            db = ManifestDB(self.dir / "manifest.db")
            if legacy.is_file():
                self._take_in_legacy(db, legacy)
            elif not db.exists():
                if not create:
                    return None
                self.dir.mkdir(parents=True, exist_ok=True)
                with db.tx() as conn:
                    ManifestDB.set_meta(conn, "incarnation", uuid.uuid4().hex)
                self._write_json("files.json", json.loads(TOMBSTONE))  # see below
            else:
                # The release before the database treats a missing ``files.json`` as an empty repository and its next commit would publish nothing. A
                # repository made on this release has the tombstone from the start, so a rollback is refused until ``export_for_downgrade``.
                self._write_json("files.json", json.loads(TOMBSTONE))
            return db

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
            logger.error("local repo: cannot read %s: %s", self.dir / "files.json", exc)
            raise StoreError("state_unreadable") from exc
        if not isinstance(data, dict):
            logger.error("local repo: %s does not hold an object", self.dir / "files.json")
            raise StoreError("state_unreadable")
        tree = self.current_tree()
        rows: list[tuple[str, str, int, int, int]] = []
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
        self._make_durable(written)
        with db.tx() as conn:
            conn.execute("DELETE FROM files")
            conn.executemany("INSERT INTO files (path, sha, size, blocks, state) VALUES (?, ?, ?, ?, ?)", rows)
            ManifestDB.set_meta(conn, "file_count", len(rows))
            ManifestDB.set_meta(conn, "total_bytes", sum(r[2] for r in rows))
            ManifestDB.set_meta(conn, "physical_bytes", sum(_held(r[2], r[3]) for r in rows))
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
        first = self.generations / "g000000"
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
                shutil.rmtree(old)
            except OSError as exc:
                logger.warning("local repo: could not remove the old generation %s: %s", old, exc)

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

    def save_meta(self, **updates: Any) -> dict[str, Any]:  # noqa: ANN401
        with self._lock:
            self._ensure_generation()
            meta = {**{"repoKey": self.key, "generation": 0, "committedAt": 0}, **self.meta(), **updates}
            self._write_json("repo.json", meta)
            return meta

    def update_meta(self, **updates: Any) -> bool:  # noqa: ANN401
        """``save_meta`` for a repository that still exists: False, and nothing written, when it was removed. A sync that ends after its repository was
        removed must not make it again (``save_meta`` starts a new repository)."""
        with self._lock:
            if not self.exists():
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
        self.wait_commit(status["epoch"])
        return self.meta()

    # ------------------------------------------------------------ asynchronous commit
    def commit_status(self) -> dict[str, Any]:
        """``{state, epoch, committedEpoch, reason, heartbeatAt, progress}`` of the repository's commits; a build that was cut off (the process
        restarted) is started again here, from the rows it had not finished."""
        db = self._db()
        if db is None:
            return {"state": "idle", "epoch": 0, "committedEpoch": 0, "reason": None, "heartbeatAt": None, "progress": {"done": 0, "total": 0}}
        with db.read() as conn:
            get = lambda k, d="0": ManifestDB.get_meta(conn, k, d)  # noqa: E731
            out = {"state": get("commit_state", "idle"), "epoch": int(get("commit_epoch")), "committedEpoch": int(get("committed_epoch")),
                   "reason": get("commit_reason", "") or None, "heartbeatAt": int(get("commit_heartbeat")) or None,
                   "progress": {"done": int(get("commit_done")), "total": int(get("commit_total"))}}
        if out["epoch"] > out["committedEpoch"] and out["state"] in ("queued", "building") and not self._build_alive():
            self._start_build()  # resumable: a process that died mid-build left the delta in the database
        return out

    def _build_alive(self) -> bool:
        with _builds_guard:
            run = _builds.get(str(self.dir))
            return run is not None and not run.done.is_set()

    def _start_build(self) -> _Build:
        with _builds_guard:
            run = _builds.get(str(self.dir))
            if run is not None and not run.done.is_set():
                return run
            run = _Build()
            with contextlib.suppress(Exception):  # the worker's own open reports a database that cannot be read
                run.incarnation = self._incarnation(self._db())
            _builds[str(self.dir)] = run
            run.on_published = _orphans.pop(str(self.dir), [])
            # The worker runs in a copy of the caller's context, so the fields bound to the request that asked for the commit are on its log lines.
            run.thread = threading.Thread(target=contextvars.copy_context().run, args=(self._run_builds, run), name=f"local-repo-commit-{self.key[:8]}", daemon=True)
            try:
                run.thread.start()
            except BaseException:
                # No thread (the process is out of them): the run must not stay listed as alive, or no later status read or janitor pass would
                # start another. The queued epoch is in the database and is retried.
                run.finished = True
                run.done.set()
                if _builds.get(str(self.dir)) is run:
                    del _builds[str(self.dir)]
                raise
            return run

    def _attach(self, epoch: int, on_published: Callable[[], None] | None) -> None:
        """Make sure a worker will build ``epoch`` and, with ``on_published``, that the call is made once it is published. A worker that has decided
        to end (``finished``) is waited for and a new one started: the worker's last look at the queue and its retirement are one step under
        ``run.guard``, so every epoch queued before that step is built by it and every one after finds it finished."""
        while True:
            run = self._start_build()
            with run.guard:
                with contextlib.suppress(Exception):
                    if run.incarnation is not None and run.incarnation != self._incarnation(self._db()):
                        run.finished = True  # a worker of the repository that was removed: it ends with its own failure, and this epoch gets a worker of its own
                if not run.finished:
                    if on_published is not None:
                        run.on_published.append((epoch, on_published))
                    return
            run.done.wait()

    def request_commit(self, on_published: Callable[[], None] | None = None) -> dict[str, Any]:
        """Ask for what is staged to be published, and return at once with the epoch to wait for.

        A commit gets the next epoch when rows changed since the build that is running took its snapshot (``change_seq`` beyond the snapshot's),
        else it joins the build that is running; on an idle repository it always asks for a new generation. The build runs in the background
        (``_run_builds``) and is resumable: its state is in the database. ``on_published`` is called, from the build's thread, when that build has
        published what it was asked for (a caller that waited and saw it published has nothing to wait for; one that did not is told then)."""
        with self._lock:
            db = self._db(create=True)
            self._ensure_generation()
            with db.tx() as conn:
                get = lambda k, d="0": int(ManifestDB.get_meta(conn, k, d) or d)  # noqa: E731
                requested, done = get("commit_epoch"), get("committed_epoch")
                epoch = requested if requested > done and get("change_seq") <= get("snapshot_seq", "-1") else requested + 1
                ManifestDB.set_meta(conn, "commit_epoch", epoch)
                if ManifestDB.get_meta(conn, "commit_state") in (None, "idle", "failed"):
                    ManifestDB.set_meta(conn, "commit_state", "queued")
                    ManifestDB.set_meta(conn, "commit_reason", "")
        self._attach(epoch, on_published)
        out = self.commit_status()
        out["requestedEpoch"] = epoch  # the one this call asked for: another commit may have queued a later one by now, and this call waits for its own
        return out

    def wait_commit(self, epoch: int, timeout: float | None = None) -> bool:
        """Wait until ``epoch`` is published; True when it is. A build that failed raises the error that stopped it."""
        with _builds_guard:
            run = _builds.get(str(self.dir))
        if run is not None:
            run.done.wait(timeout)
        status = self.commit_status()
        if status["committedEpoch"] >= epoch:
            return True
        if run is not None and run.done.is_set() and run.error is not None:
            raise run.error
        if timeout is None and status["state"] == "failed":
            raise StoreError(status["reason"] or "commit_failed")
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
            return int(ManifestDB.get_meta(conn, "commit_epoch", "0") or 0) > int(ManifestDB.get_meta(conn, "committed_epoch", "0") or 0)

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
                self._call_published(run, requested)  # an epoch that is published is told at once, whatever a later one does
        except BaseException as exc:  # the failure is recorded and raised to whoever waits; the thread must not die silently
            run.error = exc
            log_failure(logger, "local_repo.commit_failed", exc, repo_key=self.key)
            try:
                with self._lock:
                    failed_db = self._db()
                    if failed_db is None or self._incarnation(failed_db) != run.incarnation:
                        failed_db = None  # the repository at this path is another one by now: its state is not this worker's to write
                    if failed_db is not None:
                        with failed_db.tx() as conn:
                            ManifestDB.set_meta(conn, "commit_state", "failed")
                            ManifestDB.set_meta(conn, "commit_reason", exc.reason if isinstance(exc, StoreError) else type(exc).__name__)
            except Exception:  # the failure cannot be written either (the disk is full): the epoch stays requested and unbuilt, so it is retried
                logger.warning("local repo: the failure of a commit of %s could not be recorded; it is retried", self.key, exc_info=True)
            if not isinstance(exc, Exception):
                raise  # an interrupt or an exit of the process ends the thread; it is not swallowed here (the run is still ended below)
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            with run.guard:
                run.finished = True
                leftover, run.on_published = run.on_published, []
            run.done.set()
            self._settle(leftover, run.error)

    @staticmethod
    def _call(callbacks: list[Callable[[], None]]) -> None:
        for callback in callbacks:
            try:
                callback()
            except Exception:  # a callback must not end the build thread
                logger.warning("local repo: a commit callback failed", exc_info=True)

    def _call_published(self, run: _Build, published: int) -> None:
        with run.guard:
            ready = [cb for epoch, cb in run.on_published if epoch <= published]
            run.on_published = [(epoch, cb) for epoch, cb in run.on_published if epoch > published]
        self._call(ready)

    def _settle(self, leftover: list[tuple[int, Callable[[], None]]], error: BaseException | None) -> None:
        """What a worker that is ending still owes: the calls of epochs already published, and the calls of an epoch queued while it was ending, which
        go to a worker of their own. The calls of an epoch whose build failed wait for the next build of the repository (a commit repeats it, or a status
        read restarts a queued one) and are made when that one publishes."""
        if not leftover:
            return
        try:
            db = self._db()
            committed = self._epochs(db)[1] if db is not None else 0
        except Exception:  # the database cannot be read: the calls wait for the next build of this repository
            logger.warning("local repo: the commit calls of %s could not be settled", self.key, exc_info=True)
            with _builds_guard:
                _orphans.setdefault(str(self.dir), []).extend(leftover)
            return
        self._call([cb for epoch, cb in leftover if epoch <= committed])
        if error is not None:
            waiting = [(epoch, cb) for epoch, cb in leftover if epoch > committed]
            removed = isinstance(error, FileNotFoundError) or getattr(error, "reason", None) == "repository_removed"
            if waiting and not removed:  # the calls of a repository that is gone are dropped with it
                with _builds_guard:
                    _orphans.setdefault(str(self.dir), []).extend(waiting)
        else:
            for epoch, cb in leftover:
                if epoch > committed:
                    try:
                        self._attach(epoch, cb)
                    except BaseException:
                        logger.warning("local repo: a worker for the commit of %s could not be started; the janitor or a status read starts it", self.key, exc_info=True)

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
            self._snapshot = snap
            try:
                new_name, built, lost = self._build_generation(db, self._progress(db))
            finally:
                self._snapshot = None
        # Decided from the rows this build read (the staged ones it placed, and the paths of its snapshot), not from rows read at another moment: a
        # push that lands while this runs is built by the next epoch, and is then a change against the generation this one publishes.
        changed = self._changes_code(db, current, built, self._built_paths)
        with self._lock:  # the switch, the rows and the objects change together; a push waits for this, not for the build
            if self._incarnation(db) != incarnation:
                # The repository was deleted (and perhaps registered again under the key) while this built: its generation went with the folder, and
                # the one now at this path is another repository's.
                raise StoreError("repository_removed")
            meta = self.meta()
            if changed and meta.get("pendingCodeChange") != new_name:
                self.save_meta(pendingCodeChange=new_name)
            self._point_at(new_name)
            updates: dict[str, Any] = {"generation": int(meta.get("generation", 0)) + 1, "committedAt": int(time.time() * 1000)}
            if changed or carried:
                updates["codeChangedAt"] = updates["committedAt"]  # the code graph owes a build after this commit
            updates["pendingCodeChange"] = False
            self.save_meta(**updates)
            self._mark_committed(db, built, lost)
            with db.tx() as conn:
                ManifestDB.set_meta(conn, "committed_epoch", epoch)
                ManifestDB.set_meta(conn, "dir_count", getattr(self, "_built_dirs", 0))
                ManifestDB.set_meta(conn, "pending_upload_bytes", 0)
                requested = int(ManifestDB.get_meta(conn, "commit_epoch", "0"))
                ManifestDB.set_meta(conn, "commit_state", "queued" if requested > epoch else "idle")
            self._retire_old_generations(new_name)

    @staticmethod
    def _progress(db: ManifestDB) -> Any:  # noqa: ANN401
        last = [0.0]

        def report(done: int) -> None:
            now = _monotonic()
            if done % 2000 and now - last[0] < 10:
                return
            last[0] = now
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
        self.generations.mkdir(parents=True, exist_ok=True)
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
        try:
            snapshot = getattr(self, "_snapshot", None)
            with (contextlib.nullcontext(snapshot) if snapshot is not None else db.read()) as conn:
                made_dirs: set[str] = set()
                for n, (path, sha, state) in enumerate(conn.execute("SELECT path, sha, state FROM files ORDER BY path")):
                    if progress is not None:
                        progress(n)
                    if state == MISSING:
                        continue  # the diff asks for it again: it is not placed, so it is not in the published set (a removal is seen from the tree)
                    dest = f"{build_root}/{path}"
                    folder = dest.rpartition("/")[0]
                    if folder not in made_dirs:
                        os.makedirs(folder, exist_ok=True)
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

    def _mark_committed(self, db: ManifestDB, built: list[tuple[str, str]], lost: list[str]) -> None:
        """Rows become committed only now, after their link was made and the generation switched, and only if the row is still the one that was
        built (compare-and-set on path, sha and state); then the staged objects that no staged row names are removed. Under the repository lock,
        so an upload that is writing an object and its row cannot lose the object to this cleanup."""
        with self._lock:
            with db.tx() as conn:
                conn.executemany("UPDATE files SET state = ? WHERE path = ? AND sha = ? AND state = ?", [(COMMITTED, p, sha, STAGED) for p, sha in built])
                conn.executemany("UPDATE files SET state = ? WHERE path = ? AND state = ?", [(MISSING, p, COMMITTED) for p in lost])
                referenced = {sha for (sha,) in conn.execute("SELECT DISTINCT sha FROM files WHERE state = ?", (STAGED,))}
            self._remove_objects(keep=referenced)

    def _remove_objects(self, *, keep: set[str]) -> int:
        """Remove staged objects no staged row names; returns how many. Best effort: nothing depends on it, and a leftover is removed by the next
        commit or by the janitor."""
        removed = 0
        if not self.objects.is_dir():
            return removed
        for shard in self.objects.iterdir():
            for obj in shard.iterdir():
                if obj.name not in keep:
                    try:
                        obj.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("local repo: could not remove the unreferenced object %s", obj, exc_info=True)  # the next commit or the janitor tries again
                        continue
                    removed += 1
            with contextlib.suppress(OSError):
                shard.rmdir()
        return removed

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
            finally:
                if fd is not None:
                    os.close(fd)
        if self._commit_pending():
            return out  # the lock is let go between stages, and a commit that arrived is not made to wait for the slow ones
        with self._lock:
            fd = self._take_build_lock()
            try:
                if fd is not None:
                    db = self._db()
                    with db.read() as conn:
                        referenced = {sha for (sha,) in conn.execute("SELECT DISTINCT sha FROM files WHERE state = ?", (STAGED,))}
                    out["objects"] = self._remove_objects(keep=referenced)
            finally:
                if fd is not None:
                    os.close(fd)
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
            except (TypeError, ValueError, IndexError, OSError, sqlite3.Error, StoreError) as exc:
                if d == self.dir:
                    raise StoreError("state_unreadable") from exc
                logger.warning("local repo: %s cannot be read and is not counted in its user's quota", d, exc_info=True)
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
        """Remove the staged objects of removed rows when no staged row still names them (after the rows were committed to the database).

        Not while a build runs: its snapshot may still name them, and the cleanup that follows its switch removes whatever no row names then."""
        if not shas or self._build_running():
            return
        with db.read() as conn:
            for sha in set(shas):
                if not ManifestDB.sha_in_use(conn, sha):
                    self._object(sha).unlink(missing_ok=True)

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
            started = _perf()
            db = self._db()
            if db is None:
                db = self._db(create=True)
            out.deleted_processed = len(deleted)
            with db.tx() as conn:
                pending_before = len(out.upload)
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
                sizes: dict[str, int] = {}
                for f in files:  # keyed by the path as the diff judged it (normalized), not as it was spelled in the request
                    if isinstance(f.get("size"), int):
                        with contextlib.suppress(StoreError):
                            sizes[clean_path(f.get("path"))] = int(f["size"])
                asked = sum(sizes.get(p, 0) for p in out.upload[pending_before:])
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
            logger.warning("local repo: the store's byte summary could not be updated after a diff; it is rebuilt from the repositories", exc_info=True)
            with contextlib.suppress(OSError):
                (base / budget.SUMMARY).unlink(missing_ok=True)

    @staticmethod
    def _drop_row(conn: sqlite3.Connection, path: str, doomed: list[str]) -> bool:
        row = ManifestDB.row(conn, path)
        if row is None:
            return False
        conn.execute("DELETE FROM files WHERE path = ?", (path,))
        ManifestDB.bump(conn, -1, -row[1])
        ManifestDB.bump_seq(conn)
        ManifestDB.add_physical(conn, -_held(row[1], row[2]))
        if row[3] == STAGED:
            doomed.append(row[0])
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
            if cur and cur[0] == sha and ((cur[3] == STAGED and self._object(sha).is_file()) or (cur[3] == COMMITTED and (tree / path).is_file())):
                out.unchanged += 1
                continue
            if not cur:
                if room <= 0:
                    out.rejected.append({"path": path, "reason": "too_many_files"})
                    continue
                room -= 1
            out.upload.append(path)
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
            db = self._db(create=True)
            self.objects.mkdir(parents=True, exist_ok=True)
            user_total = self.user_bytes()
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
                held_before = int(ManifestDB.get_meta(conn, "physical_bytes", "0") or 0)
                held = held_before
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
                            reason = ("too_large" if len(data) > self.file_limit(path)
                                      else "hash_mismatch" if hashlib.sha256(data).hexdigest() != entry.get("sha256")
                                      else "too_many_files" if old is None and count >= lim["maxFiles"]
                                      else "too_large" if total - old_size + len(data) > lim["maxTotalBytes"]
                                      else "user_quota" if user_total - old_size + len(data) > lim["maxUserBytes"] else "")
                    if reason:
                        rejected.append({"path": path, "reason": reason})
                        continue
                    if ManifestDB.has_below(conn, path):
                        rejected.append({"path": path, "reason": "invalid_path"})  # a directory with files in it; the client sends those deletions first
                        continue
                    sha = hashlib.sha256(data).hexdigest()
                    # A replacement writes a new object and the old one stays until the janitor reclaims it, so it is credited with the old bytes only
                    # when it needs no new object: the same content again, or content whose object is already held.
                    # Storing bytes whose object is held writes nothing; anything else writes a new object, and what it replaces stays on the disk until
                    # it is reclaimed: so the old row's size is not room (it counts in the quotas, not here).
                    growth = 0 if self._reusable_object(sha, len(data)) else budget.physical(len(data))
                    if growth > 0 and growth > room:
                        rejected.append({"path": path, "reason": "insufficient_space"})  # the volume cannot take it without eating into the reserve
                        continue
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
                            conn.execute("DELETE FROM files WHERE path = ?", (anc,))
                            count -= 1
                            total -= gone[1]
                            user_total -= gone[1]
                            held -= _held(gone[1], gone[2])  # the quotas follow the rows; ``room`` does not: the bytes of the file are still on the disk
                    conn.execute("INSERT INTO files (path, sha, size, blocks, state) VALUES (?, ?, ?, ?, ?) "
                                 "ON CONFLICT(path) DO UPDATE SET sha = excluded.sha, size = excluded.size, blocks = excluded.blocks, state = excluded.state",
                                 (path, sha, len(data), blocks, STAGED))
                    if old is None:
                        count += 1
                    total += len(data) - old_size
                    user_total += len(data) - old_size
                    new_held = max(blocks, budget.physical(len(data)))
                    held += new_held - (_held(old[1], old[2]) if old else 0)
                    room -= growth
                    stored_bytes += len(data)
                    stored.append(path)
                ManifestDB.set_meta(conn, "file_count", count)
                ManifestDB.set_meta(conn, "total_bytes", total)
                ManifestDB.set_meta(conn, "physical_bytes", max(held, 0))
                pending = int(ManifestDB.get_meta(conn, "pending_upload_bytes", "0") or 0)
                ManifestDB.set_meta(conn, "pending_upload_bytes", max(pending - stored_bytes, 0))
                ManifestDB.set_meta(conn, "ingest_bytes", int(ManifestDB.get_meta(conn, "ingest_bytes", "0") or 0) + stored_bytes)
                ManifestDB.set_meta(conn, "ingest_seconds", float(ManifestDB.get_meta(conn, "ingest_seconds", "0") or 0) + (_perf() - started))
                if stored:
                    ManifestDB.bump_seq(conn)
                self._make_durable(written)  # the bytes are on disk before the rows that name them are committed
                res.held = max(held, 0)  # the summary takes it after the rows commit, in a short store-wide section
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
            if only_connector_id is not None and self.meta().get("connectorId") != only_connector_id:
                logger.info("local repo: %s now belongs to another connector; its files are left", self.dir)
                return False
            with _builds_guard:
                _orphans.pop(str(self.dir), None)  # a repository registered again under the key is not told about the one that was removed
            try:
                shutil.rmtree(self.dir)
                with contextlib.suppress(OSError, StoreError, sqlite3.Error), _store_lock(self.dir.parents[2]):
                    budget.forget_repo(self.dir.parents[2], str(self.dir.relative_to(self.dir.parents[2])), _physical_of)
            except FileNotFoundError:
                return True
            except OSError as exc:
                logger.error("local repo: could not remove %s: %s", self.dir, exc)
                raise StoreError("remove_failed") from exc
            return True


JANITOR_CURSOR = ".janitor.json"
JANITOR_MIN_SLICE_SECONDS = 2.0  # a run always has this long, so a slow disk still moves the cursor
JANITOR_SLICE_REPOSITORIES = 50  # a run is sized to about this many repositories at the measured cost of one
JANITOR_BUDGET_SECONDS = float(os.environ.get("PIPESHUB_LOCAL_REPO_JANITOR_SECONDS") or 0)  # 0: derived from the measured cost per repository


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
        with contextlib.suppress(OSError, ValueError, sqlite3.Error, StoreError), _store_lock(root):
            budget.rebuild_summary(root, _physical_of)
    try:
        cursor = json.loads((root / JANITOR_CURSOR).read_text("utf-8"))
        after, cost = str(cursor.get("after") or ""), float(cursor.get("cost") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        after, cost = "", 0.0
    seconds = max_seconds if max_seconds is not None else (JANITOR_BUDGET_SECONDS or max(JANITOR_MIN_SLICE_SECONDS, JANITOR_SLICE_REPOSITORIES * cost))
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
            logger.warning("local repo: janitor skipped %s", marker.parent, exc_info=True)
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
