"""Who the cached source code belongs to: the cache is readable only by the account that fetched it.

The bytes in a connector's cache (listings, ``content.git``, ``history.git``) were fetched with one account's access. The
cache is therefore tied to **the authenticated account and the connector's auth configuration**, never to the token's value:
an OAuth refresh changes the token and must keep the cache, while a different account (another user's PAT, a re-authorised
app) must not read what the first one was allowed to see.

The state is one file beside the repositories, ``.access``: a stamp and whether the cache is ``settled`` for it. Nothing else
is remembered (no list of repositories), so there is no list to go stale.

- ``CacheAccess.check(stamp)``: settled for this stamp, everything stays. Otherwise (another stamp, an unsettled state of any
  stamp, a file that cannot be read) every repository that no live process uses is dropped. When none was in use the state is
  written settled; when some were, it is written unsettled and the in-use names are returned, and the caller must not read or
  fetch into those. The next check by anybody drops them once they are free. A repository that cannot be deleted in place
  is moved aside into ``<cache>/.trash`` (or beside where it was) and counts as dropped; if that fails too it stays and is
  busy.
  The new state is written ``<stamp> unsettled`` **before** the scan and ``settled`` only after it found nothing in use, so a
  process that claims a repository while the scan runs reads an unsettled state (not its own settled one) and asks for a
  check of its own. Two checks of one connector never run together: a check that finds another one running returns
  ``contended`` (nothing is used this time, the next call asks again).
- ``CacheAccess.owns(stamp)``: settled for exactly this stamp.
- ``Lease`` / ``CacheAccess.claim``: the in-use marker a caller holds while git works in one repository (claim, then ask).

The git cache directory belongs to one host: it is not shared between hosts. A claim written by another host is therefore not
expected; when one is found a warning names both hosts and the claim is never treated as stale while it is younger than
``FOREIGN_CLAIM_TTL_S`` (that host could still be alive; a claim does not beat, so nothing else can tell).
- ``CacheAccess.drop_repo`` drops one repository: the host answered 403 or 404 (the account cannot read it now) or 401 after a
  renewal (the credentials are dead). Nothing is removed from the graph by this, only the local copy.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    judge_dir,
    new_owner,
    owner_files,
    read_owner,
    reader_owner_file,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from app.connectors.core.base.content_cache.types import RepoKey

logger = logging.getLogger(__name__)

UNKNOWN = "?"  # an account that is nobody's: what a file that cannot be read says
STAMP_FILE = ".access"
SETTLED, UNSETTLED = "settled", "unsettled"
LOCK_FILE = ".access.lock"
CLAIM_LOCK = (".claim-", ".lock")  # around the repository's name
FOREIGN_CLAIM_TTL_S = 24 * 3600.0  # a claim of another host is taken as live for this long after it was written
FOREIGN_CLAIM_SKEW_S = 300.0  # a claim dated further ahead than this is from a wrong clock: stale, not live for ever
STATE_LEFTOVER_S = 600.0  # a half-written state file older than this is a crash's leftover
_WARNED_FOREIGN: set[str] = set()
_WARNED_STUCK: set[tuple[str, str]] = set()  # (connector directory, repository) named in a "cannot be removed" warning this run
_LEASES: dict[str, int] = {}  # repository directory -> leases held in this process
_LEASES_LOCK = threading.Lock()


def access_stamp(account: str, auth_config: str) -> str:
    """The identity of the access a cache was filled with. Never a token, so a refresh keeps it."""
    return hashlib.sha256(f"{account}\0{auth_config}".encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class AccessCheck:
    """What ``CacheAccess.check`` found. ``busy``: the directory names of the repositories a live process still uses, which
    are not dropped yet: the caller must not read or fetch into them (the REST path serves them this run). Truthy when settled."""

    settled: bool
    busy: frozenset[str] = field(default_factory=frozenset)
    contended: bool = False  # another check of this connector is running: nothing may be used this time

    def __bool__(self) -> bool:
        return self.settled


class Lease:
    """A claim on one repository's directory, held while git reads or fetches in it. It is the busy marker ``check`` honours (an
    owner file of this process in the repository directory), so a check of another account that runs meanwhile finds the
    repository in use: it neither drops nor settles with it. Process-wide count: the file goes with the last lease."""

    __slots__ = ("_path", "_released")

    def __init__(self, directory: Path) -> None:
        self._path = directory
        self._released = False

    @classmethod
    def claim(cls, directory: Path) -> Lease:
        key = str(directory)
        with _LEASES_LOCK:
            file = reader_owner_file(directory, os.getpid())
            if key not in _LEASES or not file.exists():  # also when somebody removed it under a held count
                with repo_lock(directory):  # a delete that runs now finishes first: this claim then lands in a fresh directory
                    _write_claim(file)
            _LEASES[key] = _LEASES.get(key, 0) + 1
        return cls(directory)

    def release(self) -> None:
        """Idempotent. A failure to remove the file leaves the repository busy for this process's life, never free by mistake."""
        if self._released:
            return
        self._released = True
        key = str(self._path)
        with _LEASES_LOCK:
            left = _LEASES.get(key, 0) - 1
            if left > 0:
                _LEASES[key] = left
                return
            _LEASES.pop(key, None)
            with contextlib.suppress(OSError):
                reader_owner_file(self._path, os.getpid()).unlink()


def claim_lock_file(repo: Path) -> Path:
    return repo.parent / f"{CLAIM_LOCK[0]}{repo.name}{CLAIM_LOCK[1]}"


@contextlib.contextmanager
def repo_lock(repo: Path) -> Iterator[None]:
    """The repository's claim lock (``<connector>/.claim-<repo>.lock``, ``flock``): taken for the moment a claim file is written
    and for the whole of "is it in use, then set it aside". Whoever holds it is never waiting for another lock, and the holds are
    short (a file write, a rename), so neither side can wait long or for ever."""
    repo.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(claim_lock_file(repo), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _check_lock(directory: Path) -> Iterator[bool]:
    """The connector's check lock (``flock``: between processes and between threads). Yields False when another check holds
    it. Never waits: a waiting check would hold a thread, and what it would find is what the running one decides."""
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def try_lock(path: Path) -> Iterator[bool]:
    """One of the lock files above, for a removal. Yields False when somebody holds it, or it cannot be asked. Never waits, and never
    creates the file: without one there is no holder."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as exc:
        yield isinstance(exc, FileNotFoundError)
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)  # gives the lock back


def _write_claim(path: Path) -> None:
    """The owner file, atomically, without an fsync: a claim only has to be seen by processes of this host while this one lives."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(asdict(new_owner()), out)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class CacheAccess:
    def __init__(self, cache: Path, watcher: HeartbeatWatcher | None = None) -> None:
        self.cache = cache
        self.watcher = watcher or HeartbeatWatcher()

    def _stamp_path(self, org_id: str, connector_id: str) -> Path:
        return layout.connector_dir(self.cache, org_id, connector_id) / STAMP_FILE

    def _read_state(self, org_id: str, connector_id: str) -> tuple[str | None, bool]:
        """``(stamp, settled)``. ``(None, False)``: no state was ever written. A file that is empty, not ASCII, torn or
        malformed is ``(UNKNOWN, False)``: an account nobody can name, never settled."""
        try:
            text = self._stamp_path(org_id, connector_id).read_text("ascii")
        except FileNotFoundError:
            return None, False
        except (OSError, ValueError):
            text = ""
        parts = text.split()
        if len(parts) == 2 and parts[1] in (SETTLED, UNSETTLED) and parts[0] != UNKNOWN:
            return parts[0], parts[1] == SETTLED
        logger.warning("content_cache.access_file_unreadable")
        return UNKNOWN, False

    def check(self, org_id: str, connector_id: str, stamp: str) -> AccessCheck:
        """Settles the connector's cache for ``stamp`` (see the module). Raises on a disk error: the caller must then not use the
        cache this run."""
        stored, settled = self._read_state(org_id, connector_id)
        if stored == stamp and settled:
            return AccessCheck(True)
        directory = layout.connector_dir(self.cache, org_id, connector_id)
        # The directory exists before the first repository does, so a later run of another account finds the state.
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _check_lock(directory) as running:
            if not running:
                return AccessCheck(False, contended=True)
            stored, settled = self._read_state(org_id, connector_id)
            state = self._stamp_path(org_id, connector_id)
            if stored == stamp and settled:
                return AccessCheck(True)
            if stored is None and not self._repos(directory):
                # Nothing stored and nothing fetched. Repositories without a state are of an account nobody can name.
                self._write(state, f"{stamp} {SETTLED}", "ascii")
                return AccessCheck(True)
            # Unsettled first: a claim that lands while the scan runs reads this, not its own settled state.
            self._write(state, f"{stamp} {UNSETTLED}", "ascii")
            self.clear_leftovers(directory)
            busy: set[str] = set()
            for repo in self._repos(directory):
                if not self._discard(repo):
                    busy.add(repo.name)
            if not busy:
                self._write(state, f"{stamp} {SETTLED}", "ascii")
            return AccessCheck(not busy, frozenset(busy))

    @staticmethod
    def _repos(directory: Path) -> list[Path]:
        return sorted(p for p in directory.iterdir() if p.is_dir() and not p.name.startswith("."))

    @staticmethod
    def clear_leftovers(directory: Path) -> None:
        """Removes the ``.access.*.tmp`` files a check that was killed between creating and renaming the state file left behind,
        once they are older than ``STATE_LEFTOVER_S`` (a younger one may belong to a check that is writing right now)."""
        with contextlib.suppress(OSError):
            for path in directory.glob(f"{STAMP_FILE}.*.tmp"):
                with contextlib.suppress(OSError):
                    if time.time() - path.stat().st_mtime > STATE_LEFTOVER_S:
                        path.unlink()

    def _discard(self, repo: Path) -> bool:
        """Removes a repository nobody uses. The question and the removal happen under the repository's claim lock, so a claim
        cannot land in between: it waits, and then finds the repository gone (it writes its claim into a fresh directory) or, when
        the repository was in use, kept. The bulk of the delete runs after the lock is given back: the repository is first renamed
        (atomic) into the trash, so a claim never waits for a big ``rmtree``. False when it is in use or cannot be removed."""
        with repo_lock(repo):
            if self._in_use(repo):
                return False
            aside = self._move_aside(repo)
            if aside is None:  # it cannot be renamed: removed in place, still under the lock
                shutil.rmtree(repo, ignore_errors=True)
                if not repo.exists():
                    return True
                warned = (str(repo.parent), repo.name)
                if warned not in _WARNED_STUCK:
                    _WARNED_STUCK.add(warned)
                    logger.warning("content_cache.access_repo_cannot_be_removed repo=%s", repo.name)
                return False
        shutil.rmtree(aside, ignore_errors=True)  # what stays (no permission) is emptied by the sweeper
        return True

    def _move_aside(self, repo: Path) -> Path | None:
        """Renames (atomic) the repository into ``<cache>/.trash/<random>``, or, when that is not allowed (a directory without write
        permission cannot change its parent), next to where it was as ``.trash.<random>``. It is then no repository of the connector;
        the sweeper removes what is left of it. None when neither rename works."""
        name = f"{secrets.token_hex(8)}"
        trash = self.cache / layout.TRASH_DIR
        with contextlib.suppress(OSError):
            trash.mkdir(mode=0o700, exist_ok=True)
            os.rename(repo, trash / name)
            return trash / name
        with contextlib.suppress(OSError):
            aside = repo.with_name(f"{layout.TRASH_DIR}.{name}")
            os.rename(repo, aside)
            return aside
        return None

    def claim(self, key: RepoKey) -> Lease:
        """Marks the repository in use by this process (see ``Lease``). Claim first, then ask ``owns`` or ``current``."""
        return Lease.claim(layout.repo_dir(self.cache, key))

    def current(self, org_id: str, connector_id: str, stamp: str) -> bool:
        """The stored stamp is this one, settled or not. A check of this account that found another account's repository in
        use leaves the stamp unsettled next to that copy; ``owns`` asks for the settled state."""
        stored, _settled = self._read_state(org_id, connector_id)
        return stored == stamp

    @staticmethod
    def start_run() -> None:
        """A new sync run: a repository that still cannot be removed is named again."""
        _WARNED_STUCK.clear()

    def owns(self, org_id: str, connector_id: str, stamp: str) -> bool:
        """True when the state is settled and the stamp is this one. False for anything else, a file that cannot be read included."""
        stored, settled = self._read_state(org_id, connector_id)
        return settled and stored == stamp

    @staticmethod
    def _write(path: Path, text: str, encoding: str) -> None:
        """Atomic: a temp file of its own (no two writers, in this process or another, share a name), then a replace."""
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding=encoding) as out:
                out.write(text)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def drop_repo(self, key: RepoKey) -> bool:
        """The local copy of one repository goes (it is not in use by another process). True when it is gone."""
        directory = layout.repo_dir(self.cache, key)
        if not directory.exists():
            return True
        return self._discard(directory) or not directory.exists()

    def _in_use(self, repo: Path) -> bool:
        dirs = [repo, repo / "history.git"]
        for sub in ("staging", "listing"):
            with contextlib.suppress(OSError):
                dirs += [e for e in (repo / sub).iterdir() if e.is_dir()]
        return any(judge_dir(d, self.watcher).live for d in dirs) or self.foreign_claim(repo)

    @staticmethod
    def foreign_claim(repo: Path) -> bool:
        """A claim file of another host in the repository's directory, written less than ``FOREIGN_CLAIM_TTL_S`` ago: not
        expected (the cache directory is per host) and never taken as stale while that host could still be alive."""
        ours = socket.gethostname()
        for file in owner_files(repo):
            owner = read_owner(file)
            if owner is None or owner.hostname == ours:
                continue
            try:
                age = time.time() - file.stat().st_mtime
                young = -FOREIGN_CLAIM_SKEW_S <= age < FOREIGN_CLAIM_TTL_S
            except OSError:
                continue
            if young:
                if owner.hostname not in _WARNED_FOREIGN:
                    _WARNED_FOREIGN.add(owner.hostname)
                    logger.warning("content_cache.claim_of_another_host claim_host=%s our_host=%s", owner.hostname, ours)
                return True
        return False
