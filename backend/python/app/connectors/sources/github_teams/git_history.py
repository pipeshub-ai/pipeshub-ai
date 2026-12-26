"""File dates from a repository's own history: one blobless, full-depth fetch and one ``git log`` walk.

The commit-date backfill (``timestamps.py``) asks this first when more files are undated than one GraphQL batch holds; the
API path stays the fallback for every file this does not date. ``history.git`` (``layout.history_dir``) holds commits and
trees only. A fetch runs in a staging repository that borrows the objects already there (``objects/info/alternates``), and
its packs are moved in only once it has finished, so a killed fetch leaves only a staging directory the sweeper removes.
The history is removed again once the backfill has nothing left to date, and first when the cache runs short of disk.

Everything read from the repository is hostile: git runs through the shared spawn chain, only path names are read (``-z``),
nothing is checked out and no blob is read (``GIT_NO_LAZY_FETCH``: a missing tree fails the walk, and the API dates those
files instead).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import re
import shutil
import uuid
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache.git_spawn import (
    FetchObservation,
    read_config,
    run_git,
    tree_size,
)
from app.connectors.core.base.content_cache.owner import HeartbeatWatcher, judge_dir
from app.connectors.core.base.content_cache.source_choice import (
    PRIOR_FIRST_BYTE_S,
    SLACK,
    Limits,
    fetch_limits,
)
from app.connectors.sources.github_teams.git_source import (
    SYNCED_REF,
    FetchStopped,
    GitFetchRunner,
    GitStreams,
    ListingError,
    off_loop,
)
from app.utils import error_class
from app.utils.logging_fields import log_event
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
    from pathlib import Path

    from app.connectors.core.base.content_cache.types import Budget, RepoKey
    from app.connectors.sources.github_teams.git_sync import GitSync, _Run
    from app.sources.external.github.github_async import GhObject

logger = logging.getLogger(__name__)

_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_STATUS_RE: Final = re.compile(rb"[A-Z]+")
# What a blobless full-depth history costs per KB of the repository's size as the API reports it. Priors from one repository,
# torvalds/linux (6,488,839 KB, 9 Dec 2026), fetched and walked through this module: replace them when more are measured.
_BYTES_PER_KB: Final = 338.0  # the pack written, and history.git on disk (2.19 GB)
_FETCH_ANON_BYTES_PER_KB: Final = 338.0  # peak anonymous memory of the fetch (2.19 GB: index-pack)
_WALK_ANON_BYTES_PER_KB: Final = 63.0  # peak anonymous memory of the walk (409 MB: git log)
_FIRST_BYTE_S_PER_KB: Final = 4e-6  # the server enumerates every commit and tree before its first byte (26 s)
_RATE_KEY: Final = "history_bps"


def log_args(head_sha: str, date_format: str = "%at", merge_flag: Sequence[str] = ("--diff-merges=c",)) -> list[str]:
    """The walk: every commit reachable from the head, newest first, with the paths it changed. ``--no-renames``: a renamed
    file starts again at its new name, as in GitHub's ``history(path:)``. ``--diff-merges=c``: a merge shows a path only when
    it differs from every parent (a file a merge itself brings in). No mailmap: a blobless history has no blob to read it from.
    ``date_format`` and ``merge_flag`` are the host's (``GitHost.date_format``, ``GitHost.merge_flag``): GitHub dates a file by
    the author time and counts a path a merge changes only when it differs from every parent."""
    return [
        *git_cli.config_args((("log.mailmap", "false"),)),
        "log", "--no-renames", "-z", f"--format=%x01{date_format}", "--name-status", *merge_flag, head_sha,
    ]


def iter_log_paths(chunks: Iterable[bytes]) -> Iterator[tuple[int | None, bytes]]:
    """``(author time in seconds, raw path)`` for each path each commit changed, newest commit first, from
    ``git log -z --format=%x01%at --name-status``. A commit is ``\\x01<time>\\0``; its changes follow as strictly alternating
    ``<status>\\0<path>\\0`` tokens, the first status after a line feed (none after a merge's, which is an empty token). A
    path is the token after a status, taken whole: a name that starts with a line feed or reads like a header stays a name."""
    pending = b""
    when: int | None = None
    path_next = False
    for chunk in chunks:
        pending += chunk
        *tokens, pending = pending.split(b"\0")
        for token in tokens:
            if path_next:
                path_next = False
                yield when, token
                continue
            meta = token.removeprefix(b"\n")
            if meta.startswith(b"\x01"):
                when = _seconds(meta[1:])
            elif _STATUS_RE.fullmatch(meta):
                path_next = True
            elif meta:
                raise ListingError(git_cli.GitFailure("other", "log_output"))
    if pending or path_next:
        raise ListingError(git_cli.GitFailure("other", "log_output"))


def _seconds(text: bytes) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None  # a date git cannot read: this commit dates nothing


def fold_dates(sightings: Iterable[tuple[int | None, bytes]], wanted: Collection[str]) -> dict[str, tuple[int, int]]:
    """``{path: (created_ms, updated_ms)}`` of the ``wanted`` paths: the newest commit that changed a path dates its last
    change, the oldest its creation. A raw name that is not UTF-8 matches no stored path (``types.storable_path``)."""
    by_raw: dict[bytes, str] = {}
    for path in wanted:
        with contextlib.suppress(UnicodeEncodeError):
            by_raw[path.encode("utf-8")] = path
    dates: dict[str, tuple[int, int]] = {}
    for when, raw in sightings:
        path = by_raw.get(raw)
        if path is None or when is None:
            continue
        seen = dates.get(path)
        dates[path] = (when * 1000, seen[1] if seen is not None else when * 1000)
    return dates


class CommitHistory:
    """``GitSync.history``: the file dates of a repository from its ``history.git``."""

    def __init__(self, git: GitSync) -> None:
        self._git = git
        self._reads = GitStreams(git.git_bin, git.cache_root / ".git-home")
        self._walked: dict[RepoKey, str] = {}  # the head whose history dates each repository's backfill has written
        self._failed: dict[RepoKey, list[int]] = {}  # [backfills still skipped, failed fetches in a row]
        self._busy: set[Path] = set()  # the histories ``commit_dates`` is using: never yielded for space meanwhile
        self.outcome: dict[RepoKey, git_cli.GitFailure] = {}  # why the last ``commit_dates`` of a repository gave None, if it did

    async def commit_dates(self, repo: GhObject, head_sha: str, paths: Collection[str]) -> dict[str, tuple[int, int]] | None:
        """``{path: (created_ms, updated_ms)}`` of the ``paths`` the history of ``head_sha`` changed: the author dates of the
        oldest and the newest commit that changed each one, as GitHub's ``history(path:)`` gives them. ``None``: the history
        cannot be used now (git mode off, no room, a failed or stopped fetch, this head's dates already written:
        ``mark_walked``) and the API dates them."""
        git = self._git
        if not _SHA_RE.fullmatch(head_sha) or not paths or not await git.enabled():
            return None
        key = git.key_of(repo.id)
        self.outcome.pop(key, None)
        if self._walked.get(key) == head_sha:
            return None
        if self._skipped(key):
            self.outcome[key] = git_cli.GitFailure("other", "skipped")
            return None
        lease = await git._lease(key)
        if lease is None:
            return None
        history = layout.history_dir(git.cache_root, key)
        try:
            run, watchdog = git._start(key)
        except BaseException:
            lease.release()
            raise
        ticket: str | None = None
        self._busy.add(history)
        try:
            await git._refresh_own(key)
            synced = await asyncio.to_thread(_synced, history)
            fetch = synced != head_sha
            held = await asyncio.to_thread(tree_size, history)
            budget = git._measure()
            size_kb = self._size_kb(repo, key, budget)
            if size_kb is None:
                log_event(logger, self._event("skipped"), reason="size_unknown")
                self.outcome[key] = git_cli.GitFailure("other", "size_unknown")
                return None
            if fetch:
                need = size_kb * _BYTES_PER_KB - held
                if need > budget.disk_bytes:
                    log_event(logger, self._event("skipped"), reason="disk", need_bytes=int(need), budget_bytes=budget.disk_bytes)
                    self.outcome[key] = git_cli.GitFailure("disk", "budget")
                    return None
            # a fetch into an existing history brings only the commits since its head: the full prior is for a first fetch
            whole = fetch and synced is None
            expected = self._expected_anon(size_kb, held, whole=whole)
            ticket = git.ledger.admit(expected, available=budget.mem_anon_bytes + budget.mem_committed)
            if ticket is None:
                log_event(logger, self._event("skipped"), reason="memory", need_bytes=expected)
                self.outcome[key] = git_cli.GitFailure("memory", "budget")
                return None
            if fetch and not await self._fetch(repo, key, head_sha, size_kb, run, ticket):
                return None
            await git._gate(run, watchdog)
            dates = await self._walk(history, head_sha, paths, run, ticket)
        except FetchStopped:
            self.outcome[key] = git_cli.GitFailure("other", "stopped")
            return None
        except Exception as exc:  # fail closed: the API dates what the history could not
            self.outcome[key] = git_cli.GitFailure("other", type(exc).__name__)
            error_class.log_failure(logger, self._event("failed"), exc, level=logging.WARNING, include_error_text=False)
            return None
        finally:
            self._busy.discard(history)
            if ticket is not None:
                git.ledger.release(ticket)
            git._finish(run)
            lease.release()
        log_event(logger, self._event("walked"), paths=len(paths), dated=len(dates))
        return dates

    def _size_kb(self, repo: GhObject, key: RepoKey, budget: Budget) -> float | None:
        """The repository's size in KB as its host reports it, which prices the fetch; None when it is not known (no history is
        fetched then). A host with a different size source overrides this."""
        size_kb = getattr(repo, "size", None)
        if not isinstance(size_kb, (int, float)) or isinstance(size_kb, bool) or size_kb <= 0:
            return None
        return float(size_kb)

    event_prefix = "github.commit_history"  # the log events of this history; a host with its own name overrides it

    def _event(self, name: str) -> str:
        return f"{self.event_prefix}.{name}"

    def _expected_anon(self, size_kb: float, held: int, *, whole: bool) -> int:
        """The anonymous memory the fetch and the walk are admitted for, in bytes. ``held``: what ``history.git`` holds now (bytes).
        A fetch into an existing history brings only the commits since its head: the full prior is for a first fetch."""
        return int(size_kb * max(_WALK_ANON_BYTES_PER_KB, _FETCH_ANON_BYTES_PER_KB if whole else 0.0))

    def _fold(self, sightings: Iterable[tuple[int | None, bytes]], paths: Collection[str]) -> dict[str, tuple[int, int]]:
        """What the walk's sightings say about each path (a host with its own path matching overrides this)."""
        return fold_dates(sightings, paths)

    def mark_walked(self, repo: GhObject, head_sha: str) -> None:
        """The backfill has written every date the walk at ``head_sha`` gave: the next backfill at the same head does not walk
        again (what it finds undated, the walk did not date). Called only after the writes, so a backfill cancelled or failed
        between the walk and its writes walks again rather than sending those files to the API."""
        self._walked[self._git.key_of(repo.id)] = head_sha

    async def discard(self, repo: GhObject) -> None:
        """Removes the repository's history once its backfill has nothing left to date (unless a live process uses it)."""
        await asyncio.to_thread(_remove_idle, layout.history_dir(self._git.cache_root, self._git.key_of(repo.id)))

    async def yield_space(self, key: RepoKey, budget_bytes: Callable[[], int]) -> bool:
        """The histories are the first part of the cache to go when space runs short: when the measured budget (already net of
        what the coming work needs) is gone, every idle history of the connector is removed (not one ``commit_dates`` is
        using). True when one was removed."""
        histories = await asyncio.to_thread(_histories, layout.repo_dir(self._git.cache_root, key).parent)
        histories = [h for h in histories if h not in self._busy]
        if not histories:
            return False
        if budget_bytes() > 0:
            return False
        removed = [await asyncio.to_thread(_remove_idle, h) for h in histories]
        return any(removed)

    # -- fetch ----------------------------------------------------------------------------------------------------------
    def _skipped(self, key: RepoKey) -> bool:
        """A repository whose history fetch failed skips the next 1, 3, 7, ... backfills (the API dates its files)."""
        mark = self._failed.get(key)
        if mark is None or mark[0] <= 0:
            return False
        mark[0] -= 1
        return True

    def _note_failure(self, key: RepoKey) -> None:
        fails = (self._failed.get(key) or [0, 0])[1] + 1
        self._failed[key] = [2 ** min(fails, 20) - 1, fails]

    def _limits(self, key: RepoKey, size_kb: float) -> Limits:
        """The account's own limits for the bytes expected, with a first-byte wait that grows with the repository's size: the
        server walks every commit and tree before it sends anything. Each failed fetch doubles both."""
        factor = 2.0 ** min((self._failed.get(key) or [0, 0])[1], 20)
        expected = size_kb * _BYTES_PER_KB
        limits = fetch_limits(self._git.rates, units=0, expected_bytes=expected, key=_RATE_KEY, factor=factor)
        first = max(limits.first_byte_s, factor * SLACK * (PRIOR_FIRST_BYTE_S + size_kb * _FIRST_BYTE_S_PER_KB))
        return Limits(first, first + limits.deadline_s - limits.first_byte_s, expected)

    async def _fetch(self, repo: GhObject, key: RepoKey, head_sha: str, size_kb: float, run: _Run, ticket: str) -> bool:
        git = self._git
        history = layout.history_dir(git.cache_root, key)
        stage = layout.staging_dir(git.cache_root, key, uuid.uuid4().hex)
        observed: list[FetchObservation] = []
        adopt: asyncio.Future[None] | None = None

        def spawned(directory: Path, pid: int) -> None:
            git._spawn_hook(directory, pid)
            git.ledger.attach(ticket, pid)

        try:
            stage.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stage.mkdir(mode=0o700)
            lifecycle.claim(stage)  # the sweeper keeps a staging directory a live process owns
            work = stage / "repo"
            await self._local(work, "init", "--bare", "--quiet", "--object-format=sha1", str(work))
            await asyncio.to_thread(_borrow, work, history)
            remote = git._remote(repo)
            runner = GitFetchRunner(
                git.git_bin, remote.url, lambda: git._remote(repo).token, git.cache_root / ".git-home",
                ca_file=git.ca_file, on_spawn=spawned, fsize_bytes=lambda: git._measure().disk_bytes,
                limits=lambda: self._limits(key, size_kb), observer=observed.append, depth=None, kind="history", sample_memory=True,
                user=git.host.basic_user, classify=git.host.classify, refresh_token=git.host.refresh_token, resolve=remote.resolve,
            )
            result = await runner(work, head_sha, stop=run)
            if result.failure is not None or result.filter_ignored:
                failure = result.failure or git_cli.GitFailure("filter_ignored")
                self.outcome[key] = failure
                if run.reason() is None:
                    # only our own stop (the connector deleted or stopped: the watchdog kills the group) is not the fetch's
                    # fault; it is told by the run, not the signal, which an OOM kill sends too
                    self._note_failure(key)
                log_event(logger, self._event("fetch_failed"), level=logging.WARNING, kind=failure.kind, detail=failure.detail)
                return False
            if not (history / "HEAD").is_file():
                await self._local(history, "init", "--bare", "--quiet", "--object-format=sha1", str(history))
            # a future of its own (not a task the cancel would take down): a cancel waits for the move below
            adopt = asyncio.get_running_loop().run_in_executor(None, contextvars.copy_context().run, _adopt, work, history, head_sha)
            await asyncio.shield(adopt)
        except asyncio.CancelledError:
            # A new sync cancels the backfill. A fetch longer than the gap between two syncs would start again from nothing
            # every time; counted as a failure, it is tried at growing spacing (and longer limits) instead.
            self._note_failure(key)
            log_event(logger, self._event("fetch_failed"), level=logging.WARNING, kind="cancelled")
            if adopt is not None:
                await asyncio.wait({adopt})  # the packs being moved: the staging copy is removed only after
                if not adopt.cancelled():
                    adopt.exception()  # retrieved: a failed move is already a failure counted above
            raise
        except Exception:
            self._note_failure(key)  # a local failure (init, the move): not tried again at every backfill
            raise
        finally:
            try:
                await run.owners.release(layout.owner_file(stage))
            finally:
                await asyncio.to_thread(shutil.rmtree, stage, True)
        self._failed.pop(key, None)
        for fetch in observed:
            self._learn(fetch)
        return True

    def _learn(self, fetch: FetchObservation) -> None:
        log_event(
            logger, self._event("fetched"), bytes_received=fetch.bytes_received, elapsed_s=round(fetch.elapsed_s, 1),
            first_byte_s=round(fetch.first_progress_s, 1) if fetch.first_progress_s is not None else None,
            peak_anon_bytes=fetch.peak_anon_bytes,
        )
        flowing = fetch.elapsed_s - (fetch.first_progress_s or 0.0)
        if fetch.bytes_received > 0 and flowing > 0:
            self._git.rates.observe(_RATE_KEY, fetch.bytes_received / flowing)

    async def _local(self, git_dir: Path, *args: str) -> None:
        """One local command (no transport) through the shared spawn chain."""
        result = await run_git(
            [*read_config(git_dir), *args], env=git_cli.git_env(self._git.cache_root / ".git-home", reads=True), git_bin=self._git.git_bin,
        )
        if result.returncode:
            raise ListingError(git_cli.classify_failure(result.stderr, result.returncode))

    # -- walk -----------------------------------------------------------------------------------------------------------
    async def _walk(self, history: Path, head_sha: str, paths: Collection[str], run: _Run, ticket: str) -> dict[str, tuple[int, int]]:
        """One pass over the whole history in a worker thread; a stop or a cancel kills git, and the read ends with it."""
        owner_path = layout.owner_file(history)

        def spawned(pid: int) -> None:
            run.on_spawn(history, pid)  # the owner file the sweeper respects, beaten by the run's watch loop
            self._git.ledger.attach(ticket, pid)

        def walk() -> Iterator[dict[str, tuple[int, int]]]:
            yield self._fold(self._reads.stream(history, log_args(head_sha, self._git.host.date_format, self._git.host.merge_flag), iter_log_paths, on_spawn=spawned), paths)

        try:
            async with contextlib.aclosing(off_loop(walk(), kill=self._reads.kill)) as results:
                return await anext(results)
        finally:
            try:
                await run.owners.release(owner_path)
            finally:
                with contextlib.suppress(OSError):
                    owner_path.unlink()


def _synced(history: Path) -> str | None:
    try:
        sha = (history / SYNCED_REF).read_text("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return sha if _SHA_RE.fullmatch(sha) else None


def _borrow(work: Path, history: Path) -> None:
    """The staging repository reads the objects ``history.git`` already has and tells the server which commit it holds."""
    if not (history / "objects").is_dir():
        return
    (work / "objects" / "info" / "alternates").write_text(f"{history / 'objects'}\n", "utf-8")
    synced = _synced(history)
    if synced is not None:
        ref = work / SYNCED_REF
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(f"{synced}\n", "ascii")


def _adopt(work: Path, history: Path, head_sha: str) -> None:
    """Moves the fetched packs into ``history.git`` (each index last: git sees a pack by its index), then records the head."""
    source, target = work / "objects" / "pack", history / "objects" / "pack"
    target.mkdir(parents=True, exist_ok=True)
    for name in sorted(os.listdir(source), key=lambda n: n.endswith(".idx")):
        os.replace(source / name, target / name)
    ref = history / SYNCED_REF
    ref.parent.mkdir(parents=True, exist_ok=True)
    tmp = ref.with_name(f"{ref.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(f"{head_sha}\n", "ascii")
    os.replace(tmp, ref)


def _histories(connector_dir: Path) -> list[Path]:
    try:
        return [entry / "history.git" for entry in sorted(connector_dir.iterdir()) if (entry / "history.git").is_dir()]
    except OSError:
        return []


def _remove_idle(history: Path) -> bool:
    """Removes ``history`` unless a live process (on this host or another sharing the volume) owns it. True when removed."""
    if not history.is_dir() or judge_dir(history, HeartbeatWatcher()).live:
        return False
    shutil.rmtree(history, ignore_errors=True)
    return not history.exists()
