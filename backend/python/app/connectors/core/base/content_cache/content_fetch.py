"""Blob content from git smart HTTP: chunked blob-by-sha fetches into a per-repo ``content.git``, and its read server.

- A chunk is one ``git fetch --stdin`` of explicit blob shas (no ``--filter``) into a fresh, non-promisor staging
  repo; its pack files then move into ``content.git``. Presence and sizes are read only in ``content.git``
  (``show-index`` of the chunk's index, ``cat-file --batch-check``), never in a promisor repository.
- ``fetch_plan`` resolves a plan: a disk breach or a refused want list halves the chunk, a sha the host calls "not our
  ref" is dropped to REST and the rest retried once, and a blob absent after a good fetch goes to REST by sha. It
  never calls a blob oversized: sizes are measured here and judged by the caller.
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
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.git_spawn import (
    FSIZE_BLOCK,
    RunResult,
    UnsafeRepository,
    assert_readable,
    classify,
    fetch_config,
    fetch_env,
    fsck_args,
    is_sha,
    not_our_ref_sha,
    read_config,
    run_git,
    spawn_argv,
    ulimit_blocks,
)
from app.connectors.core.base.content_cache.size_budget import (
    BootstrapRss,
    ChunkPlan,
    RssLedger,
    RssPricer,
    effective_cpus,
    halve,
)
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from harness_core.repos.git_cli import GitFailure, git_env, kill_group

if TYPE_CHECKING:
    from pathlib import Path

_PACK_PARTS: Final = (".pack", ".rev", ".idx")  # a pack is visible to git only through its .idx: moved last
MEMBERS_SUFFIX: Final = ".members"
# A refused want list: the host's limit on the request body.
_REFUSED_WANTS: Final = frozenset({"400", "413"})


class StopSignal(Protocol):
    def reason(self) -> StopReason | None: ...


@dataclass(frozen=True, slots=True)
class GitRemote:
    """Where and how to fetch one repository. ``url`` is ``https://...`` (a test seam may inject another host)."""

    url: str
    token: str | None = None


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


@dataclass(frozen=True, slots=True)
class PackMembers:
    pack: str  # "pack-<hash>"
    shas: tuple[str, ...]
    record_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Resolved:
    """One settled part of a plan. ``present``: in content.git with the measured ``sizes``; ``rest``: per-file REST
    decides; ``deferred``: left to a fresh listing at the next sync."""

    disposition: str  # "present" | "rest" | "deferred"
    shas: tuple[str, ...]
    sizes: Mapping[str, int]
    plan: ChunkPlan
    reason: str  # "ok", "below_floor", "absent_after_fetch", "not_our_ref", "disk_singleton", "failed", "not_our_ref_again"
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
        ledger: RssLedger | None = None,
        rss: RssPricer | None = None,
        threads: int | None = None,
        tick_s: float = 0.25,
        server_timeout_s: float = 30.0,
    ) -> None:
        self.cache_dir = cache_dir
        self._remote_for = remote_for
        self._git = git_bin
        self._ca = ca_file
        self._on_spawn = on_spawn
        self._ledger = ledger
        self._rss = rss or BootstrapRss()
        self._threads = threads or effective_cpus()
        self._tick = tick_s
        self._server_timeout = server_timeout_s
        self._chunks: dict[tuple[RepoKey, int], list[str]] = {}
        self._servers: dict[RepoKey, _Server] = {}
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
        silence_s: float | None = None,
    ) -> ChunkResult:
        """One chunk of ``plan.shas`` into ``content.git``; a failure is in the result, not raised."""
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
        for attempt in (1, 2):
            ticket = None
            if self._ledger is not None:
                expected = self._rss.expected(len(remaining), max((s for _, s in plan.known), default=plan.est_bytes))
                ticket = self._ledger.admit(expected, available=budget.mem_anon_bytes)
                if ticket is None:
                    return ChunkResult(0, (), 0, GitFailure("admission"), not_our_ref=tuple(dropped))
            try:
                outcome = await self._fetch_once(key, remote, remaining, plan, stop, members, silence_s)
            finally:
                if ticket is not None and self._ledger is not None:
                    self._ledger.release(ticket)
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
        silence_s: float | None,
    ) -> _Once:
        staging = layout.staging_dir(self.cache_dir, key, uuid.uuid4().hex)
        try:
            await self._init(staging)
            args = [
                *fetch_config(staging, remote.url, threads=self._threads, ca_file=self._ca),
                *fsck_args(),
                f"--git-dir={staging}",
                "fetch",
                "--stdin",
                "--no-tags",
                "--no-write-fetch-head",
                "--recurse-submodules=no",
                "origin",
            ]
            run = await run_git(
                args,
                env=fetch_env(self._home, remote.url, remote.token),
                stdin=("\n".join(wanted) + "\n").encode(),
                fsize_bytes=plan.fsize_bytes or None,
                stop=lambda: stop.reason() is not None,
                tick_s=self._tick,
                silence_s=silence_s,
                progress_of=lambda: _tree_size(staging / "objects"),
                on_spawn=(lambda pid: self._on_spawn(staging, pid)) if self._on_spawn else None,
                git_bin=self._git,
            )
            if run.stopped:
                return _Once(ChunkResult(0, (), 0, GitFailure("stopped")))
            if run.stalled:
                return _Once(ChunkResult(0, (), 0, GitFailure("stalled")))
            if run.returncode != 0:
                failure = classify(run.stderr, run.returncode)
                if failure.kind == "other" and plan.fsize_bytes and _reached_file_limit(staging, plan.fsize_bytes):
                    # git reports the index-pack it lost to SIGXFSZ only as "invalid index-pack output".
                    failure = GitFailure("disk")
                return _Once(ChunkResult(0, (), 0, failure), not_our_ref_sha(run.stderr))
            return await self._admit_packs(key, staging, wanted, plan, members)
        finally:
            await asyncio.to_thread(shutil.rmtree, staging, True)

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
        content.mkdir(parents=True, exist_ok=True)
        moved: list[str] = []
        received = 0
        fetched = 0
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
            _write_json(content / f"{base}{MEMBERS_SUFFIX}", {"version": 1, "members": manifest})
            for suffix in _PACK_PARTS:
                part = pack_dir / f"{base}{suffix}"
                if part.exists():
                    os.replace(part, content / part.name)
            moved.append(base)
        self._chunks.setdefault((key, plan.index), []).extend(moved)
        checked = await self._read(
            self.content_dir(key),
            ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            stdin=("\n".join(wanted) + "\n").encode(),
        )
        if checked.returncode != 0:
            # Exit status, not stderr text, says the answer cannot be trusted: nothing is claimed present.
            return _Once(ChunkResult(fetched, wanted, received, GitFailure("other", "batch_check"), packs=tuple(moved)))
        sizes: dict[str, int] = {}
        for line in checked.stdout.decode("ascii", "replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] == "blob" and parts[0] in wanted:
                sizes[parts[0]] = int(parts[2])
        missing = tuple(s for s in wanted if s not in sizes)
        return _Once(ChunkResult(fetched, missing, received, None, sizes=sizes, packs=tuple(moved)))

    async def fetch_plan(
        self,
        key: RepoKey,
        plan: ChunkPlan,
        *,
        stop: StopSignal,
        budget: Budget,
        members: Mapping[str, Sequence[str]] | None = None,
        silence_s: float | None = None,
    ) -> AsyncIterator[Resolved]:
        """Settles every member of ``plan``: yields ``present`` parts (in ``content.git``, sizes measured), ``rest``
        parts (per-file REST) and ``deferred`` parts. Never raises for size."""
        if plan.below_floor:
            yield Resolved("rest", plan.shas, {}, plan, "below_floor")
            return
        queue = [plan]
        ceiling: int | None = None
        while queue:
            part = queue.pop(0)
            result = await self.fetch_chunk(key, part, stop=stop, budget=budget, members=members, silence_s=silence_s)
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
                tuple((s, v) for s, v in part.known if s in set(shas)),
            )
            refused = failure.kind == "http_status" and failure.detail in _REFUSED_WANTS
            if failure.kind in {"disk", "memory"} or refused:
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
            yield Resolved("rest", retry.shas, {}, retry, "failed", failure)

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
    async def read_blob(self, key: RepoKey, sha: str) -> bytes | None:
        """The blob's bytes, or ``None`` for a miss (absent, wrong bytes, or a server that died): the caller falls
        back to REST. The bytes are hashed against ``sha`` before they are returned."""
        if not is_sha(sha):
            return None
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            try:
                server = await self._server(key)
            except (OSError, UnsafeRepository):
                return None
            try:
                return await asyncio.wait_for(server.read(sha), self._server_timeout)
            except (TimeoutError, asyncio.IncompleteReadError, BrokenPipeError, ConnectionError, ValueError):
                self._drop_server(key)
                return None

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

    def _drop_server(self, key: RepoKey) -> None:
        server = self._servers.pop(key, None)
        if server is not None:
            kill_group(server.process.pid)

    async def restart_server(self, key: RepoKey) -> None:
        server = self._servers.pop(key, None)
        if server is None:
            return
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            kill_group(server.process.pid)
            with contextlib.suppress(ProcessLookupError):
                await server.process.wait()
        self.server_restarts += 1

    async def close(self) -> None:
        for key in list(self._servers):
            await self.restart_server(key)


@dataclass(slots=True)
class _Once:
    result: ChunkResult
    bad_sha: str | None = None

    @property
    def failure(self) -> GitFailure | None:
        return self.result.failure


class _Server:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def read(self, sha: str) -> bytes | None:
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        stdin.write(f"{sha}\n".encode())
        await stdin.drain()
        header = (await stdout.readline()).split()
        if not header:
            raise ConnectionError("server closed")
        if len(header) == 2 and header[1] == b"missing":
            return None
        if len(header) != 3 or header[0].decode("ascii", "replace") != sha:
            raise ValueError("unexpected answer")
        size = int(header[2])
        body = await stdout.readexactly(size + 1)
        if header[1] != b"blob":
            return None
        data = body[:-1]
        if hashlib.sha1(b"blob %d\0" % size + data, usedforsecurity=False).hexdigest() != sha:
            return None
        return data


def _merged(once: _Once | ChunkResult, dropped: Sequence[str], deferred: Sequence[str]) -> ChunkResult:
    result = once.result if isinstance(once, _Once) else once
    return ChunkResult(
        result.fetched,
        result.missing,
        result.bytes_received,
        result.failure,
        result.sizes,
        tuple(dropped),
        result.deferred or tuple(deferred),
        result.packs,
    )


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data), "utf-8")
    os.replace(tmp, path)


def _reached_file_limit(root: Path, fsize_bytes: int) -> bool:
    """Whether a file under ``root`` stopped growing exactly at the RLIMIT_FSIZE the command ran with."""
    limit = ulimit_blocks(fsize_bytes) * FSIZE_BLOCK
    for base, _dirs, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):
                if os.stat(os.path.join(base, name)).st_size >= limit:
                    return True
    return False


def _tree_size(root: Path) -> int:
    total = 0
    try:
        for base, _dirs, files in os.walk(root):
            for name in files:
                with contextlib.suppress(OSError):
                    total += os.stat(os.path.join(base, name)).st_size
    except OSError:
        pass
    return total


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
