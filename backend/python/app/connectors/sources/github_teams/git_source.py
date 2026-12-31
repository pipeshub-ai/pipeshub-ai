"""Git as the listing source of a GitHub repository: the listing half.

``ListingRepo`` keeps one tree-only shallow repository per repository as versioned directories plus a pointer file,
never fetched in place: a fetch runs in a staging copy and a ``rename`` plus a pointer swap publishes it, so a crash
at any step leaves the previous complete version readable. ``index_listing`` streams ``git ls-tree -r -t -z`` into
the run's ``RepoIndex`` with the stored path form of ``content_cache.types``. The Trees API stays
the fallback (``api_kept_entries``): both modes store one form of a path (``types.storable_path``), and a name with none is left out of both.

Everything read from the repository is treated as hostile: git runs with the hardened config and an environment built
from nothing (``harness_core.repos.git_cli``), and no blob-reading command ever runs in a listing repository.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import IO, TYPE_CHECKING, Final, Protocol, TypeVar

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache.content_fetch import FirstByteKills
from app.connectors.core.base.content_cache.git_host import (
    EMPTY_TREE,
    is_unauthorized,
)
from app.connectors.core.base.content_cache.git_spawn import (
    DEFAULT_BASIC_USER,
    FetchObservation,
    fetch_config,
    fetch_env,
    fsck_check_args,
    reached_file_limit,
    read_config,
    run_git,
    spawn_argv,
)
from app.connectors.core.base.content_cache.git_spawn import tree_size as _tree_bytes
from app.connectors.core.base.content_cache.size_budget import (
    BOOTSTRAP_P99,
    MAX_WANTS,
    ChunkCursor,
    ChunkPlan,
    RssPricer,
)
from app.connectors.core.base.content_cache.types import (
    KeptEntry,
    RepoKey,
    storable_path,
)
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from pathlib import Path

    from app.connectors.core.base.content_cache.content_fetch import (
        ContentCache,
        Resolved,
    )
    from app.connectors.core.base.content_cache.lifecycle import StopSignal
    from app.connectors.core.base.content_cache.repo_index import RepoIndex
    from app.connectors.core.base.content_cache.types import (
        Budget,
        HeldBlob,
        StopReason,
    )

SYNCED_REF: Final = "refs/pipeshub/synced"
_VERSION_RE: Final = re.compile(r"[0-9a-f]{32}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_BLOB_MODES: Final = {b"100644": 0o100644, b"100755": 0o100755, b"120000": 0o120000}
FOLDER_BATCH: Final = 5000
STOP_TICK_S: Final = 1.0
_FILTER_IGNORED: Final = "filtering not recognized by server"
POINTER_META: Final = "pipeshub-listing.json"
STDERR_TAIL: Final = 64 * 1024


class ListingError(Exception):
    """The listing could not be produced; ``failure`` is a neutral class, never git's text."""

    def __init__(self, failure: git_cli.GitFailure) -> None:
        super().__init__(failure.kind)
        self.failure = failure


@dataclass(frozen=True, slots=True)
class ListingResult:
    version_dir: Path
    head_sha: str
    refetched: bool
    bytes_received: int


@dataclass(frozen=True, slots=True)
class FetchResult:
    bytes_received: int
    failure: git_cli.GitFailure | None = None
    # The host ignored ``--filter=blob:none`` (it sent blobs): refused, but only after the copy has been checked.
    filter_ignored: bool = False


class FetchRunner(Protocol):
    """Runs the tree-only fetch of ``sha`` into the staging repository ``repo`` (an initialised bare repository)."""

    async def __call__(
        self, repo: Path, sha: str, *, stop: StopSignal
    ) -> FetchResult: ...


class GitFetchRunner:
    """The production runner: hardened ``git fetch`` over https through the cache's one spawn chain
    (``git_spawn.run_git``), the token only in the child's environment."""

    def __init__(
        self,
        git_bin: str,
        remote_url: str,
        token: Callable[[], str | None],
        home: Path,
        *,
        ca_file: str | None = None,
        threads: int = 1,
        fsize_bytes: int | Callable[[], int | None] | None = None,
        on_spawn: Callable[[Path, int], None] | None = None,
        tick_s: float = STOP_TICK_S,
        limits: Callable[[], tuple[float | None, float | None]] | None = None,
        observer: Callable[[FetchObservation], None] | None = None,
        depth: int | None = 1,
        kind: str = "listing",
        sample_memory: bool = False,
        user: str = DEFAULT_BASIC_USER,
        classify: Callable[..., git_cli.GitFailure] = git_cli.classify_failure,
        refresh_token: Callable[[str | None], Awaitable[str | None]] | None = None,
        resolve: Sequence[str] = (),
    ) -> None:
        """``resolve``: ``http.curloptResolve`` entries that hold the fetch to checked addresses (``fetch_config``).
        ``user``, ``classify`` and ``refresh_token`` are the host's (``GitHost.basic_user``, ``classify``, ``refresh_token``):
        a 401 renews the token once and runs the fetch again, a second 401 stands. ``fsize_bytes`` (the disk the fetch may write) and ``limits`` (the first-byte wait and the whole-fetch deadline,
        ``source_choice.fetch_limits``) are numbers or callables read when the fetch starts: both come from measurements of
        the moment. The observation it emits carries no ``units``: the entry count of a listing is known only after it has been
        read (``GitSync`` settles it then), never estimated before. ``depth=None`` fetches the whole history (commits and
        trees, still no blobs); ``kind`` names the fetch in its observations."""
        self.git_bin, self.remote_url, self.token, self.home = git_bin, remote_url, token, home
        self.ca_file, self.threads, self.fsize_bytes = ca_file, threads, fsize_bytes
        self.on_spawn, self.tick_s, self.limits = on_spawn, tick_s, limits
        self.observer = observer
        self.depth, self.kind, self.sample_memory = depth, kind, sample_memory
        self.user, self.classify, self.refresh_token = user, classify, refresh_token
        self.resolve = tuple(resolve)

    def git_args(self, repo: Path, sha: str) -> list[str]:
        """The arguments after the spawn chain: the config pairs come from ``fetch_config`` (housekeeping off).

        git (2.43) forwards ``fetch.fsckObjects`` to ``index-pack`` but not the per-message levels (``fetch.fsck.<id>``)
        when ``--filter`` is used, so the tolerance list cannot be applied at fetch time. The listing fetch therefore
        does not check objects as they arrive (the staging copy is never published or read until it has passed);
        ``ListingRepo.refresh`` runs ``git fsck`` on it afterwards with the same tolerated and fatal messages as the
        chunk fetch (``git_spawn.FSCK_TOLERATED`` / ``FSCK_FATAL``): one policy for both. A history fetch (``depth=None``,
        ``git_history``) is not checked at all: only its path names are read, nothing is checked out and no blob is read."""
        return [
            *fetch_config(repo, self.remote_url, threads=self.threads, ca_file=self.ca_file, resolve=self.resolve),
            *git_cli.config_args((("fetch.fsckObjects", "false"), ("transfer.fsckObjects", "false"))),
            f"--git-dir={repo}",
            "fetch",
            *([f"--depth={self.depth}"] if self.depth else []),
            "--filter=blob:none",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-auto-gc",
            # The commit the previous sync recorded is what the server is told we have; a first fetch has none.
            *([f"--negotiation-tip={SYNCED_REF}"] if (repo / SYNCED_REF).is_file() else []),
            "--progress",  # lets the server report its build; the text is read for the failure class only, never trusted for time
            "origin",
            sha,
        ]

    def env(self, token: str | None = None) -> dict[str, str]:
        return fetch_env(self.home, self.remote_url, token or self.token(), self.user)

    async def __call__(self, repo: Path, sha: str, *, stop: StopSignal) -> FetchResult:
        entry = self.token()
        result = await self._once(repo, sha, stop, entry)
        if self.refresh_token is not None and is_unauthorized(result.failure):
            try:
                fresh = await self.refresh_token(entry)
            except Exception:
                fresh = None
            if fresh and fresh != entry:
                result = await self._once(repo, sha, stop, fresh)
        return result

    async def _once(self, repo: Path, sha: str, stop: StopSignal, token: str | None) -> FetchResult:
        before = await asyncio.to_thread(_tree_bytes, repo)
        fsize = self.fsize_bytes() if callable(self.fsize_bytes) else self.fsize_bytes
        limits_seen = tuple(self.limits()) if self.limits is not None else (None, None)
        first_byte, deadline = limits_seen[0], limits_seen[1]
        tick = self.tick_s if not first_byte else max(0.02, min(self.tick_s, first_byte / 4))  # a limit under the tick is real
        run = await run_git(
            self.git_args(repo, sha),
            env=self.env(token),
            fsize_bytes=fsize,
            stop=lambda: stop.reason() is not None,
            tick_s=tick,
            first_byte_s=first_byte,
            deadline_s=deadline,
            progress_of=lambda: _tree_bytes(repo / "objects"),  # the pack git writes as it receives it: bytes received, not config or lock files
            on_spawn=(lambda pid, spawned=self.on_spawn: spawned(repo, pid)) if self.on_spawn else None,
            git_bin=self.git_bin,
            sample_memory=self.sample_memory,
        )
        received = max(0, await asyncio.to_thread(_tree_bytes, repo) - before)
        if run.stopped:
            return FetchResult(received, git_cli.GitFailure("stopped"))
        if run.stalled:
            if run.stall == "deadline" and self.observer is not None:
                self.observer(
                    FetchObservation.of(
                        self.kind, run, received=run.progress_bytes, killed=True,
                        expected_bytes=float(limits_seen[2]) if len(limits_seen) > 2 else 0.0,
                    )
                )
            return FetchResult(received, git_cli.GitFailure("stalled", run.stall))
        if run.returncode:
            limit = bool(fsize) and await asyncio.to_thread(reached_file_limit, repo, fsize or 0)
            return FetchResult(received, self.classify(run.stderr, run.returncode, hit_file_limit=limit))
        if _FILTER_IGNORED in git_cli.without_remote_lines(run.stderr):
            # The host sent the blobs too: this is not a tree-only listing, and it is not kept (fail closed to the API).
            return FetchResult(received, filter_ignored=True)
        if self.observer is not None:
            self.observer(FetchObservation.of(self.kind, run, received=received))
        return FetchResult(received)


class ListingRepo:
    """Versioned listing directories under ``layout.listing_dir`` and the ``listing.current`` pointer."""

    def __init__(
        self,
        cache: Path,
        runner: FetchRunner,
        *,
        git_bin: str = "/usr/bin/git",
        home: Path | None = None,
        claim: Callable[[Path], None] | None = None,
        on_end: Callable[[Path], Awaitable[None]] | None = None,
        keep_versions: int = 2,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache, self.runner, self.git_bin = cache, runner, git_bin
        self.home = home or cache
        self.claim = claim  # writes the working dir's owner file (the lifecycle part)
        self.on_end = on_end  # awaited before a staging dir is removed: whoever beats its owner file stops first
        self.keep_versions = keep_versions
        self._clock = clock  # wall time: the order of two runs' head readings, on any host that shares the volume
        self._reads = GitStreams(git_bin, self.home)

    def _pointer_name(self, key: RepoKey) -> str | None:
        try:
            name = layout.listing_pointer(self.cache, key).read_text("ascii").strip()
        except (FileNotFoundError, UnicodeDecodeError):
            return None
        return name if _VERSION_RE.fullmatch(name) else None

    def current(self, key: RepoKey) -> Path | None:
        """The complete version the pointer names, or ``None`` (no pointer, a bad name, a missing dir)."""
        name = self._pointer_name(key)
        if name is None:
            return None
        version = layout.listing_version(self.cache, key, name)
        return version if version.is_dir() else None

    def _synced(self, version: Path) -> str | None:
        try:
            sha = (version / SYNCED_REF).read_text("ascii").strip()
        except (FileNotFoundError, UnicodeDecodeError):
            return None
        return sha if _SHA_RE.fullmatch(sha) else None

    def _head_seen_at(self, version: Path) -> float | None:
        """When the run that published ``version`` read its head (wall clock), or ``None``."""
        try:
            seen = json.loads((version / POINTER_META).read_text("utf-8"))["seen_at"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return float(seen) if isinstance(seen, (int, float)) and not isinstance(seen, bool) else None

    async def refresh(
        self, key: RepoKey, head_sha: str, *, stop: StopSignal, keep: Sequence[str] = ()
    ) -> ListingResult:
        if not _SHA_RE.fullmatch(head_sha):
            raise ListingError(git_cli.GitFailure("other", "head"))
        seen_at = self._clock()  # the head was read just before this call: the order two concurrent runs are judged by
        current = self.current(key)
        if current is not None and self._synced(current) == head_sha:
            return ListingResult(current, head_sha, False, 0)
        started_on = self._pointer_name(key)
        token = uuid.uuid4().hex
        stage = layout.staging_dir(self.cache, key, token)
        stage.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            if self.claim is not None:
                stage.mkdir(mode=0o700)
                self.claim(stage)
                work = stage / "repo"
            else:
                work = stage
            await self._seed(current, work)
            result = await self.runner(work, head_sha, stop=stop)
            if result.failure is not None:
                raise ListingError(result.failure)
            await self._run_git(work, "update-ref", SYNCED_REF, head_sha)
            await self._compact(work, head_sha, self._synced(current) if current is not None else None, keep)
            await self._run_git(work, "rev-parse", "--verify", f"{head_sha}^{{tree}}")
            # a copy that is not complete (every tree the head names present) is a failed fetch, never published.
            await self._fsck(work)
            if result.filter_ignored:
                raise ListingError(git_cli.GitFailure("filter_ignored"))
            if git_cli.config_names_a_remote(work):  # a listing repository never carries a remote (a lazy fetch could use it)
                raise ListingError(git_cli.GitFailure("other", "remote_in_config"))
            (work / POINTER_META).write_text(json.dumps({"seen_at": seen_at, "sha": head_sha}), "utf-8")
            version = layout.listing_version(self.cache, key, token)
            version.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.replace(work, version)  # publish the directory, then (maybe) the pointer
            self._publish_pointer(key, token, version, seen_at, started_on)
        finally:
            try:
                if self.on_end is not None:
                    await self.on_end(stage)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
        # Old versions are not removed here: a concurrent reader may still be copying or listing one. The sweeper
        # removes a version only when no live process holds an owner file in it.
        return ListingResult(version, head_sha, True, result.bytes_received)

    async def _compact(self, work: Path, head_sha: str, previous: str | None, also: Sequence[str] = ()) -> None:
        """Every sync adds one pack to the copy it was seeded from and housekeeping is off, so without this the copy holds a
        pack per sync and every tree of every earlier head, and each sync's copy, fsck and tree walk grow with the history instead
        of the head. Once the packs outnumber what the objects held warrant (two plus half the bit length of their count, read from
        the index sizes: no git run to decide), the objects the head reaches are written as one new promisor pack and the old packs
        go: the cost is one pass over the head's trees every few syncs, never one per sync. (``repack -a -d`` is not used: it keeps
        the objects of earlier shallow heads, which the shallow file still names.)"""
        pack_dir = work / "objects" / "pack"
        try:
            sizes = [entry.stat().st_size for entry in os.scandir(pack_dir) if entry.name.endswith(".idx")]
        except OSError:
            return
        # an index file is a 1,072 byte header and trailer plus 28 bytes per object
        objects = sum(max(0, size - 1072) // 28 for size in sizes)
        if len(sizes) <= 2 + objects.bit_length() // 2:
            return
        env = git_cli.git_env(self.home, reads=True)
        # The head, and the head the last sync listed (the next sync's delta is a ``diff-tree`` between that one and the new head),
        # and the commits the caller still needs (an open walk's), when this copy has them.
        keep = [head_sha] if previous in (None, head_sha) else [head_sha, previous]
        for sha in dict.fromkeys(also):
            if sha not in keep and _SHA_RE.fullmatch(sha) and (await run_git(
                    [*read_config(work), "--git-dir", str(work), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
                    env=env, fsize_bytes=None, git_bin=self.git_bin)).returncode == 0:
                keep.append(sha)
        for tips in (keep, keep[:1]):
            reach = await run_git(
                [*read_config(work), "--git-dir", str(work), "rev-list", "--objects", "--no-object-names", "--filter=blob:none",
                 "--missing=allow-any", *tips],
                env=env, fsize_bytes=None, git_bin=self.git_bin,
            )
            if reach.returncode == 0:
                break
        if reach.returncode:
            raise ListingError(git_cli.classify_failure(reach.stderr, reach.returncode))
        packed = await run_git(
            [*read_config(work), "--git-dir", str(work), "pack-objects", "-q", str(pack_dir / "pack")],
            env=env, stdin=reach.stdout, fsize_bytes=None, git_bin=self.git_bin,
        )
        name = packed.stdout.decode("ascii", "replace").strip()
        if packed.returncode or not _SHA_RE.fullmatch(name):
            raise ListingError(git_cli.GitFailure("other", "compact"))
        (pack_dir / f"pack-{name}.promisor").write_bytes(b"")  # the blobs the trees name are not here, as in the fetch
        for entry in list(os.scandir(pack_dir)):
            if entry.name.startswith("pack-") and not entry.name.startswith(f"pack-{name}."):
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)
        with contextlib.suppress(OSError):
            (work / "shallow").write_text("".join(f"{tip}\n" for tip in tips), "ascii")  # the earlier heads are gone with their objects

    async def _fsck(self, work: Path) -> None:
        """The staging copy's objects and their connectivity under the cache's one fsck policy: the tolerated messages
        are ignored, every other one (``hasDotgit``, ``hasDotdot``, ``fullPathname``, ``duplicateEntries``,
        ``treeNotSorted``...) and any missing tree fail the refresh. Blobs are not in the listing (promisor)."""
        argv = [*read_config(work), *fsck_check_args(), "--git-dir", str(work), "fsck", "--no-dangling", "--no-progress"]
        run = await run_git(argv, env=git_cli.git_env(self.home, reads=True), fsize_bytes=None, git_bin=self.git_bin)
        if run.returncode:
            found = re.search(r": (\w+): ", git_cli.without_remote_lines(run.stderr))
            raise ListingError(git_cli.GitFailure("fsck", found[1] if found else None))
        # fsck skips the children of a promisor object, so a tree missing below one is not found by it: every tree the head names
        # is walked here (blobs are filtered out of the walk; a gap is an error, never a lazy fetch)
        walk = await run_git(
            [*read_config(work), "--git-dir", str(work), "rev-list", "--objects", "--filter=blob:none", "--missing=error", SYNCED_REF],
            env={**git_cli.git_env(self.home, reads=True), "GIT_NO_LAZY_FETCH": "1"}, fsize_bytes=None, git_bin=self.git_bin,
        )
        if walk.returncode:
            raise ListingError(git_cli.GitFailure("fsck", "missing_tree"))

    def _publish_pointer(self, key: RepoKey, token: str, version: Path, seen_at: float, started_on: str | None) -> None:
        """The pointer is read again just before it is replaced. If another run replaced it while this one
        fetched and its head was read later, the newer head stays: this run's version is left unreferenced (the
        sweeper removes it), and its caller still lists from it. Last-writer-wins would let an old head overwrite a
        newer one; it costs a rebuild, never a wrong listing, but the newer head is the one worth keeping."""
        now_name = self._pointer_name(key)
        if now_name is not None and now_name != started_on and now_name != token:
            theirs = self._head_seen_at(layout.listing_version(self.cache, key, now_name))
            if theirs is not None and theirs >= seen_at:
                return
        self._swap_pointer(key, token)

    async def _seed(self, current: Path | None, work: Path) -> None:
        """A staging copy of the current version (reflink when the file system can, else a plain copy; never a
        hard link: a fetch writes into the copy), or a new bare repository."""
        if current is None:
            await self._run_git(work, "init", "--bare", "--quiet", "--object-format=sha1", init=True)
            return
        reader = lifecycle.claim_reader(current)  # the sweeper keeps a version somebody reads
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/cp",
                "-a",
                "--reflink=auto",
                str(current),
                str(work),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            copied = await proc.wait() == 0
        finally:
            lifecycle.release_reader(reader)
        if not copied:
            raise ListingError(git_cli.GitFailure("disk", "copy"))
        # The copy carries the reader's owner file of a concurrent reader of ``current``: it is not ours.
        for stray in work.glob("owner.*.json"):
            with contextlib.suppress(OSError):
                stray.unlink()

    async def _run_git(self, repo: Path, *args: str, init: bool = False) -> None:
        """One local command through the shared spawn chain; no transport."""
        argv = [*read_config(repo), *(args if init else ("--git-dir", str(repo), *args))]
        if init:
            argv.append(str(repo))
        run = await run_git(argv, env=git_cli.git_env(self.home, reads=True), fsize_bytes=None, git_bin=self.git_bin)
        if run.returncode:
            raise ListingError(git_cli.classify_failure(run.stderr, run.returncode))

    def _swap_pointer(self, key: RepoKey, name: str) -> None:
        pointer = layout.listing_pointer(self.cache, key)
        tmp = pointer.with_name(f"{pointer.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, name.encode("ascii"))
            os.fsync(fd)  # the bytes are on disk before the name points at them
        finally:
            os.close(fd)
        os.replace(tmp, pointer)
        dir_fd = os.open(pointer.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        except OSError:
            pass  # a file system that cannot fsync a directory: the rename is still atomic
        finally:
            os.close(dir_fd)

    def list_tree(self, listing: ListingResult) -> Iterator[git_cli.TreeEntry]:
        """``git ls-tree -r -t -z`` of the head, streamed. Reads only: no transport, no lazy fetch, no blob command.
        The version is claimed for this process while the generator runs, so the sweeper does not remove it."""
        reader = lifecycle.claim_reader(listing.version_dir) if listing.version_dir.is_dir() else None
        try:
            yield from self._ls_tree(listing)
        finally:
            if reader is not None:
                lifecycle.release_reader(reader)

    def _ls_tree(self, listing: ListingResult) -> Iterator[git_cli.TreeEntry]:
        yield from self._stream(
            listing, ["ls-tree", "-r", "-t", "-z", "--full-tree", listing.head_sha], git_cli.iter_ls_tree
        )

    def diff_tree(self, listing: ListingResult, from_sha: str) -> Iterator[DiffEntry]:
        """``git diff-tree -r`` between the commit the previous sync recorded and the head, blobs and gitlinks only.
        Both trees are in the listing version (the previous one's synced commit, then this fetch's); no blob is read
        and no transport is used."""
        if not _SHA_RE.fullmatch(from_sha):
            raise ListingError(git_cli.GitFailure("other", "from"))
        reader = lifecycle.claim_reader(listing.version_dir) if listing.version_dir.is_dir() else None
        try:
            yield from self._stream(
                listing,
                ["diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", from_sha, listing.head_sha],
                iter_diff_tree,
            )
        finally:
            if reader is not None:
                lifecycle.release_reader(reader)

    def has_commit_tree(self, version_dir: Path, sha: str) -> bool:
        """Whether ``version_dir`` holds the tree of commit ``sha`` (it was the synced commit of an earlier fetch)."""
        if not _SHA_RE.fullmatch(sha):
            return False
        argv = spawn_argv(
            [*read_config(version_dir), "--git-dir", str(version_dir), "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"],
            git_bin=self.git_bin,
            fsize_bytes=0,
        )
        done = subprocess.run(
            argv, env=git_cli.git_env(self.home, reads=True), stdin=subprocess.DEVNULL,
            capture_output=True, check=False, start_new_session=True,
        )
        return done.returncode == 0

    def head_tree(self, version_dir: Path, sha: str, *, timeout: float | None = None) -> str | None:
        """The id of the tree of commit ``sha`` in ``version_dir``, or ``None`` when it cannot be read (in ``timeout`` seconds,
        when given: the command is killed). ``EMPTY_TREE`` proves the branch has no file: the only answer that lets an empty
        listing prune."""
        if not _SHA_RE.fullmatch(sha):
            return None
        argv = spawn_argv(
            [*read_config(version_dir), "--git-dir", str(version_dir), "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"],
            git_bin=self.git_bin,
            fsize_bytes=0,
        )
        try:
            done = subprocess.run(
                argv, env=git_cli.git_env(self.home, reads=True), stdin=subprocess.DEVNULL,
                capture_output=True, check=False, start_new_session=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None
        out = done.stdout.decode("ascii", "replace").strip()
        return out if done.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", out) else None

    def head_is_empty(self, version_dir: Path, sha: str) -> bool:
        return self.head_tree(version_dir, sha) == EMPTY_TREE

    def kill_streams(self) -> None:
        """Ends every read command this repo has open (a cancelled run's ``ls-tree`` must not outlive it)."""
        self._reads.kill()

    def _stream(self, listing: ListingResult, git_args: list[str], parse: Callable[[Iterable[bytes]], Iterator[object]]) -> Iterator[object]:
        yield from self._reads.stream(listing.version_dir, git_args, parse)


class GitStreams:
    """Read commands streamed out of a cache repository: the hardened config, an environment built from nothing, no transport
    and no lazy fetch, no file written. ``kill`` ends every one still open (a cancelled run's reader must not outlive it)."""

    def __init__(self, git_bin: str, home: Path) -> None:
        self.git_bin, self.home = git_bin, home
        self._open: set[subprocess.Popen[bytes]] = set()
        self._lock = threading.Lock()

    def kill(self) -> None:
        with self._lock:
            doomed = list(self._open)
        for proc in doomed:
            git_cli.kill_group(proc.pid)

    def stream(
        self, git_dir: Path, git_args: Sequence[str], parse: Callable[[Iterable[bytes]], Iterator[_T]],
        *, on_spawn: Callable[[int], None] | None = None,
    ) -> Iterator[_T]:
        argv = spawn_argv([*read_config(git_dir), "--git-dir", str(git_dir), *git_args], git_bin=self.git_bin, fsize_bytes=0)
        tail: deque[bytes] = deque()
        with subprocess.Popen(
            argv,
            env=git_cli.git_env(self.home, reads=True),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            with self._lock:
                self._open.add(proc)
            # stderr is read while stdout is: git never blocks on a full pipe, and only the last bytes are kept.
            drain = threading.Thread(target=_drain_tail, args=(proc.stderr, tail), daemon=True)
            drain.start()
            done = False
            try:
                if on_spawn is not None:
                    on_spawn(proc.pid)
                yield from parse(iter(lambda: proc.stdout.read(1 << 16), b""))  # type: ignore[union-attr]
                done = True
            finally:
                if not done:
                    git_cli.kill_group(proc.pid)
                with self._lock:
                    self._open.discard(proc)
            returncode = proc.wait()
            drain.join(timeout=5)
            if returncode:
                err = b"".join(tail).decode("utf-8", "replace")
                raise ListingError(git_cli.classify_failure(err, returncode))


def _drain_tail(stream: IO[bytes], tail: deque[bytes]) -> None:
    """Reads ``stream`` to its end keeping the last ``STDERR_TAIL`` bytes."""
    size = 0
    with contextlib.suppress(OSError, ValueError):
        while chunk := stream.read(8192):
            tail.append(chunk)
            size += len(chunk)
            while size > STDERR_TAIL and len(tail) > 1:
                size -= len(tail.popleft())


_T = TypeVar("_T")
_DONE: Final = object()


async def off_loop(items: Iterator[_T], *, kill: Callable[[], None] | None = None) -> AsyncGenerator[_T, None]:
    """Iterates a blocking iterator (a pipe read plus parsing) with every ``next`` in a worker thread, so the event
    loop keeps running however long the stream is. On cancel or an early close, ``kill`` ends the command so the worker
    returns at once."""
    worker: asyncio.Future[object] | None = None
    try:
        while True:
            worker = asyncio.ensure_future(asyncio.to_thread(next, items, _DONE))
            item = await asyncio.shield(worker)  # a cancel of this task does not cancel the thread: ``worker`` is waited for below
            worker = None
            if item is _DONE:
                return
            yield item  # type: ignore[misc]
    finally:
        if kill is not None:
            kill()
        if worker is not None:
            # the thread may be inside ``next`` (inserting into the index, reading the pipe): the kill makes it return, and the
            # iterator is closed, and the index behind it released by the caller, only after it has
            await asyncio.wait({worker})
            if not worker.cancelled():
                worker.exception()  # retrieved: a failure of the abandoned read is not an unhandled one
        with contextlib.suppress(ValueError, RuntimeError):
            close = getattr(items, "close", None)
            if close is not None:
                await asyncio.to_thread(close)


@dataclass(frozen=True, slots=True)
class DiffEntry:
    status: bytes  # A, D, M, T
    old_mode: int
    new_mode: int
    old_sha: str
    new_sha: str
    path: bytes


def iter_diff_tree(chunks: Iterable[bytes]) -> Iterator[DiffEntry]:
    """Parses ``git diff-tree -r -z --raw`` output: ``:<old mode> <new mode> <old sha> <new sha> <status>\0<path>\0``."""
    pending = b""
    header: bytes | None = None
    for chunk in chunks:
        pending += chunk
        *tokens, pending = pending.split(b"\0")
        for token in tokens:
            if header is None:
                header = token
                continue
            fields = header.lstrip(b":").split(b" ")
            header_ok = len(fields) == 5
            if header_ok:
                yield DiffEntry(
                    fields[4][:1], int(fields[0], 8), int(fields[1], 8),
                    fields[2].decode("ascii"), fields[3].decode("ascii"), token,
                )
            header = None
    if pending or header is not None:
        raise ListingError(git_cli.GitFailure("other", "diff_tree_output"))


_GITLINK: Final = 0o160000
_EMPTY_SHA: Final = "0" * 40


def map_diff(entries: Iterable[DiffEntry]) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """``(deletes, adds, modifies)`` as ``{stored path: blob sha}`` for the records of a delta.

    Gitlinks are not files (dropped; a gitlink turned into a file is an add, a file turned into a gitlink a delete).
    A change of the executable bit alone, same blob, is no change to a record; a file turned into a symlink (or back)
    is a modify even when the blob is the same, because the record's content is read differently.
    """
    deletes: dict[str, str] = {}
    adds: dict[str, str] = {}
    modifies: dict[str, str] = {}
    for e in entries:
        stored = storable_path(e.path)
        if stored is None:
            continue  # a name with no stored form (not UTF-8): git mode and REST both leave it out
        path = stored.decode("utf-8")
        old_file, new_file = e.old_mode in _BLOB_MODES.values(), e.new_mode in _BLOB_MODES.values()
        if old_file and not new_file:
            deletes[path] = e.old_sha
        elif new_file and not old_file:
            adds[path] = e.new_sha
        elif old_file and new_file:
            symlink_flip = (e.old_mode == 0o120000) != (e.new_mode == 0o120000)
            if e.old_sha != e.new_sha or symlink_flip:
                modifies[path] = e.new_sha
    return deletes, adds, modifies


@dataclass(slots=True)
class ListingCounts:
    folders: int = 0
    kept: int = 0
    excluded: int = 0
    gitlinks: int = 0
    # Nested `.gitattributes` seen (path as git has it -> blob sha), whatever the policy: the connector reads the changed ones.
    nested_gitattributes: dict[str, str] = field(default_factory=dict)


def index_listing(
    entries: Iterable[git_cli.TreeEntry],
    index: RepoIndex,
    keep_path: Callable[[bytes], bool],
    counts: ListingCounts,
    *,
    batch: int = FOLDER_BATCH,
) -> Iterator[list[tuple[str, str]]]:
    """Streams the listing into the index and yields the folders as batches of ``(stored path, tree sha)``.

    Folders are yielded parents first (``ls-tree -t`` order), as the caller persists them level by level. Blobs and
    symlinks go to the index after the path policy, which sees the **raw** bytes; gitlinks are dropped. Memory is
    one batch whatever the listing's size. Consume the iterator to the end, then ``index.mark_complete()`` after the
    stored rows are in.
    """
    folders: list[tuple[str, str]] = []
    kept: list[KeptEntry] = []
    for entry in entries:
        stored = storable_path(entry.path)
        if stored is None:
            counts.excluded += 1  # no stored form (not UTF-8): left out, as the REST path leaves it out
        elif entry.kind == b"tree":
            counts.folders += 1
            folders.append((stored.decode("utf-8"), entry.sha.decode("ascii")))
        elif entry.kind == b"blob" and entry.mode in _BLOB_MODES:
            if entry.path.endswith(b"/.gitattributes"):
                counts.nested_gitattributes[entry.path.decode("utf-8", "surrogateescape")] = entry.sha.decode("ascii")
            if keep_path(entry.path):
                kept.append(KeptEntry(stored, entry.sha.decode("ascii"), _BLOB_MODES[entry.mode]))
                counts.kept += 1
            else:
                counts.excluded += 1
        else:
            counts.gitlinks += 1
        if len(kept) >= batch:
            index.add_kept(kept)
            kept = []
        if len(folders) >= batch:
            yield folders
            folders = []
    index.add_kept(kept)
    if folders:
        yield folders


async def stream_listing(
    repo: ListingRepo,
    listing: ListingResult,
    index: RepoIndex,
    keep_path: Callable[[bytes], bool],
    counts: ListingCounts,
    *,
    batch: int = FOLDER_BATCH,
) -> AsyncGenerator[list[tuple[str, str]], None]:
    """``index_listing`` of the listing's ``ls-tree`` with the blocking part (the pipe read, the parsing, the index
    writes) in a worker thread: the event loop keeps serving the watchdog, other repositories and the content server
    however long the listing is. Folder batches arrive on the loop; closing this generator ends the command."""
    batches = off_loop(index_listing(repo.list_tree(listing), index, keep_path, counts, batch=batch), kill=repo.kill_streams)
    async with contextlib.aclosing(batches):
        async for folders in batches:
            yield folders


def api_kept_entries(
    entries: Iterable[tuple[str, str, str]], keep_path: Callable[[bytes], bool]
) -> Iterator[KeptEntry]:
    """Trees API ``(path, sha, mode)`` blobs as kept entries under the same encoding as git mode. A path the API
    degraded (it holds U+FFFD, so the bytes are lost) is skipped: it is never created from lossy text."""
    for path, sha, mode in entries:
        stored = storable_path(path.encode("utf-8", "surrogatepass"))
        if stored is None or not keep_path(stored):
            continue
        yield KeptEntry(stored, sha, int(mode, 8))


# --- content half: held blobs in, settled steps out, one chunk at a time ---------------------------------------
# Each step is safe to persist the moment it is yielded: a PRESENT step's blobs are in content.git with measured
# sizes; OVERSIZE is judged only from a measured size; REST and DEFERRED say who decides the rest. The stop signals
# are checked before every fetch and again before every step is yielded.


class StepKind(Enum):
    PRESENT = "present"  # in content.git, within the size limit: persist the records
    OVERSIZE = "oversize"  # in content.git, measured over the limit: AUTO_INDEX_OFF with the reason
    REST = "rest"  # per-file REST by sha decides (below floor, absent after fetch, not our ref, breach, failure)
    DEFERRED = "deferred"  # left to a fresh listing at the next sync


@dataclass(frozen=True, slots=True)
class ContentStep:
    kind: StepKind
    shas: tuple[str, ...]
    sizes: Mapping[str, int]
    plan: ChunkPlan
    reason: str
    failure: str = ""  # the neutral class of the failure behind a REST or DEFERRED step, never git's text


class FetchStopped(Exception):
    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _check(stop: StopSignal) -> None:
    reason = stop.reason()
    if reason is not None:
        raise FetchStopped(reason)


async def content_steps(
    cache: ContentCache,
    key: RepoKey,
    held: Iterable[HeldBlob],
    *,
    measure: Callable[[], Budget],
    blob_cap: int,
    oversize_above: int,
    stop: StopSignal,
    members_for: Callable[[Sequence[str]], Mapping[str, Sequence[str]]] | None = None,
    p99: int = BOOTSTRAP_P99,
    refresh: Callable[[], Awaitable[None]] | None = None,
    admission_wait: Callable[[float], float | None] | None = None,
    model: RssPricer | None = None,
    max_wants: int = MAX_WANTS,
) -> AsyncGenerator[ContentStep, None]:
    """``blob_cap`` is the chunk floor, ``oversize_above`` the largest indexable blob, ``measure`` reads the budget
    again before each chunk (in a worker thread, with ``refresh`` awaited first) and ``members_for`` maps a chunk's
    shas to the record ids written in its pack manifest.

    ``admission_wait(waited_s)`` answers a memory-admission refusal: seconds to wait before the chunk is tried again,
    or ``None`` to defer it to the next sync (see ``wait_or_defer``). A refusal never sends blobs to per-file REST.
    The fetch's time limits come from the cache's own liveness rule (``ContentCache(liveness=...)``)."""
    cursor = ChunkCursor(held, blob_cap=blob_cap, p99=p99, model=model, max_wants=max_wants)
    kills = FirstByteKills()  # one count over all the plans: a silent host costs MAX_FIRST_BYTE_KILLS waits per sync
    silent = False  # a plan gave up on a silent host: the later plans, and admission retries, fetch nothing

    async def budget() -> Budget:
        if refresh is not None:
            await refresh()
        return await asyncio.to_thread(measure)

    while True:
        _check(stop)
        plan = cursor.next(await budget())
        if plan is None:
            return
        members = members_for(plan.shas) if members_for is not None and not silent else None
        waited = 0.0
        while plan is not None:
            if silent and not plan.below_floor:
                yield ContentStep(StepKind.DEFERRED, plan.shas, {}, plan, "silent", "stalled:first_byte")
                break
            starved: list[ChunkPlan] = []
            parts = cache.fetch_plan(key, plan, stop=stop, budget=await budget(), members=members, kills=kills)
            async with contextlib.aclosing(parts):
                async for part in parts:
                    _check(stop)
                    if part.disposition == "admission":
                        starved.append(part.plan)
                        continue
                    silent = silent or part.reason == "silent"
                    for step in _steps_of(part, oversize_above):
                        yield step
            plan = None
            if starved:
                pause = admission_wait(waited) if admission_wait is not None else None
                if pause is None:
                    for part_plan in starved:
                        yield ContentStep(StepKind.DEFERRED, part_plan.shas, {}, part_plan, "admission", "admission:")
                    continue
                waited += pause
                end = time.monotonic() + pause
                while (left := end - time.monotonic()) > 0:
                    _check(stop)
                    await asyncio.sleep(min(left, STOP_TICK_S))
                plan = _merge(starved)


def _merge(plans: list[ChunkPlan]) -> ChunkPlan:
    shas = tuple(dict.fromkeys(sha for plan in plans for sha in plan.shas))
    known = tuple(dict.fromkeys(item for plan in plans for item in plan.known))
    first = plans[0]
    return ChunkPlan(
        first.index, shas, sum(p.est_bytes for p in plans), first.fsize_bytes, False,
        sum(p.unknown for p in plans), known, max(p.floor for p in plans),
    )


def _steps_of(part: Resolved, oversize_above: int) -> Iterator[ContentStep]:
    """The steps one settled part gives (a present part splits into persistable and measured-oversize members)."""
    if part.disposition == "present":
        big = tuple(s for s in part.shas if part.sizes[s] > oversize_above)
        ok = tuple(s for s in part.shas if part.sizes[s] <= oversize_above)
        if ok:
            yield ContentStep(StepKind.PRESENT, ok, {s: part.sizes[s] for s in ok}, part.plan, part.reason)
        if big:
            yield ContentStep(StepKind.OVERSIZE, big, {s: part.sizes[s] for s in big}, part.plan, part.reason)
        return
    kind = StepKind.DEFERRED if part.disposition == "deferred" else StepKind.REST
    failed = part.failure
    yield ContentStep(
        kind, part.shas, {}, part.plan, part.reason, f"{failed.kind}:{failed.detail}" if failed is not None else "",
    )
