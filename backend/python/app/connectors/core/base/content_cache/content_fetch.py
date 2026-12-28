"""Blob content from git smart HTTP: chunked blob-by-sha fetches into a per-repo ``content.git``, and its read server.

- A chunk is one ``git fetch --stdin`` of explicit blob shas (no ``--filter``) into a fresh, non-promisor staging
  repo; its pack files then move into ``content.git``. Presence and sizes are read only in ``content.git``
  (``show-index`` of the chunk's index, ``cat-file --batch-check``), never in a promisor repository.
- ``fetch_plan`` resolves a plan: a disk breach or a refused want list halves the chunk, a sha the host calls "not our
  ref" is dropped to REST and the rest retried once, and a blob absent after a good fetch goes to REST by sha. A chunk
  killed for time is retried once, then halved while its first byte is late; what still stalls is deferred to the next
  sync, never sent to REST. It never calls a blob oversized: sizes are measured here and judged by the caller.
- Every pack has a ``pack-*.members`` manifest (sha to record ids) so a later run can evict it without its own index.
- One ``cat-file --batch`` server per ``content.git``, restarted after an eviction because an unlinked pack stays
  mapped until its reader closes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.git_host import is_unauthorized
from app.connectors.core.base.content_cache.git_spawn import (
    DEFAULT_BASIC_USER,
    FetchObservation,
    RunResult,
    UnsafeRepository,
    assert_readable,
    fetch_config,
    fetch_env,
    fsck_args,
    is_sha,
    not_our_ref_sha,
    reached_file_limit,
    read_config,
    run_git,
    spawn_argv,
    tree_size,
)
from app.connectors.core.base.content_cache.size_budget import (
    BootstrapRss,
    ChunkPlan,
    RssLedger,
    RssPricer,
    effective_cpus,
    halve,
)
from app.connectors.core.base.content_cache.types import Budget, RepoKey
from harness_core.repos.git_cli import GitFailure, classify_failure, git_env, kill_group

if TYPE_CHECKING:
    from pathlib import Path

    from app.connectors.core.base.content_cache.lifecycle import StopSignal

_PACK_PARTS: Final = (".pack", ".rev", ".idx")  # a pack is visible to git only through its .idx: moved last
MEMBERS_SUFFIX: Final = ".members"
# A refused want list: the host's limit on the request body.
_REFUSED_WANTS: Final = frozenset({"400", "413"})
# First-byte kills in a row (no fetch finished between them) after which a plan stops: the same-size retry and one halving of
# it, so a silent host costs a bounded number of waits per sync.
MAX_FIRST_BYTE_KILLS: Final = 4


@dataclass(slots=True)
class FirstByteKills:
    """First-byte kills in a row with no finished fetch between them. One count spans every plan of a repository's sync, so
    MAX_FIRST_BYTE_KILLS bounds the sync, not each plan."""

    count: int = 0


class BlobTooLarge(Exception):
    """The blob is larger than the reader was willing to take; ``size`` is its measured size. Nothing of it was kept."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


@dataclass(frozen=True, slots=True)
class GitRemote:
    """Where and how to fetch one repository. ``url`` is ``https://...`` (a test seam may inject another host)."""

    url: str
    token: str | None = field(default=None, repr=False)  # never in a log line or a traceback
    user: str = DEFAULT_BASIC_USER  # the Basic user the token is sent under (the host's ``GitHost.basic_user``)
    resolve: tuple[str, ...] = ()  # ``http.curloptResolve`` entries: the checked addresses git may connect to (see ``fetch_config``)


RemoteFor = Callable[[RepoKey], Awaitable[GitRemote]]


@dataclass(frozen=True, slots=True)
class ChunkResult:
    fetched: int
    missing: tuple[str, ...]  # wanted, fetch succeeded, absent afterwards: absent_after_fetch, never "oversized"
    bytes_received: int
    failure: GitFailure | None
    # Measured in content.git by cat-file --batch-check.
    sizes: Mapping[str, int] = field(default_factory=dict[str, int])
    # "not our ref": dropped from the chunk, to REST by sha.
    not_our_ref: tuple[str, ...] = ()
    # Members given up on after a second "not our ref": a fresh listing at the next sync decides them.
    deferred: tuple[str, ...] = ()
    packs: tuple[str, ...] = ()
    # What admitting ``packs`` added to content.git, net of files it replaced: bytes and files of every part and manifest.
    disk_bytes: int = 0
    disk_files: int = 0


@dataclass(frozen=True, slots=True)
class PackMembers:
    pack: str  # "pack-<hash>"
    shas: tuple[str, ...]
    record_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Resolved:
    """One settled part of a plan. ``present``: in content.git with the measured ``sizes``; ``rest``: per-file REST
    decides; ``deferred``: left to a fresh listing at the next sync."""

    disposition: str  # "present" | "rest" | "deferred" | "admission" (memory was not admitted: nothing was fetched)
    shas: tuple[str, ...]
    sizes: Mapping[str, int]
    plan: ChunkPlan
    # "ok", "below_floor", "absent_after_fetch", "not_our_ref", "disk_singleton", "failed", "not_our_ref_again", "stalled",
    # "silent" (the host was silent MAX_FIRST_BYTE_KILLS times running: the caller defers its other plans of this sync too)
    reason: str
    failure: GitFailure | None = None
    want_ceiling: int | None = None


class ContentCache:
    def __init__(
        self,
        cache_dir: Path,
        remote_for: RemoteFor,
        *,
        git_bin: str = "git",
        ca_file: str | None = None,
        on_spawn: Callable[[Path, int], None] | None = None,
        on_end: Callable[[Path], Awaitable[None]] | None = None,
        ledger: RssLedger | None = None,
        rss: RssPricer | None = None,
        threads: int | None = None,
        observer: Callable[[FetchObservation], None] | None = None,
        liveness: Callable[[ChunkPlan], tuple[float | None, float | None]] | None = None,
        on_stall: Callable[[ChunkPlan], None] | None = None,
        on_retry_end: Callable[[ChunkPlan], None] | None = None,
        tick_s: float = 0.25,
        server_timeout_s: float | Callable[[], float] = 30.0,
        classify: Callable[..., GitFailure] = classify_failure,
        refresh_token: Callable[[str | None], Awaitable[str | None]] | None = None,
    ) -> None:
        """``classify``: the host's failure classifier. ``refresh_token``: renews the token after a 401 (given the token the
        refused fetch ran with); the chunk is fetched once more with the token it returns, and a second 401 stands."""
        self._classify = classify
        self._refresh = refresh_token
        self.cache_dir = cache_dir
        self._remote_for = remote_for
        self._git = git_bin
        self._ca = ca_file
        self._on_spawn = on_spawn
        self._on_end = on_end
        self._ledger = ledger
        self._rss = rss or BootstrapRss()
        self._observer = observer
        self._liveness = liveness
        self._on_stall = on_stall
        self._on_retry_end = on_retry_end
        self._threads = threads or effective_cpus()
        self._tick = tick_s
        self._server_timeout = server_timeout_s  # seconds, or a callable giving the limit of the moment
        self._chunks: dict[tuple[RepoKey, int], list[str]] = {}
        self._servers: dict[RepoKey, _Server] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._locks: dict[RepoKey, asyncio.Lock] = {}
        self.server_restarts = 0
        home = cache_dir / ".git-home"
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._home = home

    # -- repositories -------------------------------------------------------------------------------------------
    def content_dir(self, key: RepoKey) -> Path:
        return layout.content_dir(self.cache_dir, key)

    async def _read(self, git_dir: Path, args: Sequence[str], *, stdin: bytes | None = None) -> RunResult:
        """A command that only reads ``git_dir``: no transport, no token, never in a promisor repository."""
        assert_readable(git_dir)
        return await run_git(
            [*read_config(git_dir), f"--git-dir={git_dir}", *args],
            env=git_env(self._home, reads=True),
            stdin=stdin,
            git_bin=self._git,
        )

    async def _init(self, git_dir: Path) -> None:
        if (git_dir / "HEAD").exists():
            return
        git_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = await run_git(
            [*read_config(git_dir), "init", "--bare", "-q", str(git_dir)],
            env=git_env(self._home, reads=True),
            git_bin=self._git,
        )
        if result.returncode != 0:
            raise OSError("git init failed")

    # -- fetching -------------------------------------------------------------------------------------------------
    async def fetch_chunk(
        self,
        key: RepoKey,
        plan: ChunkPlan,
        *,
        stop: StopSignal,
        budget: Budget,
        members: Mapping[str, Sequence[str]] | None = None,
        limits: tuple[float | None, float | None] | None = None,
        observe: bool = True,
    ) -> ChunkResult:
        """One chunk of ``plan.shas`` into ``content.git``; a failure is in the result, not raised. ``observe=False``: the
        fetch teaches the observer nothing (a few blobs fetched for one read would skew rates learned from sync chunks)."""
        wanted = tuple(dict.fromkeys(plan.shas))
        if any(not is_sha(sha) for sha in wanted):
            raise ValueError("a want is not a 40-hex object name")
        if not wanted:
            return ChunkResult(0, (), 0, None)
        remote = await self._remote_for(key)
        content = self.content_dir(key)
        await self._init(content)
        remaining = wanted
        dropped: list[str] = []
        if limits is None and self._liveness is not None:
            limits = self._liveness(plan)
        observer = self._observer if observe else None
        for attempt in (1, 2):
            ticket = None
            if self._ledger is not None:
                expected = self._rss.expected(len(remaining), plan.largest)  # the cursor's own pricing of the chunk
                ticket = self._ledger.admit(expected, available=budget.mem_anon_bytes + budget.mem_committed)
                if ticket is None:
                    # "alone": nothing else holds memory, so the refusal is permanent for a chunk this size (it is split,
                    # then sent to REST); "busy": others hold it, which passes (wait or defer).
                    held = self._ledger.committed()
                    return ChunkResult(0, (), 0, GitFailure("admission", "busy" if held else "alone"), not_our_ref=tuple(dropped))
            try:
                outcome = await self._fetch_once(key, remote, remaining, plan, stop, members, limits, ticket, observer)
                if self._refresh is not None and is_unauthorized(outcome.failure):
                    try:
                        fresh = await self._refresh(remote.token)
                    except Exception:
                        fresh = None
                    if fresh and fresh != remote.token:
                        remote = replace(remote, token=fresh)
                        outcome = await self._fetch_once(key, remote, remaining, plan, stop, members, limits, ticket, observer)
            finally:
                if ticket is not None and self._ledger is not None:
                    self._ledger.release(ticket)
            if outcome.failure is None and outcome.run is not None and observer is not None:
                observer(
                    FetchObservation.of(
                        "chunk", outcome.run, received=outcome.result.bytes_received,
                        blob_bytes=sum(outcome.result.sizes.values()), objects=len(remaining), units=len(remaining),
                        largest=max(outcome.result.sizes.values(), default=0),
                        blob_p99=_p99(list(outcome.result.sizes.values())),
                    )
                )
            if outcome.failure is None or outcome.failure.kind != "not_our_ref":
                return _merged(outcome, dropped, ())
            bad = outcome.bad_sha
            if attempt == 2 or bad is None or bad not in remaining:
                return _merged(
                    ChunkResult(0, (), 0, outcome.failure, deferred=remaining), dropped, remaining
                )
            dropped.append(bad)
            remaining = tuple(s for s in remaining if s != bad)
            if not remaining:
                return ChunkResult(0, (), 0, None, not_our_ref=tuple(dropped))
        raise AssertionError("unreachable")

    async def _fetch_once(
        self,
        key: RepoKey,
        remote: GitRemote,
        wanted: tuple[str, ...],
        plan: ChunkPlan,
        stop: StopSignal,
        members: Mapping[str, Sequence[str]] | None,
        limits: tuple[float | None, float | None] | None,
        ticket: str | None = None,
        observer: Callable[[FetchObservation], None] | None = None,
    ) -> _Once:
        staging = layout.staging_dir(self.cache_dir, key, uuid.uuid4().hex)
        try:
            await self._init(staging)
            args = [
                *fetch_config(staging, remote.url, threads=self._threads, ca_file=self._ca, resolve=remote.resolve),
                *fsck_args(),
                f"--git-dir={staging}",
                "fetch",
                "--stdin",
                "--no-tags",
                "--no-write-fetch-head",
                "--progress",
                "--recurse-submodules=no",
                "origin",
            ]
            run = await run_git(
                args,
                env=fetch_env(self._home, remote.url, remote.token, remote.user),
                stdin=("\n".join(wanted) + "\n").encode(),
                fsize_bytes=plan.fsize_bytes or None,
                stop=lambda: stop.reason() is not None,
                tick_s=self._tick,
                first_byte_s=limits[0] if limits else None,
                deadline_s=limits[1] if limits else None,
                progress_of=lambda: tree_size(staging / "objects"),
                on_spawn=lambda pid: self._spawned(staging, pid, ticket),
                git_bin=self._git,
                sample_memory=observer is not None,
            )
            if run.stopped or stop.reason() is not None:  # a stop after git exited: nothing is admitted into content.git
                return _Once(ChunkResult(0, (), 0, GitFailure("stopped")))
            if run.stalled:
                if run.stall == "deadline" and observer is not None:
                    # a kill at the deadline is a rate sample (bytes received over the run): see ``observe_fetch``
                    observer(
                        FetchObservation.of(
                            "chunk", run, received=run.progress_bytes, units=len(wanted), killed=True,
                            expected_bytes=float(limits[2]) if limits and len(limits) > 2 else 0.0,
                        )
                    )
                return _Once(ChunkResult(0, (), 0, GitFailure("stalled", run.stall)))
            if run.returncode != 0:
                failure = self._classify(
                    run.stderr,
                    run.returncode,
                    hit_file_limit=bool(plan.fsize_bytes) and reached_file_limit(staging, plan.fsize_bytes),
                )
                return _Once(ChunkResult(0, (), 0, failure), not_our_ref_sha(run.stderr))
            admitted = await self._admit_packs(key, staging, wanted, plan, members)
            admitted.run = run
            return admitted
        finally:
            try:
                if self._on_end is not None:
                    await self._on_end(staging)  # whoever beats the folder's owner file stops before it is removed
            finally:
                await asyncio.to_thread(shutil.rmtree, staging, True)

    def _spawned(self, staging: Path, pid: int, ticket: str | None) -> None:
        """A git command of this fetch started: its group is what the memory ledger counts as the commitment taken."""
        if self._ledger is not None and ticket is not None:
            self._ledger.attach(ticket, pid)
        if self._on_spawn is not None:
            self._on_spawn(staging, pid)

    async def _admit_packs(
        self,
        key: RepoKey,
        staging: Path,
        wanted: tuple[str, ...],
        plan: ChunkPlan,
        members: Mapping[str, Sequence[str]] | None,
    ) -> _Once:
        pack_dir = staging / "objects" / "pack"
        indexes = sorted(p for p in os.listdir(pack_dir) if p.endswith(".idx")) if pack_dir.is_dir() else []
        loose = any(len(name) == 2 for name in os.listdir(staging / "objects"))
        if loose:
            return _Once(ChunkResult(0, (), 0, GitFailure("other", "loose_objects")))
        content = self.content_dir(key) / "objects" / "pack"
        try:
            content.mkdir(exist_ok=True)
        except FileNotFoundError:
            # content.git was removed during the fetch (its connector was deleted and swept): never made again here
            return _Once(ChunkResult(0, (), 0, GitFailure("other", "content_gone")))
        moved: list[str] = []
        received = 0
        fetched = 0
        disk_bytes = disk_files = 0
        for idx in indexes:
            listed = await self._read(staging, ["show-index"], stdin=(pack_dir / idx).read_bytes())
            if listed.returncode != 0:
                return _Once(ChunkResult(0, (), 0, GitFailure("other", "show_index")))
            shas = [line.split()[1] for line in listed.stdout.decode("ascii", "replace").splitlines() if line.strip()]
            fetched += len(shas)
            base = idx[: -len(".idx")]
            received += (pack_dir / f"{base}.pack").stat().st_size
            wanted_here = set(wanted)
            manifest = {s: list((members or {}).get(s, ())) for s in shas if s in wanted_here}
            manifest_path = content / f"{base}{MEMBERS_SUFFIX}"
            targets = [content / f"{base}{suffix}" for suffix in (*_PACK_PARTS, MEMBERS_SUFFIX)]
            before = _footprint_of(targets)  # the same objects make the same pack: one may be there already
            _write_json(manifest_path, {"version": 1, "members": merged_members(manifest_path, manifest)})
            for suffix in _PACK_PARTS:
                part = pack_dir / f"{base}{suffix}"
                if part.exists():
                    os.replace(part, content / part.name)
            after = _footprint_of(targets)
            disk_bytes += after[0] - before[0]
            disk_files += after[1] - before[1]
            moved.append(base)
        if plan.index >= 0:  # a read's own fetch (index -1) is no sync chunk: its packs go by their manifests
            self._chunks.setdefault((key, plan.index), []).extend(moved)
        checked = await self._read(
            self.content_dir(key),
            ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            stdin=("\n".join(wanted) + "\n").encode(),
        )
        if checked.returncode != 0:
            # Exit status, not stderr text, says the answer cannot be trusted: nothing is claimed present.
            return _Once(ChunkResult(
                fetched, wanted, received, GitFailure("other", "batch_check"), packs=tuple(moved), disk_bytes=disk_bytes,
                disk_files=disk_files,
            ))
        sizes: dict[str, int] = {}
        for line in checked.stdout.decode("ascii", "replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] == "blob" and parts[0] in wanted:
                sizes[parts[0]] = int(parts[2])
        missing = tuple(s for s in wanted if s not in sizes)
        return _Once(ChunkResult(
            fetched, missing, received, None, sizes=sizes, packs=tuple(moved), disk_bytes=disk_bytes, disk_files=disk_files,
        ))

    async def fetch_plan(
        self,
        key: RepoKey,
        plan: ChunkPlan,
        *,
        stop: StopSignal,
        budget: Budget,
        members: Mapping[str, Sequence[str]] | None = None,
        limits: tuple[float | None, float | None] | None = None,
        kills: FirstByteKills | None = None,
    ) -> AsyncGenerator[Resolved, None]:
        """Settles every member of ``plan``: yields ``present`` parts (in ``content.git``, sizes measured), ``rest``
        parts (per-file REST) and ``deferred`` parts. Never raises for size. ``kills`` carries the first-byte kill count
        from the sync's earlier plans (a fresh count without it)."""
        if plan.below_floor:
            yield Resolved("rest", plan.shas, {}, plan, "below_floor")
            return
        queue = [plan]
        retried: set[tuple[str, ...]] = set()
        ceiling: int | None = None
        streak = kills if kills is not None else FirstByteKills()

        def count(result: ChunkResult) -> None:
            failure = result.failure
            if failure is not None and failure.kind == "stalled" and failure.detail == "first_byte":
                streak.count += 1
            elif not (failure is not None and failure.kind == "admission" and not result.not_our_ref):
                streak.count = 0  # the host answered; a memory refusal with no answer before it never reached the host

        while queue:
            part = queue.pop(0)
            result = await self.fetch_chunk(key, part, stop=stop, budget=budget, members=members, limits=limits)
            count(result)
            if result.failure is not None and result.failure.kind == "stalled" and part.shas not in retried and streak.count < MAX_FIRST_BYTE_KILLS:
                # A fetch killed at its first-byte limit or its deadline is fetched again once, with the limits
                # that kill taught (``on_stall``).
                retried.add(part.shas)
                if self._on_stall is not None:
                    self._on_stall(part)
                    limits = None  # re-derived by the liveness callback with what the kill taught
                result = await self.fetch_chunk(key, part, stop=stop, budget=budget, members=members, limits=limits)
                count(result)
                if self._on_retry_end is not None:
                    self._on_retry_end(part)  # the retry ended, finished or killed: what the kill taught is spent
            if result.not_our_ref:
                yield Resolved("rest", result.not_our_ref, {}, part, "not_our_ref")
            failure = result.failure
            if failure is None:
                present = tuple(s for s in part.shas if s in result.sizes)
                if present:
                    yield Resolved("present", present, result.sizes, part, "ok")
                if result.missing:
                    yield Resolved("rest", result.missing, {}, part, "absent_after_fetch")
                continue
            if result.deferred:
                yield Resolved("deferred", result.deferred, {}, part, "not_our_ref_again", failure)
                continue
            gone = set(result.not_our_ref)
            shas = tuple(s for s in part.shas if s not in gone)
            retry = ChunkPlan(
                part.index, shas, part.est_bytes, part.fsize_bytes, False, part.unknown,
                tuple((s, v) for s, v in part.known if s in set(shas)), part.floor,
            )
            refused = failure.kind == "http_status" and failure.detail in _REFUSED_WANTS
            alone = failure.kind == "admission" and failure.detail == "alone"
            if failure.kind in {"disk", "memory"} or refused or alone:
                if refused:
                    ceiling = max(1, len(retry.shas) // 2)
                halves = halve(retry)
                if halves is None:
                    yield Resolved("rest", retry.shas, {}, retry, "disk_singleton", failure, ceiling)
                else:
                    queue[:0] = list(halves)
                continue
            if failure.kind == "stopped":
                yield Resolved("deferred", retry.shas, {}, retry, "stopped", failure)
                return
            if failure.kind == "admission":
                # A memory squeeze is not a reason to send blobs to per-file REST: the caller waits or defers.
                yield Resolved("admission", retry.shas, {}, retry, "not_admitted", failure)
                continue
            if failure.kind == "stalled":
                # A late first byte is the server building a pack in time proportional to its wants: half the wants, half the
                # wait. A host silent MAX_FIRST_BYTE_KILLS times running, a single blob, or a fetch killed at its deadline is
                # left to the next sync: a stall says nothing about any one file, so nothing goes to per-file REST for it.
                if failure.detail == "first_byte" and streak.count < MAX_FIRST_BYTE_KILLS and (halves := halve(retry)) is not None:
                    queue[:0] = list(halves)
                    continue
                silent = streak.count >= MAX_FIRST_BYTE_KILLS
                yield Resolved("deferred", retry.shas, {}, retry, "silent" if silent else "stalled", failure)
                if silent:
                    for rest_of in queue:
                        yield Resolved("deferred", rest_of.shas, {}, rest_of, "silent", failure)
                    return
                continue
            yield Resolved("rest", retry.shas, {}, retry, "failed", failure)

    # -- a commit fetched with a size filter ---------------------------------------------------------------------
    async def present_sizes(self, key: RepoKey, shas: Iterable[str]) -> dict[str, int]:
        """The size of each of ``shas`` that ``content.git`` holds as a blob (``cat-file --batch-check``, never a promisor
        repository); a sha it does not hold is not in the answer. A failed check raises: absent is not "unknown"."""
        wanted = tuple(dict.fromkeys(s for s in shas if is_sha(s)))
        content = self.content_dir(key)
        if not wanted or not (content / "HEAD").exists():
            return {}
        checked = await self._read(
            content, ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            stdin=("\n".join(wanted) + "\n").encode(),
        )
        if checked.returncode != 0:
            raise OSError("batch_check")
        sizes: dict[str, int] = {}
        for line in checked.stdout.decode("ascii", "replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] == "blob":
                sizes[parts[0]] = int(parts[2])
        return sizes

    async def admit_staged(
        self, key: RepoKey, staging: Path, *, members: Mapping[str, Sequence[str]] | None = None,
        skip_packs: Collection[str] = (),
    ) -> tuple[frozenset[str], tuple[str, ...], int]:
        """Moves the packs a size-filtered fetch wrote in ``staging`` (a promisor repository: it is only ever read by file) into
        ``content.git``, with a ``.members`` manifest each (the sha to its files), and returns ``(shas of every object in them,
        the pack names, bytes)``. The packs in ``skip_packs`` (an earlier, tree-only fetch into the same staging directory)
        stay. Only ``.pack``, ``.rev`` and ``.idx`` move: ``content.git`` stays a repository that never fetches lazily."""
        pack_dir = staging / "objects" / "pack"
        indexes = sorted(
            p for p in os.listdir(pack_dir) if p.endswith(".idx") and p[: -len(".idx")] not in skip_packs
        ) if pack_dir.is_dir() else []
        if any(len(name) == 2 for name in os.listdir(staging / "objects")):
            raise OSError("loose_objects")
        content = self.content_dir(key)
        await self._init(content)
        target = content / "objects" / "pack"
        try:
            target.mkdir(exist_ok=True)
        except FileNotFoundError:
            raise OSError("content_gone") from None
        arrived: set[str] = set()
        moved: list[str] = []
        received = 0
        for idx in indexes:
            # Outside a repository git 2.47 (Debian 13) segfaults in show-index unless it is told the hash; staging is always sha1.
            listed = await run_git(
                ["show-index", "--object-format=sha1"], env=git_env(self._home, reads=True), stdin=(pack_dir / idx).read_bytes(),
                git_bin=self._git,
            )
            if listed.returncode != 0:
                raise OSError("show_index")
            shas = [line.split()[1] for line in listed.stdout.decode("ascii", "replace").splitlines() if line.strip()]
            arrived.update(shas)
            base = idx[: -len(".idx")]
            received += (pack_dir / f"{base}.pack").stat().st_size
            manifest = {s: list((members or {}).get(s, ())) for s in shas if s in (members or {})}
            manifest_path = target / f"{base}{MEMBERS_SUFFIX}"
            _write_json(manifest_path, {"version": 1, "members": merged_members(manifest_path, manifest)})
            for suffix in _PACK_PARTS:  # the index last: git sees a pack only through it
                part = pack_dir / f"{base}{suffix}"
                if part.exists():
                    os.replace(part, target / part.name)
            moved.append(base)
        return frozenset(arrived), tuple(moved), received


    # -- eviction -----------------------------------------------------------------------------------------------
    def pack_members(self, key: RepoKey) -> list[PackMembers]:
        """Every pack of ``content.git`` with its manifest: what a later run reads to evict packs of earlier chunks."""
        pack_dir = self.content_dir(key) / "objects" / "pack"
        found: list[PackMembers] = []
        if not pack_dir.is_dir():
            return found
        for name in sorted(os.listdir(pack_dir)):
            if not name.endswith(MEMBERS_SUFFIX):
                continue
            try:
                data = json.loads((pack_dir / name).read_text("utf-8"))["members"]
            except (OSError, ValueError, KeyError):
                continue
            found.append(
                PackMembers(
                    name[: -len(MEMBERS_SUFFIX)], tuple(data), tuple(sorted({r for ids in data.values() for r in ids}))
                )
            )
        return found

    async def evict(self, key: RepoKey, chunk: int) -> None:
        await self.evict_packs(key, self._chunks.pop((key, chunk), []))

    async def evict_packs(self, key: RepoKey, names: Sequence[str]) -> None:
        pack_dir = self.content_dir(key) / "objects" / "pack"
        for base in names:
            if not re.fullmatch(r"pack-[0-9a-f]{40,64}", base):
                raise ValueError("not a pack name")
            for suffix in (".idx", ".rev", ".pack", MEMBERS_SUFFIX):  # the index first: git stops seeing the pack
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(pack_dir / f"{base}{suffix}")
        await self.restart_server(key)

    def unlinked_mapped_bytes(self, key: RepoKey) -> int:
        """Bytes of deleted pack files the key's cat-file server still maps: they count as used until it restarts."""
        server = self._servers.get(key)
        if server is None:
            return 0
        return _deleted_pack_bytes(server.process.pid)

    # -- serving ----------------------------------------------------------------------------------------------------
    async def read_blob(self, key: RepoKey, sha: str, *, max_bytes: int | None = None) -> bytes | None:
        """The blob's bytes, or ``None`` for a miss (absent, wrong bytes, or a server that died): the caller falls
        back to REST. The bytes are hashed against ``sha`` before they are returned. A blob over ``max_bytes`` raises
        ``BlobTooLarge`` with its size, read past in blocks and never held in memory."""
        if not is_sha(sha):
            return None
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            try:
                server = await self._server(key)
            except (OSError, UnsafeRepository):
                return None
            try:
                return await asyncio.wait_for(
                    server.read(sha, max_bytes), self._server_timeout() if callable(self._server_timeout) else self._server_timeout
                )
            except BlobTooLarge:
                raise
            except (TimeoutError, asyncio.IncompleteReadError, BrokenPipeError, ConnectionError, ValueError):
                self._drop_server(key)
                return None
            except BaseException:
                # an outer cancel in the middle of a read leaves an answer unread in the pipe: the next caller would take it
                # for its own, so the server goes
                self._drop_server(key)
                raise

    async def _server(self, key: RepoKey) -> _Server:
        server = self._alive(key)
        if server is not None:
            return server
        content = self.content_dir(key)
        if not (content / "HEAD").exists():
            raise FileNotFoundError("no content repository")
        assert_readable(content)
        process = await asyncio.create_subprocess_exec(
            *spawn_argv(
                [*read_config(content), f"--git-dir={content}", "cat-file", "--batch"], git_bin=self._git, fsize_bytes=0
            ),
            env=git_env(self._home, reads=True),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        server = _Server(process)
        self._servers[key] = server
        return server

    def _alive(self, key: RepoKey) -> _Server | None:
        server = self._servers.get(key)
        if server is not None and server.process.returncode is None:
            return server
        self._servers.pop(key, None)
        return None

    def _drop_server(self, key: RepoKey) -> asyncio.Future[None] | None:
        server = self._servers.pop(key, None)
        if server is None:
            return None
        kill_group(server.process.pid)
        task = asyncio.ensure_future(server.aclose())  # reaped and its pipes closed in the background
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    async def restart_server(self, key: RepoKey) -> None:
        if key not in self._servers:
            return
        # The server stays tracked until the lock is held (a cancel while waiting leaves it to close()); once it is killed, its
        # clean-up is tracked in ``_closing`` even if this wait is cancelled.
        async with self._locks.setdefault(key, asyncio.Lock()):
            closing = self._drop_server(key)
            if closing is None:
                return
            await asyncio.shield(closing)
        self.server_restarts += 1

    async def trim_servers(self, at_most: int, *, keep: RepoKey | None = None) -> None:
        """Stops the oldest object servers until at most ``at_most`` run (``keep``'s stays): one is started per repository read,
        and a process that reads many repositories must not keep one for each."""
        for key in [k for k in self._servers if k != keep][: max(0, len(self._servers) - at_most)]:
            await self.restart_server(key)

    async def close(self) -> None:
        for key in list(self._servers):
            await self.restart_server(key)
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)


@dataclass(slots=True)
class _Once:
    result: ChunkResult
    bad_sha: str | None = None
    run: RunResult | None = None

    @property
    def failure(self) -> GitFailure | None:
        return self.result.failure


class _Server:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def aclose(self) -> None:
        """Waits for the process and closes its pipes: a transport whose stdin is left open is closed by its destructor,
        which can run after the event loop is gone."""
        with contextlib.suppress(ProcessLookupError):
            await self.process.wait()
        stdin = self.process.stdin
        if stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                stdin.close()
                await stdin.wait_closed()
        # stdout is still open on this side: close the transport itself now (by its destructor it would be closed after the loop)
        with contextlib.suppress(Exception):
            self.process._transport.close()  # type: ignore[attr-defined]

    @staticmethod
    async def _skip(stdout: asyncio.StreamReader, count: int) -> None:
        """Reads ``count`` bytes and drops them: the stream stays in step, the bytes are not kept."""
        while count:
            count -= len(await stdout.readexactly(min(count, 1 << 16)))

    async def read(self, sha: str, max_bytes: int | None = None) -> bytes | None:
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        stdin.write(f"{sha}\n".encode())
        await stdin.drain()
        header = (await stdout.readline()).split()
        if not header:
            raise ConnectionError("server closed")
        if len(header) == 2 and header[1] == b"missing":
            if header[0].decode("ascii", "replace") != sha:
                raise ValueError("unexpected answer")  # a stale answer of an earlier read: out of step
            return None
        if len(header) != 3 or header[0].decode("ascii", "replace") != sha:
            raise ValueError("unexpected answer")
        size = int(header[2])
        if header[1] != b"blob" or (max_bytes is not None and size > max_bytes):
            # whatever the type, an object the caller will not take is read past in blocks, never into memory: a small compressed
            # object a host names as a file can inflate to any size, and the size is the host's word
            await self._skip(stdout, size + 1)
            if header[1] == b"blob":
                raise BlobTooLarge(size)
            return None
        body = await stdout.readexactly(size + 1)
        data = body[:-1]
        if hashlib.sha1(b"blob %d\0" % size + data, usedforsecurity=False).hexdigest() != sha:
            return None
        return data


def _merged(once: _Once | ChunkResult, dropped: Sequence[str], deferred: Sequence[str]) -> ChunkResult:
    result = once.result if isinstance(once, _Once) else once
    return replace(result, not_our_ref=tuple(dropped), deferred=result.deferred or tuple(deferred))


def _p99(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]


def merged_members(path: Path, fresh: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """The manifest of a pack that may already be in ``content.git`` (the same objects make the same pack): the record ids that were
    outstanding for it stay, the new ones are added. Replacing them would let an eviction pass treat the pack as unused while
    a record that still has to read it has not finished."""
    merged: dict[str, list[str]] = {sha: list(ids) for sha, ids in fresh.items()}
    try:
        old = json.loads(path.read_text("utf-8"))["members"]
    except (OSError, ValueError, KeyError, TypeError):
        return merged
    if isinstance(old, dict):
        for sha, ids in old.items():
            if isinstance(sha, str) and isinstance(ids, list):
                known = merged.setdefault(sha, [])
                known.extend(i for i in ids if isinstance(i, str) and i not in known)
    return merged


def _footprint_of(paths: Iterable[Path]) -> tuple[int, int]:
    """Bytes and count of those of ``paths`` that exist."""
    total = files = 0
    for path in paths:
        try:
            total += path.stat().st_size
        except FileNotFoundError:
            continue
        files += 1
    return total, files


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data), "utf-8")
    os.replace(tmp, path)


def _deleted_pack_bytes(pid: int) -> int:
    """Sum of the mapped sizes of ``(deleted)`` ``*.pack`` files in ``/proc/<pid>/maps`` (one count per distinct file)."""
    seen: dict[str, int] = {}
    try:
        with open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.rstrip().endswith("(deleted)") and ".pack" in line:
                    fields = line.split()
                    lo, hi = (int(x, 16) for x in fields[0].split("-"))
                    seen[fields[5]] = seen.get(fields[5], 0) + (hi - lo)
    except OSError:
        return 0
    return sum(seen.values())
