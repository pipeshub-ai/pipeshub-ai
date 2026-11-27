"""Git as the listing source of a GitHub repository: the listing half.

``ListingRepo`` keeps one tree-only shallow repository per repository as versioned directories plus a pointer file,
never fetched in place: a fetch runs in a staging copy and a ``rename`` plus a pointer swap publishes it, so a crash
at any step leaves the previous complete version readable. ``index_listing`` streams ``git ls-tree -r -t -z`` into
the run's ``RepoIndex`` with the per-component name encoding of ``content_cache.types`` (C-1). The Trees API stays
the fallback (``api_kept_entries``, ``doubtful_path``): a path whose bytes the API cannot give back is kept on doubt.

Everything read from the repository is treated as hostile: git runs with the hardened config and an environment built
from nothing (``harness_core.repos.git_cli``), and no blob-reading command ever runs in a listing repository.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.types import KeptEntry, RepoKey, encode_path
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from app.connectors.core.base.content_cache.lifecycle import StopSignal

    from app.connectors.core.base.content_cache.repo_index import RepoIndex

SYNCED_REF: Final = "refs/pipeshub/synced"
_VERSION_RE: Final = re.compile(r"[0-9a-f]{32}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
_BLOB_MODES: Final = {b"100644": 0o100644, b"100755": 0o100755, b"120000": 0o120000}
_REPLACEMENT: Final = "�".encode()
_PERCENT_HEX: Final = re.compile(rb"%[0-9A-Fa-f]{2}")
FOLDER_BATCH: Final = 5000
STOP_TICK_S: Final = 1.0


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


class FetchRunner(Protocol):
    """Runs the tree-only fetch of ``sha`` into the staging repository ``repo`` (an initialised bare repository)."""

    async def __call__(
        self, repo: Path, sha: str, *, stop: StopSignal
    ) -> FetchResult: ...


class GitFetchRunner:
    """The production runner: hardened ``git fetch`` over https, the token only in the child's environment."""

    def __init__(
        self,
        git_bin: str,
        remote_url: str,
        token: Callable[[], str | None],
        home: Path,
        *,
        extra_config: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.git_bin, self.remote_url, self.token, self.home, self.extra_config = (
            git_bin,
            remote_url,
            token,
            home,
            extra_config,
        )

    def argv(self, repo: Path, sha: str) -> list[str]:
        return [
            self.git_bin,
            f"--git-dir={repo}",
            *git_cli.config_args(
                (*git_cli.config_pairs(), *git_cli.HOUSEKEEPING_OFF, *self.extra_config)
            ),
            *git_cli.remote_url_args(self.remote_url),
            "fetch",
            "--depth=1",
            "--filter=blob:none",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-auto-gc",
            f"--negotiation-tip={SYNCED_REF}",
            "--quiet",
            "origin",
            sha,
        ]

    def env(self) -> dict[str, str]:
        env = git_cli.git_env(self.home)
        token = self.token()
        if token:
            # In the environment, not argv or the URL: ``/proc/<pid>/cmdline`` is world-readable, ``environ`` is not.
            raw = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.extraHeader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {raw}",
            )
        return env

    async def __call__(self, repo: Path, sha: str, *, stop: StopSignal) -> FetchResult:
        before = _tree_bytes(repo)
        process = await asyncio.create_subprocess_exec(
            *self.argv(repo, sha),
            env=self.env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stderr is not None
        tail = git_cli.drain_stderr(process.stderr)
        stopped = False
        wait = asyncio.ensure_future(process.wait())
        try:
            while not (await asyncio.wait({wait}, timeout=STOP_TICK_S))[0]:
                if stop.reason() is not None:
                    stopped = True
                    git_cli.kill_group(process.pid)
                    await wait
        except BaseException:
            git_cli.kill_group(process.pid)
            raise
        finally:
            if stopped or process.returncode is None:
                git_cli.kill_group(process.pid)
        text = (await tail).text()
        received = max(0, _tree_bytes(repo) - before)
        if stopped:
            return FetchResult(received, git_cli.GitFailure("stopped"))
        if process.returncode:
            return FetchResult(
                received, git_cli.classify_failure(text, process.returncode)
            )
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
        keep_versions: int = 2,
    ) -> None:
        self.cache, self.runner, self.git_bin = cache, runner, git_bin
        self.home = home or cache
        self.claim = claim  # writes the working dir's owner file (the lifecycle part)
        self.keep_versions = keep_versions

    def current(self, key: RepoKey) -> Path | None:
        """The complete version the pointer names, or ``None`` (no pointer, a bad name, a missing dir)."""
        try:
            name = layout.listing_pointer(self.cache, key).read_text("ascii").strip()
        except (FileNotFoundError, UnicodeDecodeError):
            return None
        if not _VERSION_RE.fullmatch(name):
            return None
        version = layout.listing_version(self.cache, key, name)
        return version if version.is_dir() else None

    def _synced(self, version: Path) -> str | None:
        try:
            sha = (version / SYNCED_REF).read_text("ascii").strip()
        except (FileNotFoundError, UnicodeDecodeError):
            return None
        return sha if _SHA_RE.fullmatch(sha) else None

    async def refresh(
        self, key: RepoKey, head_sha: str, *, stop: StopSignal
    ) -> ListingResult:
        if not _SHA_RE.fullmatch(head_sha):
            raise ListingError(git_cli.GitFailure("other", "head"))
        current = self.current(key)
        if current is not None and self._synced(current) == head_sha:
            return ListingResult(current, head_sha, False, 0)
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
            await self._run_git(work, "rev-parse", "--verify", f"{head_sha}^{{tree}}")
            version = layout.listing_version(self.cache, key, token)
            version.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.replace(work, version)  # publish the directory, then the pointer
            self._swap_pointer(key, token)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        self._retire(
            key, keep={token, *([current.name.removeprefix("v.")] if current else [])}
        )
        return ListingResult(version, head_sha, True, result.bytes_received)

    async def _seed(self, current: Path | None, work: Path) -> None:
        """A staging copy of the current version (reflink when the file system can, else a plain copy; never a
        hard link: a fetch writes into the copy), or a new bare repository."""
        if current is None:
            await self._run_git(
                work, "init", "--bare", "--quiet", "--object-format=sha1", init=True
            )
            return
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
        if await proc.wait() != 0:
            raise ListingError(git_cli.GitFailure("disk", "copy"))

    async def _run_git(self, repo: Path, *args: str, init: bool = False) -> None:
        argv = [
            self.git_bin,
            *git_cli.config_args(git_cli.config_pairs(reads=True)),
            *(args if init else ("--git-dir", str(repo), *args)),
        ]
        if init:
            argv.append(str(repo))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=git_cli.git_env(self.home, reads=True),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        _, err = await proc.communicate()
        if proc.returncode:
            raise ListingError(
                git_cli.classify_failure(
                    err.decode("utf-8", "replace"), proc.returncode
                )
            )

    def _swap_pointer(self, key: RepoKey, name: str) -> None:
        pointer = layout.listing_pointer(self.cache, key)
        tmp = pointer.with_name(f"{pointer.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(name, "ascii")
        os.replace(tmp, pointer)

    def _retire(self, key: RepoKey, keep: set[str]) -> None:
        """Remove versions beyond the ones a concurrent reader may still be using (the sweeper does the rest)."""
        base = layout.listing_dir(self.cache, key)
        # A concurrent run may have swapped the pointer since: whatever it names now is also kept.
        live = self.current(key)
        if live is not None:
            keep = {*keep, live.name.removeprefix("v.")}
        for entry in base.iterdir():
            if (
                entry.name.startswith("v.")
                and entry.name.removeprefix("v.") not in keep
            ):
                shutil.rmtree(entry, ignore_errors=True)

    def list_tree(self, listing: ListingResult) -> Iterator[git_cli.TreeEntry]:
        """``git ls-tree -r -t -z`` of the head, streamed. Reads only: no transport, no lazy fetch, no blob command."""
        argv = [
            self.git_bin,
            "-c",
            f"safe.directory={listing.version_dir}",
            *git_cli.config_args(git_cli.config_pairs(reads=True)),
            "--git-dir",
            str(listing.version_dir),
            "ls-tree",
            "-r",
            "-t",
            "-z",
            "--full-tree",
            listing.head_sha,
        ]
        with subprocess.Popen(
            argv,
            env=git_cli.git_env(self.home, reads=True),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            assert proc.stdout is not None
            done = False
            try:
                yield from git_cli.iter_ls_tree(
                    iter(lambda: proc.stdout.read(1 << 16), b"")
                )  # type: ignore[union-attr]
                done = True
            finally:
                if not done:
                    git_cli.kill_group(proc.pid)
            err = proc.stderr.read() if proc.stderr else b""
            if proc.wait():
                raise ListingError(
                    git_cli.classify_failure(
                        err.decode("utf-8", "replace"), proc.returncode
                    )
                )


def _tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


@dataclass(slots=True)
class ListingCounts:
    folders: int = 0
    kept: int = 0
    excluded: int = 0
    gitlinks: int = 0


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
        if entry.kind == b"tree":
            counts.folders += 1
            folders.append(
                (encode_path(entry.path).decode("utf-8"), entry.sha.decode("ascii"))
            )
        elif entry.kind == b"blob" and entry.mode in _BLOB_MODES:
            if keep_path(entry.path):
                kept.append(
                    KeptEntry(
                        encode_path(entry.path),
                        entry.sha.decode("ascii"),
                        _BLOB_MODES[entry.mode],
                    )
                )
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


def api_kept_entries(
    entries: Iterable[tuple[str, str, str]], keep_path: Callable[[bytes], bool]
) -> Iterator[KeptEntry]:
    """Trees API ``(path, sha, mode)`` blobs as kept entries under the same encoding as git mode. A path the API
    degraded (it holds U+FFFD, so the bytes are lost) is skipped: it is never created from lossy text."""
    for path, sha, mode in entries:
        raw = path.encode("utf-8", "surrogatepass")
        if _REPLACEMENT in raw or not keep_path(raw):
            continue
        yield KeptEntry(encode_path(raw), sha, int(mode, 8))


def doubtful_path(stored_path: bytes) -> bool:
    """In Trees API mode a stored record whose path is an encoded form (some component has ``%XX``) or contains
    U+FFFD cannot be proven deleted by a listing that cannot express it: it is kept, never pruned."""
    return _PERCENT_HEX.search(stored_path) is not None or _REPLACEMENT in stored_path
