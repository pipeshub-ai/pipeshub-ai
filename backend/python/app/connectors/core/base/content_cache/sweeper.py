"""The per-host sweeper: removes what a crash, a delete or a swapped pointer left in the cache.

It removes:
- the whole dir of a connector that is gone or DELETING (once nothing alive uses it), and a stale tombstone;
- listing versions the pointer does not name and no live reader (``owner.<pid>.json``) uses;
- staging dirs and per-run RepoIndex files without a live owner, killing a dead local owner's git group first
  (only when its start time matches);
- dirs of another host whose heartbeat counter stopped;
- ledger rows of dead pids.

The status of a connector comes from ``live_app_status`` (a graph read with ``raise_on_error``): None means gone, an
exception means unknown, and unknown connectors are skipped whole. ``EBUSY``/``ENOTEMPTY`` on removal is a retry on
the next run, never an error. It never touches ``content.git``'s packs for a live connector (the content part evicts), nor a
live connector's ``history.git`` (the commit-date backfill removes it once it is no longer needed).

``run_once`` is part of a connector's own syncs. ``remove_gone`` is for the connectors service itself: on a host whose last
connector with a cache was deleted, no sync runs again. ``remove_deleted`` is the delete's own clean-up, for one connector.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import re
import secrets
import shutil
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import unquote

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import (
    CLAIM_LOCK,
    LOCK_FILE,
    STAMP_FILE,
    CacheAccess,
    claim_lock_file,
    try_lock,
)
from app.connectors.core.base.content_cache.lifecycle import APP_STATUS_DELETING
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    index_owner_file,
    judge_dir,
    kill_owned_group,
    owner_gone_here,
    read_owner,
)
from app.connectors.core.base.content_cache.source_choice import ledger_root, path_below
from app.connectors.core.base.content_cache.tombstone import Tombstones

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.core.base.content_cache.rss_ledger import RssLedger

logger = logging.getLogger(__name__)

# Younger than this, a dir without an owner file may be one its creator has not marked yet.
UNOWNED_GRACE_S: Final = 300.0
STALE_TOMBSTONE_GRACE_S: Final = 300.0
GONE_TOMBSTONE_TTL_S: Final = 7 * 86400.0
# Part 3's owed-calls ledger: ``<root>/<account>/<org>/<connector>/<repo>``, each segment percent-encoded. One root per
# connector type (``source_choice.ledger_root``); this is GitHub's.
OWED_ROOT: Final = ledger_root("github")
_RETRY: Final = {errno.EBUSY, errno.ENOTEMPTY, errno.EACCES, errno.ESTALE}
_REPO_PARTS: Final = {"listing", "content.git", "history.git", "staging"}
_TRASHED: Final = re.compile(r"[0-9a-f]{16}")  # as ``access`` names what it moves into the trash


@dataclass(slots=True)
class SweepReport:
    removed: list[str] = field(default_factory=list)  # names relative to the cache root
    killed_groups: int = 0
    retry_later: int = 0
    skipped_unknown: int = 0
    tombstones_removed: int = 0
    ledger_rows_reaped: int = 0
    owed_keys_removed: int = 0


class OwedKeys(Protocol):
    """The slice of ``ConfigurationService`` the owed-ledger sweep uses."""

    async def delete_config(self, key: str) -> bool: ...
    async def list_keys_in_directory(self, directory: str) -> list[str]: ...


class Sweeper:
    def __init__(
        self,
        cache: Path,
        *,
        scratch: Path | None = None,
        ledger: RssLedger | None = None,
        watcher: HeartbeatWatcher | None = None,
        owed: OwedKeys | None = None,
        idle_repo_s: float | None = None,
        own: tuple[str, str] | None = None,
        connector_type: str = "github",
    ) -> None:
        """``idle_repo_s``: a repository's cache untouched for longer than this is removed (None: never by age). It is the
        age of ``own`` (the (org, connector) this sweeper runs for): any other connector's directory is judged by the age
        its own owner wrote in it (``layout.idle_age_file``), or never by age when it wrote none, so a connector sharing the
        cache root never removes another's repository inside that one's idle age. ``own=None`` applies ``idle_repo_s`` to
        every directory (a cache only one connector type uses). ``connector_type`` picks the owed-calls ledger swept."""
        self.idle_repo_s = idle_repo_s
        self.own = own
        self.owed_root = ledger_root(connector_type)
        self.owed = owed
        self.cache = cache
        self.scratch = scratch
        self.ledger = ledger
        self.watcher = watcher or HeartbeatWatcher()
        self.tombstones = Tombstones(cache)

    async def run_once(
        self, now: float, live_app_status: Callable[[str, str], Awaitable[str | None]]
    ) -> SweepReport:
        report = SweepReport()
        if self.own is not None:
            self.write_idle_age(*self.own)
        connectors = self._connectors()
        self._empty_trash(connectors)
        for org, connector, directory in connectors:
            try:
                status = await live_app_status(org, connector)
            except Exception as exc:
                logger.warning("sweeper.status_unreadable error_class=%s", type(exc).__name__)
                report.skipped_unknown += 1
                continue
            if status is None or status == APP_STATUS_DELETING:
                self._remove_connector(directory, report)
            else:
                self._sweep_live(directory, now, report, self._idle_age_of(org, connector, directory))
        await self._sweep_tombstones(now, live_app_status, report)
        if self.owed is not None:
            await self._sweep_owed(live_app_status, report)
        if self.scratch is not None:
            self._sweep_indexes(self.scratch, now, report)
        if self.ledger is not None:
            report.ledger_rows_reaped = self.ledger.reap()
        return report

    async def remove_gone(
        self, now: float, live_app_status: Callable[[str, str], Awaitable[str | None]], *, dry_run: bool = False
    ) -> SweepReport:
        """Only what no sync will remove: the dirs of connectors that are gone or DELETING, the trash, their old marks and
        dead processes' indexes. A live connector's dir is left to its own syncs. Removals run in a thread: a cache can hold
        many files. ``dry_run`` names the connector dirs and removes nothing."""
        report = SweepReport()
        for org, connector, directory in self._connectors():
            try:
                status = await live_app_status(org, connector)
            except Exception as exc:
                logger.warning("sweeper.status_unreadable error_class=%s", type(exc).__name__)
                report.skipped_unknown += 1
                continue
            if status is not None and status != APP_STATUS_DELETING:
                continue
            if not _is_cache(directory):
                logger.warning("sweeper.not_a_cache_dir: left alone, the cache root holds other things")
                report.skipped_unknown += 1
            elif dry_run:
                report.removed.append(f"{org}/{connector}")
            else:
                try:
                    await asyncio.to_thread(self._remove_connector, directory, report)
                except OSError as exc:  # the others still go
                    logger.warning("sweeper.remove_failed error_class=%s", type(exc).__name__)
                    report.retry_later += 1
        if dry_run:
            return report
        await asyncio.to_thread(self._empty_trash, [])
        await self._sweep_tombstones(now, live_app_status, report)
        if self.scratch is not None:
            await asyncio.to_thread(self._sweep_indexes, self.scratch, now, report)
        return report

    def _empty_trash(self, connectors: list[tuple[str, str, Path]]) -> None:
        """Repositories the access check could not delete in place (``.trash`` of the cache, ``.trash.*`` beside the
        repositories): removed here, with write permission given back to what the sweeper's own user owns."""
        paths = [p for p in _children(self.cache / layout.TRASH_DIR) if _TRASHED.fullmatch(p.name)] + [
            e for _o, _c, directory in connectors for e in _children(directory) if e.name.startswith(f"{layout.TRASH_DIR}.")
        ]
        for path in paths:
            shutil.rmtree(path, ignore_errors=True)
            if path.exists():
                for root, dirs, _files in os.walk(path):
                    for name in dirs:
                        with contextlib.suppress(OSError):
                            (Path(root) / name).chmod(0o700)
                with contextlib.suppress(OSError):
                    path.chmod(0o700)
                shutil.rmtree(path, ignore_errors=True)

    def _connectors(self) -> list[tuple[str, str, Path]]:
        found: list[tuple[str, str, Path]] = []
        for org in _children(self.cache):
            if not org.is_dir() or org.name.startswith("."):
                continue
            found += [(org.name, c.name, c) for c in _children(org) if c.is_dir() and not c.name.startswith(".")]
        return found

    def _remove_connector(self, directory: Path, report: SweepReport) -> None:
        # Every working dir of the connector, one level of repos down: a live owner means its watchdog is about to stop it.
        if any(self._in_use(d, report) for d in _working_dirs(directory)):
            report.retry_later += 1
            return
        with try_lock(directory / LOCK_FILE) as free:
            # The second look finds a claim that came meanwhile: its repository is a new folder.
            if not free or not all(self._set_aside(r, report) for r in _repos(directory)) or any(r.exists() for r in _repos(directory)):
                report.retry_later += 1
                return
            self._rmtree(directory, report)

    def _set_aside(self, repo: Path, report: SweepReport) -> bool:
        """Under the repository's claim lock, which is held for a rename only: a claim waits for it on an event loop. One lock at a time: a
        connector can have more repositories than a process may have open files. The lock file stays: a claim that waits for it and one that
        makes a new file would both go on."""
        with try_lock(claim_lock_file(repo)) as free:
            if not free or any(self._in_use(d, report) for d in _working_dirs_of(repo)):
                return False
            try:
                if repo.exists():
                    os.rename(repo, repo.with_name(f"{layout.TRASH_DIR}.{secrets.token_hex(8)}"))
            except OSError as exc:
                logger.warning("sweeper.repo_not_set_aside error_class=%s", type(exc).__name__)
                return False
        return True

    def remove_deleted(self, org_id: str, connector_id: str) -> bool:
        """The dir of one connector whose rows its delete has just removed. True when nothing of it is left. One that is in use,
        or that is not this cache's own folder, stays for ``remove_gone``."""
        directory = layout.connector_dir(self.cache, org_id, connector_id)
        if not directory.exists():
            return True
        if directory.resolve() != self.cache.resolve() / org_id / connector_id or not _is_cache(directory):
            return False
        self._remove_connector(directory, SweepReport())
        return not directory.exists()

    def _in_use(self, directory: Path, report: SweepReport) -> bool:
        """True when a live owner uses ``directory``; kills the groups of dead local owners on the way."""
        verdict = judge_dir(directory, self.watcher)
        for owner in verdict.dead_local:
            if kill_owned_group(owner):
                report.killed_groups += 1
        return verdict.live

    def _idle_age_of(self, org: str, connector: str, directory: Path) -> float | None:
        """The idle age that governs one connector's repositories: this sweeper's own for its own connector, else what the
        connector's owner wrote in its directory."""
        if self.own is None or self.own == (org, connector):
            return self.idle_repo_s
        try:
            value = float(layout.idle_age_file(directory).read_text("ascii").strip())
        except (OSError, ValueError):
            return None
        return value if value > 0 else None

    def write_idle_age(self, org: str, connector: str) -> None:
        """The owner records its age in its own directory, for the sweepers of the connectors that share the cache."""
        directory = layout.connector_dir(self.cache, org, connector)
        if self.idle_repo_s is None or not directory.is_dir():
            return
        target = layout.idle_age_file(directory)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        with contextlib.suppress(OSError):
            tmp.write_text(repr(float(self.idle_repo_s)), "ascii")
            os.replace(tmp, target)

    def _sweep_live(self, connector_dir: Path, now: float, report: SweepReport, idle_repo_s: float | None) -> None:
        CacheAccess.clear_leftovers(connector_dir)
        for repo in _children(connector_dir):
            if not repo.is_dir():
                continue
            if self._idle(repo, now, report, idle_repo_s):
                continue
            self._sweep_staging(repo / "staging", now, report)
            self._sweep_listing(repo / "listing", now, report)

    def _idle(self, repo: Path, now: float, report: SweepReport, idle_repo_s: float | None) -> bool:
        """Removes a repository's whole cache (listing, staging, ``content.git``, ``history.git``) when nothing in it has been touched for the
        age budget and no live owner uses it: a repository taken out of scope, or no longer synced, does not keep its private
        source code on the disk for ever. True when it was removed."""
        if idle_repo_s is None:
            return False
        newest = 0.0
        history = repo / "history.git"
        for path in (repo, repo / "listing", repo / "content.git", repo / "content.git" / "objects" / "pack", history, history / "objects" / "pack"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        pointer = repo / "listing" / layout.LISTING_POINTER
        with contextlib.suppress(OSError):
            newest = max(newest, pointer.stat().st_mtime)
        if newest == 0.0 or now - newest <= idle_repo_s:
            return False
        if any(self._in_use(d, report) for d in [repo, history, *[e for e in _children(repo / "staging") if e.is_dir()], *[e for e in _children(repo / "listing") if e.is_dir()]]):
            return False
        if CacheAccess.foreign_claim(repo):  # the access check holds a young claim of another host as live, and so does this
            return False
        self._rmtree(repo, report)
        return not repo.exists()  # busy (EBUSY): the rest of its cleanup still runs, the next sweep retries the removal

    def _sweep_staging(self, staging: Path, now: float, report: SweepReport) -> None:
        for entry in _children(staging):
            if entry.is_dir() and not self._in_use(entry, report) and self._unowned_ok(entry, now):
                self._rmtree(entry, report)

    def _sweep_listing(self, listing: Path, now: float, report: SweepReport) -> None:
        current = _pointer_target(listing)
        if current is None and (listing / layout.LISTING_POINTER).exists():
            return  # the pointer is there but cannot be read: which version it names is unknown, so no version is removed
        for entry in _children(listing):
            if entry.name == layout.LISTING_POINTER:
                continue
            if not entry.is_dir():
                # A pointer temp file left by a writer that died before its rename.
                if entry.name.startswith(layout.LISTING_POINTER) and _older(entry, now, UNOWNED_GRACE_S):
                    self._unlink(entry, report)
                continue
            if entry.name == current:
                continue  # the pointer's version is never removed here; its readers are the owners of its dir
            if not self._in_use(entry, report) and self._unowned_ok(entry, now):
                self._rmtree(entry, report)

    def _unowned_ok(self, directory: Path, now: float) -> bool:
        """A dir with no owner file at all is removed only once it is old enough that its creator would have marked it."""
        if judge_dir(directory, self.watcher).any_file:
            return True
        return _older(directory, now, UNOWNED_GRACE_S)

    def _sweep_indexes(self, scratch: Path, now: float, report: SweepReport) -> None:
        for entry in _children(scratch):
            if entry.name.startswith("index.") and entry.name.endswith(".sqlite.owner.json"):
                # an owner file whose index is gone (its removal failed once, or construction died between the two): retried here
                if not entry.with_name(entry.name.removesuffix(".owner.json")).exists() and _older(entry, now, UNOWNED_GRACE_S):
                    self._unlink(entry, report, count=False)
                continue
            if not (entry.name.startswith("index.") and entry.name.endswith(".sqlite")):
                continue
            owner = read_owner(index_owner_file(entry))
            if owner is None:
                dead = _older(entry, now, UNOWNED_GRACE_S)
            elif owner.hostname == socket.gethostname():
                dead = owner_gone_here(owner)
                if dead and kill_owned_group(owner):
                    report.killed_groups += 1
            else:
                dead = False  # scratch is local; a foreign owner's file here is not ours to judge
            if dead:
                self._unlink(entry, report)
                if not entry.exists():  # the owner file is the only record of who owned it: kept until the index is gone
                    self._unlink(index_owner_file(entry), report, count=False)

    async def _sweep_tombstones(
        self, now: float, live_app_status: Callable[[str, str], Awaitable[str | None]], report: SweepReport
    ) -> None:
        for org, connector in self.tombstones.listed():
            age = self.tombstones.age_s(org, connector, now)
            if age is None:
                continue
            try:
                status = await live_app_status(org, connector)
            except Exception:
                continue  # unknown: keep the mark
            if status is None:
                gone_dir = layout.connector_dir(self.cache, org, connector)
                if not gone_dir.exists() and age > GONE_TOMBSTONE_TTL_S and self.tombstones.remove(org, connector):
                    report.tombstones_removed += 1
            elif status != APP_STATUS_DELETING and age > STALE_TOMBSTONE_GRACE_S:
                if self.tombstones.remove(org, connector):
                    report.tombstones_removed += 1

    async def _sweep_owed(
        self, live_app_status: Callable[[str, str], Awaitable[str | None]], report: SweepReport
    ) -> None:
        """Delete owed-ledger keys of connectors the graph says are gone. Only a successful read that finds no
        connector counts: an unreadable graph, a connector that exists (any status) or a key that does not parse is
        left alone. The keys' owners delete their own on drain; this is for owners that no longer exist."""
        assert self.owed is not None
        try:
            keys = await self.owed.list_keys_in_directory(self.owed_root + "/")
        except Exception as exc:
            logger.warning("sweeper.owed_unreadable error_class=%s", type(exc).__name__)
            return
        verdict: dict[tuple[str, str], bool] = {}
        for full in keys:
            below = path_below(self.owed_root + "/", full)
            if below is None:
                continue
            parts = below.split("/")
            if len(parts) != 4 or not all(parts):
                continue
            org, connector = unquote(parts[1]), unquote(parts[2])
            if (org, connector) not in verdict:
                try:
                    verdict[(org, connector)] = await live_app_status(org, connector) is None
                except Exception:
                    verdict[(org, connector)] = False
            if verdict[(org, connector)]:
                try:
                    if await self.owed.delete_config(full):
                        report.owed_keys_removed += 1
                except Exception as exc:
                    logger.warning("sweeper.owed_delete_failed error_class=%s", type(exc).__name__)

    def _rmtree(self, path: Path, report: SweepReport) -> None:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.errno in _RETRY:
                report.retry_later += 1
                return
            raise
        report.removed.append(str(path.relative_to(self.cache)) if path.is_relative_to(self.cache) else str(path))

    def _unlink(self, path: Path, report: SweepReport, *, count: bool = True) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno in _RETRY:
                report.retry_later += 1
                return
            raise
        if count:
            report.removed.append(path.name)


def _children(directory: Path) -> list[Path]:
    try:
        return sorted(Path(e.path) for e in os.scandir(directory))
    except OSError:
        return []


def _is_cache(connector_dir: Path) -> bool:
    """Whether each repository dir has a part only this cache writes (or is empty), and each hidden entry is the cache's own:
    the operator chooses the cache root, and a folder of something else looks like a connector the graph does not know."""
    hidden = (layout.IDLE_AGE_FILE, f"{layout.TRASH_DIR}.", STAMP_FILE, CLAIM_LOCK[0], ".refused.")  # the last three: ``access``, GitLab's sync
    return all(
        repo.name.startswith(hidden) if repo.name.startswith(".")
        else repo.is_dir() and (not (parts := {e.name for e in _children(repo) if not e.name.startswith("owner.")}) or bool(parts & _REPO_PARTS))
        for repo in _children(connector_dir)
    )


def _working_dirs(connector_dir: Path) -> list[Path]:
    return [d for repo in _children(connector_dir) if repo.is_dir() for d in _working_dirs_of(repo)]


def _working_dirs_of(repo: Path) -> list[Path]:
    return [*(d for sub in ("staging", "listing") for d in _children(repo / sub) if d.is_dir()), repo / "history.git", repo]


def _repos(connector_dir: Path) -> list[Path]:
    """Every repository of the connector that is there or has a claim lock."""
    before, after = CLAIM_LOCK
    names = {n.removeprefix(before).removesuffix(after) if n.startswith(before) else n
             for e in _children(connector_dir) if not (n := e.name).startswith(".") or n.startswith(before)}
    return [connector_dir / name for name in sorted(names)]


def _pointer_target(listing: Path) -> str | None:
    try:
        text = (listing / layout.LISTING_POINTER).read_text("utf-8").strip()
    except (OSError, ValueError):  # unreadable (EIO) or not UTF-8: not "no pointer"; ``_sweep_listing`` leaves such a listing alone
        return None
    return f"v.{text}" if text and not text.startswith("v.") else (text or None)


def _older(path: Path, now: float, seconds: float) -> bool:
    try:
        return now - path.stat().st_mtime > seconds
    except OSError:
        return False
