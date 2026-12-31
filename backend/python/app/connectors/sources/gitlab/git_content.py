"""The contents of a project's code files, read through git with the host's size filter, never file by file through the API.

One fetch per project at sync time (``GitContent.get``): the head commit with ``--filter=blob:limit``, into a fresh staging repository.
Every blob of the limit or less arrives; the packs are moved into the connector's non-promisor ``content.git`` with a ``.members``
manifest, and what is left out is a file over the limit that is never downloaded. Which blobs were left out *because they are too
large* and which because the host already thought we had them is the rule of ``classify_blobs``:

* A fetch that ran with no negotiation tip (``full``): a blob that is absent afterwards is over the limit.
* A fetch that ran with the previous synced commit as its tip: the server leaves out every blob in the tip's tree as well (a copy of
  a file, an empty ``__init__.py``). A blob absent and not in the tip's tree is over the limit; absent and in the tip's tree, its
  size and bytes come from what is held (the cache) or stored (a *holder*, a record with the same blob id that has a size or the
  marker). Too many that have neither (the bound of ``refetch_bound``) and the fetch is done again into a fresh staging repository
  with no tip: a fetch into the repository that holds the head transfers nothing, and the rule above would read every blob as large.

``GitContent.read`` and ``MissBatcher`` serve index time: the cache first, and the blobs that are not there are fetched by id in
batches (a stored size of the limit or less makes an explicit want safe: explicit wants ignore the filter), or, when there are many,
by one more filtered fetch of the synced commit. A file with no stored size is never wanted by id: the caller reads it through the
API with a check of the size header.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache.git_spawn import (
    fetch_config,
    is_sha,
    read_config,
    run_git,
)
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey
from app.connectors.core.code_file_limits import CODE_FILE_MAX_SIZE_BYTES
from app.connectors.sources.github_teams.git_source import FetchResult, GitFetchRunner
from app.core.org_context import spawn_in_request
from harness_core.contracts.canonical_json import canonical_digest
from harness_core.repos import git_cli

from . import git_sync
from .git_destination import GitDestinationRefused
from .git_sync import EMPTY_BLOB, _Beat, _Stop, verdict_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
    from pathlib import Path

    from app.connectors.sources.gitlab.git_sync import GitLabGit

logger = logging.getLogger(__name__)

LIMIT: Final = CODE_FILE_MAX_SIZE_BYTES
# ``blob:limit=<n>`` leaves out blobs of n bytes or more (gitlab.com: exactly 5 MiB arrives, 5 MiB + 1 does not).
FILTER_SPEC: Final = f"blob:limit={LIMIT + 1}"
TREE_ONLY: Final = "blob:none"
REFETCH_MAX: Final = 50
REFETCH_FRACTION: Final = 0.01
# A read that misses waits this long for others to join its batch (at most the second figure from the first miss).
READ_LINGER_S: Final = 0.025
READ_LINGER_MAX_S: Final = 0.15
# Misses of one project keep coming while its bytes are being read back: a second fetch within this window is the filtered fetch of the
# whole commit (one more fetch fills the cache), never a third and fourth small one.
STORM_WINDOW_S: Final = 10.0
# What the keep-point holds for the tip: the commit the last completed content step was for and the digest of the settings it ran under.
FIELD_TIP: Final = "contentTip"
FIELD_TIP_DIGEST: Final = "contentTipDigest"
_FETCH_DISK_MARGIN: Final = 64 * 1024 * 1024


# --------------------------------------------------------------------------------------------------------------------
# Pure rules
# --------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Holder:
    """A stored record with the blob's id: its size, or that it is over the limit (the marker)."""

    size: int | None = None
    over: bool = False


@dataclass(slots=True)
class Classified:
    sizes: dict[str, int] = field(default_factory=dict[str, int])  # size known, within the limit
    over: set[str] = field(default_factory=set[str])  # larger than the limit: never downloaded
    unknown: set[str] = field(default_factory=set[str])  # absent, in the tip's tree, no holder: its size is not known
    uncached: set[str] = field(default_factory=set[str])  # size known from a holder, bytes not in the cache

    @property
    def lacking(self) -> int:
        return len(self.unknown) + len(self.uncached)


def refetch_bound(total: int) -> float:
    """How many blobs a tip-negotiated fetch may leave unexplained before it is done again with no tip: min(50, 1 % of the tree)."""
    return min(float(REFETCH_MAX), REFETCH_FRACTION * max(0, total))


def tip_candidates(needed: Iterable[str], present: Mapping[str, int], tip_tree: Collection[str] | None) -> set[str]:
    """The blobs whose absence the filter does not explain: absent, and in the tip's tree."""
    if tip_tree is None:
        return set()
    return {s for s in needed if s != EMPTY_BLOB and s not in present and s in tip_tree}


def classify_blobs(
    needed: Iterable[str], *, present: Mapping[str, int], tip_tree: Collection[str] | None, holders: Mapping[str, Holder],
) -> Classified:
    """Settles every needed blob. ``present``: sizes of the blobs ``content.git`` holds. ``tip_tree``: the blob ids of the previous
    synced commit's tree, or ``None`` for a fetch that ran with no tip (absent then means over the limit)."""
    out = Classified()
    for sha in needed:
        if sha == EMPTY_BLOB:
            out.sizes[sha] = 0
        elif sha in present:
            size = present[sha]
            if size > LIMIT:
                out.over.add(sha)
            else:
                out.sizes[sha] = size
        elif tip_tree is None or sha not in tip_tree:
            out.over.add(sha)
        else:
            held = holders.get(sha)
            if held is None:
                out.unknown.add(sha)
            elif held.over:
                out.over.add(sha)
            elif held.size is not None and held.size <= LIMIT:
                out.sizes[sha] = held.size
                out.uncached.add(sha)
            else:
                out.unknown.add(sha)
    return out


def filter_digest(
    *, excludes: Iterable[str], branch: str | None, code_files: bool, test_files: bool, generated_files: bool = False,
) -> str:
    """What the code filters were when a content step ran. The keep-point stores it with the tip: a save of the filters carries no
    other signal, and a different digest means the next run does not trust the tip."""
    filters = {"exclude": sorted(excludes), "branch": branch or "", "code": bool(code_files), "tests": bool(test_files)}
    if generated_files:
        filters["generated"] = True  # only then: an "off" connector keeps the digest it always had
    return canonical_digest(filters)


def usable_tip(scheme: Mapping[str, Any], digest: str, *, current_path_matches: bool = True) -> str | None:
    """The tip the keep-point holds, when it may be used: a 40-hex commit, stored under the same settings, for the same project path."""
    tip = scheme.get(FIELD_TIP)
    if not current_path_matches or not isinstance(tip, str) or not is_sha(tip):
        return None
    return tip if scheme.get(FIELD_TIP_DIGEST) == digest else None


# --------------------------------------------------------------------------------------------------------------------
# The fetch
# --------------------------------------------------------------------------------------------------------------------
class FilteredFetch(GitFetchRunner):
    """``GitFetchRunner`` with a size filter of its own and, optionally, a negotiation tip (a commit the staging repository holds)."""

    def __init__(self, *args: Any, filter_spec: str = FILTER_SPEC, tip: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self.filter_spec, self.tip = filter_spec, tip

    def git_args(self, repo: Path, sha: str) -> list[str]:
        return [
            *fetch_config(repo, self.remote_url, threads=self.threads, ca_file=self.ca_file, resolve=self.resolve),
            *git_cli.config_args((("fetch.fsckObjects", "false"), ("transfer.fsckObjects", "false"))),
            f"--git-dir={repo}",
            "fetch",
            "--depth=1",
            f"--filter={self.filter_spec}",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-auto-gc",
            *([f"--negotiation-tip={self.tip}"] if self.tip else []),
            "--progress",
            "origin",
            sha,
        ]


@dataclass(slots=True)
class ContentRequest:
    key: RepoKey
    project_path: str
    head_sha: str
    needed: frozenset[str]
    total: int  # blobs in the tree (the bound's base)
    tip: str | None = None
    members: Mapping[str, list[str]] = field(default_factory=dict[str, list[str]])
    holders: Callable[[set[str]], Awaitable[dict[str, Holder]]] | None = None


@dataclass(slots=True)
class ContentResult:
    sizes: dict[str, int] = field(default_factory=dict[str, int])
    over: set[str] = field(default_factory=set[str])
    unknown: set[str] = field(default_factory=set[str])
    uncached: set[str] = field(default_factory=set[str])
    bytes_received: int = 0
    fetches: int = 0
    full: bool = False  # a fetch with no tip ran: every blob of the limit or less was sent
    tip_used: bool = False
    arrived: frozenset[str] = frozenset()  # of a fetch with no tip (``full``): the blobs it sent, i.e. every blob of the head of the limit or less
    tip_failure: str | None = None  # why the tip was given up (a delta base the cache lacks, a pruned commit, ...)
    failure: git_cli.GitFailure | None = None
    rate_limited: bool = False

    @property
    def ok(self) -> bool:
        return self.failure is None


@dataclass(slots=True)
class _Fetched:
    failure: git_cli.GitFailure | None = None
    tip_failed: bool = False
    tip_tree: frozenset[str] | None = None
    arrived: frozenset[str] = frozenset()  # every object of the packs this fetch added to content.git
    bytes_received: int = 0
    fetches: int = 0


class GitContent:
    def __init__(self, git: GitLabGit) -> None:
        self.git = git
        self.batcher = MissBatcher(self)

    # -- sync time -----------------------------------------------------------------------------------------------------
    async def get(self, req: ContentRequest) -> ContentResult:
        """The sizes of ``req.needed`` and their bytes in the cache, by at most a fetch with the tip and one without."""
        cache = self.git.content
        self.git.remember_path(req.key, req.project_path)
        needed = set(req.needed)
        out = ContentResult()
        try:
            present = await cache.present_sizes(req.key, needed - {EMPTY_BLOB})
        except OSError:
            present = {}
        if needed - {EMPTY_BLOB} <= present.keys():
            self._take(out, classify_blobs(needed, present=present, tip_tree=None, holders={}))
            return out
        fetched: _Fetched | None = None
        if req.tip:
            fetched = await self._fetch_waiting(req, req.tip)
            if fetched.failure is not None and verdict_for(fetched.failure).rate_limited:
                out.bytes_received += fetched.bytes_received
                out.fetches += fetched.fetches
                return self._failed(out, fetched)
            if fetched.failure is not None or fetched.tip_tree is None:
                # The tip cannot be had: not our ref, or a delta base the cache does not hold (an edit of a blob over the limit, or one
                # evicted). What the attempt cost is counted, then the whole head is fetched with no tip.
                out.bytes_received += fetched.bytes_received
                out.fetches += fetched.fetches
                out.tip_failure = fetched.failure.kind if fetched.failure is not None else "no_tree"
                self.git.stats["tip_fallbacks"] = self.git.stats.get("tip_fallbacks", 0) + 1
                fetched = None
        out.tip_used = fetched is not None
        if fetched is None:
            fetched = await self._fetch_waiting(req, None)
            out.full = True
        out.bytes_received += fetched.bytes_received
        out.fetches += fetched.fetches
        if fetched.failure is not None:
            return self._failed(out, fetched)
        classified = await self._classify(req, needed, fetched)
        again: _Fetched | None = None
        if not out.full and classified.lacking > refetch_bound(req.total):
            # Too much unexplained by the tip: one fetch with no tip, into a fresh staging repository, and its absences mean "over".
            again = await self._fetch_waiting(req, None)
            out.full, out.tip_used = True, False
            out.bytes_received += again.bytes_received
            out.fetches += again.fetches
            if again.failure is not None:
                return self._failed(out, again)
            classified = await self._classify(req, needed, again)
        if out.full:
            out.arrived = (again if again is not None else fetched).arrived
        self._take(out, classified)
        return out

    async def _classify(self, req: ContentRequest, needed: set[str], fetched: _Fetched) -> Classified:
        cache = self.git.content
        try:
            present = await cache.present_sizes(req.key, needed - {EMPTY_BLOB})
        except OSError:
            return Classified(unknown=set(needed) - {EMPTY_BLOB})
        holders: dict[str, Holder] = {}
        candidates = tip_candidates(needed, present, fetched.tip_tree)
        if candidates and req.holders is not None:
            holders = await req.holders(candidates)
        return classify_blobs(needed, present=present, tip_tree=fetched.tip_tree, holders=holders)

    @staticmethod
    def _take(out: ContentResult, classified: Classified) -> None:
        out.sizes, out.over, out.unknown, out.uncached = classified.sizes, classified.over, classified.unknown, classified.uncached

    @staticmethod
    def _failed(out: ContentResult, fetched: _Fetched) -> ContentResult:
        out.failure = fetched.failure
        out.rate_limited = fetched.failure is not None and verdict_for(fetched.failure).rate_limited
        return out

    async def _fetch_waiting(self, req: ContentRequest, tip: str | None) -> _Fetched:
        """``_fetch`` again after the waits of the table of "when git cannot be used" for a failure that passes. Every attempt's fetches
        and bytes are counted. A head fetch with a tip that fails as "other" (git cannot complete the thin pack: a delta base is not in
        the cache) is not retried: the same base is missing next time."""
        attempt = 0
        spent = _Fetched()
        while True:
            fetched = await self._fetch(req, tip)
            fetched.bytes_received += spent.bytes_received
            fetched.fetches += spent.fetches
            failure = fetched.failure
            if failure is None:
                return fetched
            verdict = verdict_for(failure)
            waits = git_sync.RATE_LIMIT_WAITS if verdict.rate_limited else git_sync.TRANSIENT_WAITS
            if tip is not None and failure.kind == "other":
                return fetched
            if verdict.action is not git_sync.Action.DEFER or verdict.cause == "stopped" or attempt >= len(waits):
                if verdict.rate_limited:
                    self.git.block_after_rate_limit()
                return fetched
            spent = fetched
            await git_sync._sleep(waits[attempt])
            attempt += 1

    async def _fetch(self, req: ContentRequest, tip: str | None) -> _Fetched:
        """One staging repository: the tip tree-only first when there is one, then the head with the size filter; the head's packs go
        into ``content.git``. The staging repository is removed whatever happens."""
        git = self.git
        cache = git.content
        beat = _Beat()
        stage = layout.staging_dir(git.cache_root, req.key, uuid.uuid4().hex)
        out = _Fetched()
        try:
            stage.mkdir(mode=0o700, parents=True)
            lifecycle.claim(stage)
            work = stage / "repo"
            await run_git(
                [*read_config(work), "init", "--bare", "--quiet", "--object-format=sha1", str(work)],
                env=git_cli.git_env(git.cache_root / ".git-home", reads=True), git_bin=git.git_bin,
            )
            stop = _Stop(git.tombstones, req.key)
            skip: set[str] = set()
            with beat:
                if tip:
                    first = await git.content_runner(req.project_path, beat, filter_spec=TREE_ONLY, tip=None)(work, tip, stop=stop)
                    out.bytes_received += first.bytes_received
                    out.fetches += 1
                    if first.failure is not None or first.filter_ignored:
                        out.failure = first.failure or git_cli.GitFailure("filter_ignored")
                        out.tip_failed = True
                        return out
                    skip = {p[: -len(".idx")] for p in os.listdir(work / "objects" / "pack") if p.endswith(".idx")}
                    out.tip_tree = await self._tip_tree(work, tip)
                    self._share_cache_objects(work, req.key)
                second: FetchResult = await git.content_runner(req.project_path, beat, filter_spec=FILTER_SPEC, tip=tip)(
                    work, req.head_sha, stop=stop,
                )
                out.bytes_received += second.bytes_received
                out.fetches += 1
                if second.failure is not None:
                    out.failure = second.failure
                    return out
                if second.filter_ignored:
                    # The host sent every blob: not a size-filtered fetch, so nothing of it is kept.
                    out.failure = git_cli.GitFailure("filter_ignored")
                    return out
            try:
                out.arrived, _, _ = await cache.admit_staged(req.key, work, members=req.members, skip_packs=skip)
            except OSError as e:
                out.failure = git_cli.GitFailure("other", str(e)[:40] or "admit")
            return out
        except git_sync.ListingError as e:
            out.failure = e.failure
            return out
        except GitDestinationRefused as e:  # no checked address now: no git content, and never an unpinned fetch
            out.failure = git_cli.GitFailure("other", e.cause)
            return out
        finally:
            await asyncio.to_thread(shutil.rmtree, stage, True)

    def _share_cache_objects(self, work: Path, key: RepoKey) -> None:
        """The head is sent as a thin pack: an edited blob as a delta against its old version, which the tip's tree-only pack does not
        hold. ``content.git`` is the staging repository's alternate, so those bases are found there (read only: nothing is written to
        it). A base it lacks (over the limit, or evicted) fails the fetch and the caller goes on with no tip."""
        objects = self.git.content.content_dir(key) / "objects"
        if objects.is_dir():
            info = work / "objects" / "info"
            info.mkdir(parents=True, exist_ok=True)
            (info / "alternates").write_text(f"{objects}\n", "utf-8")

    async def _tip_tree(self, work: Path, tip: str) -> frozenset[str] | None:
        """The blob ids of the tip's tree (a tree-only repository: names and ids only)."""
        git = self.git
        env = git_cli.git_env(git.cache_root / ".git-home", reads=True)
        env["GIT_NO_LAZY_FETCH"] = "1"
        run = await run_git(
            [*read_config(work), f"--git-dir={work}", "ls-tree", "-r", "--object-only", tip],
            env=env, git_bin=git.git_bin,
        )
        if run.returncode != 0:
            return None
        return frozenset(line for line in run.stdout.decode("ascii", "replace").splitlines() if is_sha(line))

    # -- index time ----------------------------------------------------------------------------------------------------
    async def read(self, key: RepoKey, project_path: str, sha: str) -> bytes | None:
        """The blob's bytes from the cache, or ``None`` for a miss. Over the limit raises ``BlobTooLarge`` (nothing is held)."""
        if sha == EMPTY_BLOB:
            return b""
        self.git.remember_path(key, project_path)
        return await self.git.content.read_blob(key, sha, max_bytes=LIMIT)


@dataclass(slots=True)
class _Batch:
    shas: dict[str, asyncio.Future[bool]] = field(default_factory=dict[str, "asyncio.Future[bool]"])
    # Each batch's own: a later batch of the same blob must not lose its size when an earlier one ends.
    sizes: dict[str, int] = field(default_factory=dict[str, int])
    started: bool = False
    lease: Any = None  # the claim on the repository's copy, held until the batch is drained
    first: float = field(default_factory=time.monotonic)
    last: float = field(default_factory=time.monotonic)


class MissBatcher:
    """Index-time misses of one project, fetched together: reads that miss within a moment of each other are one batch.

    A batch of blobs whose stored size is within the limit is fetched by id in chunks (explicit wants ignore the filter, so the stored
    size is what makes them safe). More than the bound of ``refetch_bound`` is one filtered fetch of the synced commit instead: the
    commit the records were built from, whose tree holds every one of them."""

    def __init__(self, content: GitContent) -> None:
        self.content = content
        self._batches: dict[RepoKey, _Batch] = {}
        self._tasks: set[asyncio.Future[None]] = set()
        self._locks: dict[RepoKey, asyncio.Lock] = {}
        self._last_fetch: dict[RepoKey, float] = {}
        self.failures: dict[RepoKey, git_cli.GitFailure] = {}

    async def want(
        self, key: RepoKey, project_path: str, sha: str, *, size: int, synced: Callable[[], Awaitable[tuple[str | None, int]]],
        lease: Any = None,  # noqa: ANN401
    ) -> bool:
        """True when ``sha`` is in the cache after the batch it joined ran. A failure of the batch is in ``failures[key]``.
        ``lease`` (a claim on the repository's copy) is taken over: a batch started by this call holds it until its last chunk is
        fetched, also when the caller stops waiting; a caller that joins a batch gives its own back when its wait ends."""
        batch = self._batches.get(key)
        if batch is None or batch.started:
            batch = _Batch()
            batch.lease, lease = lease, None
            self._batches[key] = batch
            self._tasks.add(task := spawn_in_request(self._run(batch, key, project_path, synced), name="gitlab-git-batch-fetch"))
            task.add_done_callback(self._tasks.discard)
            # A task cancelled before its first step never runs its own ``finally``: the lease goes back when the task is done, however it ended.
            task.add_done_callback(lambda _t, b=batch: b.lease.release() if b.lease is not None else None)
        try:
            batch.last = time.monotonic()
            future = batch.shas.get(sha)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                batch.shas[sha] = future
                batch.sizes[sha] = size
            # Other reads of the same blob wait on this future too: a caller that stops waiting must not cancel it for them.
            return await asyncio.shield(future)
        finally:
            if lease is not None:
                lease.release()

    async def _run(
        self, batch: _Batch, key: RepoKey, project_path: str, synced: Callable[[], Awaitable[tuple[str | None, int]]],
    ) -> None:
        try:
            while True:
                now = time.monotonic()
                wait = min(READ_LINGER_S - (now - batch.last), READ_LINGER_MAX_S - (now - batch.first))
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            batch.started = True
            if self._batches.get(key) is batch:
                del self._batches[key]
            await self._drain(batch, key, project_path, synced)
        finally:
            if self._batches.get(key) is batch:
                del self._batches[key]
            if batch.lease is not None:
                batch.lease.release()  # after the last chunk, and with every caller's answer already set

    async def _drain(
        self, batch: _Batch, key: RepoKey, project_path: str, synced: Callable[[], Awaitable[tuple[str | None, int]]],
    ) -> None:
        sizes = batch.sizes
        shas = list(batch.shas)
        done: set[str] = set()
        failure: git_cli.GitFailure | None = None
        try:
            # One batch of a project at a time: a batch that waited finds what the one before it fetched already in the cache.
            async with self._locks.setdefault(key, asyncio.Lock()):
                done, failure = await self._fetch(key, project_path, shas, {s: sizes.get(s, 0) for s in shas}, synced)
        except Exception as e:
            logger.warning("gitlab.git_content.batch_failed error_class=%s", type(e).__name__)
            failure = git_cli.GitFailure("other", type(e).__name__)
        if failure is None:
            self.failures.pop(key, None)  # an earlier batch's failure no longer describes the project
        else:
            # Every waiter of the batch reads it (none removes it), so none of them falls back to the API after a 429.
            self.failures[key] = failure
            if verdict_for(failure).rate_limited:
                # The account block a refused head fetch arms, armed here for an explicit want too, before any caller is answered.
                self.content.git.block_after_rate_limit()
            # The batch applies a refusal itself: every caller may have stopped waiting. Its own claim goes first (a drop leaves a
            # copy in use), and the copy is marked refused before any caller gets its answer.
            if batch.lease is not None:
                batch.lease.release()
                batch.lease = None
            await self.content.git.drop_if_refused(key, failure)
        for sha, future in batch.shas.items():
            if not future.done():
                future.set_result(sha in done)

    async def _fetch(
        self, key: RepoKey, project_path: str, shas: list[str], sizes: dict[str, int],
        synced: Callable[[], Awaitable[tuple[str | None, int]]],
    ) -> tuple[set[str], git_cli.GitFailure | None]:
        content = self.content
        git = content.git
        cache = git.content
        git.remember_path(key, project_path)
        failure: git_cli.GitFailure | None = None
        everything = list(shas)
        have = await cache.present_sizes(key, shas)
        shas = [s for s in shas if s not in have]
        if not shas:
            return set(have), None
        head, total = await synced()
        now = time.monotonic()
        storm = now - self._last_fetch.get(key, -STORM_WINDOW_S) < STORM_WINDOW_S
        self._last_fetch[key] = now
        if (len(shas) > refetch_bound(total) or storm) and head:
            req = ContentRequest(key, project_path, head, frozenset(shas), total, members={s: [s] for s in shas})
            got = await content._fetch_waiting(req, None)
            git.stats["fetches"] += got.fetches
            git.stats["bytes"] += got.bytes_received
            failure = got.failure
        have = await cache.present_sizes(key, shas)
        rest = [s for s in shas if s not in have]
        if rest and (failure is None or not verdict_for(failure).rate_limited):
            by_id = ChunkPlan(
                -1, tuple(rest), sum(sizes.get(s, 0) for s in rest), sum(sizes.get(s, 0) for s in rest) + _FETCH_DISK_MARGIN,
                known=tuple((s, sizes[s]) for s in rest if sizes.get(s)),
            )
            budget = Budget(disk_bytes=by_id.fsize_bytes * 4, mem_anon_bytes=0, mem_cache_bytes=0, inodes=10_000)
            members = {s: [s] for s in rest}
            async for step in cache.fetch_plan(key, by_id, stop=_Stop(git.tombstones, key), budget=budget, members=members):
                if step.failure is not None:
                    failure = step.failure
            git.stats["fetches"] += 1
        have = await cache.present_sizes(key, everything)
        if all(s in have for s in everything):
            return set(have), None
        return set(have), failure


def clear_tip(**_: object) -> dict[str, object]:
    """The keep-point fields that say there is no tip (a sync point has no field delete)."""
    return {FIELD_TIP: "", FIELD_TIP_DIGEST: ""}
