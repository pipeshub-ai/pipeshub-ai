"""Running git on a hostile repository: the spawn chain, the environment, the fsck policy and the process watch.

Every command goes through ``setpriv --pdeathsig KILL -- /bin/sh -c 'ulimit -c 0 && ulimit -f "$1" && shift && exec
"$@"'``: git dies with its parent, writes no core file (which would hold the token), and cannot write a file larger
than the chunk's budget. ``prlimit`` is not in the product image, and no Python runs between fork and exec.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache.rss_ledger import (
    group_io_bytes,
    group_rss_anon,
)
from harness_core.repos.git_cli import (
    HOUSEKEEPING_OFF,
    config_args,
    config_names_a_remote,
    config_pairs,
    drain_stderr,
    git_env,
    kill_group,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

SHELL: Final = "/bin/sh"
_ULIMIT_SCRIPT: Final = 'ulimit -c 0 && ulimit -f "$1" && shift && exec "$@"'
# dash counts ``ulimit -f`` in 512-byte blocks (bash in 1024): the unit this chain is written for.
FSIZE_BLOCK: Final = 512

# Messages a hostile or merely sloppy repository may carry that do not make its blobs unsafe to read. Everything
# else git's fsck calls an error stays fatal: hasDotgit, hasDotdot, fullPathname, duplicateEntries, treeNotSorted...
FSCK_TOLERATED: Final = (
    "badTimezone",
    "badDate",
    "badDateOverflow",
    "zeroPaddedDate",
    "zeroPaddedFilemode",
    "missingEmail",
    "badEmail",
    "missingSpaceBeforeEmail",
    "missingSpaceBeforeDate",
    "badName",
    "emptyName",
    "missingNameBeforeEmail",
)
FSCK_FATAL: Final = frozenset({"hasDotgit", "hasDotdot", "hasDot", "fullPathname", "duplicateEntries", "treeNotSorted"})

_SHA: Final = re.compile(r"[0-9a-f]{40}")
_MEANINGFUL_IO: Final = 1 << 20  # bytes of group I/O that count as the work moving (git reads and writes in blocks far larger)
_PERCENT: Final = re.compile(r"([A-Za-z][A-Za-z ]+?):\s+(\d{1,3})%")


def is_sha(value: str) -> bool:
    return _SHA.fullmatch(value) is not None


def ulimit_blocks(nbytes: int) -> int:
    return -(-max(0, nbytes) // FSIZE_BLOCK)


def chain_argv(command: Sequence[str], *, fsize_bytes: int | None = None) -> list[str]:
    """``command`` inside the spawn chain, the one definition of it. ``fsize_bytes=None`` leaves file size unlimited."""
    limit = "unlimited" if fsize_bytes is None else str(ulimit_blocks(fsize_bytes))
    return ["setpriv", "--pdeathsig", "KILL", "--", SHELL, "-c", _ULIMIT_SCRIPT, "sh", limit, *command]


def spawn_argv(git_args: Sequence[str], *, git_bin: str = "git", fsize_bytes: int | None = None) -> list[str]:
    """The command line of one git command inside the spawn chain."""
    return chain_argv([git_bin, *git_args], fsize_bytes=fsize_bytes)


def fetch_config_pairs(*, reads: bool = False) -> tuple[tuple[str, str], ...]:
    """The hardened pairs with background housekeeping off: what every git command of the cache is run with."""
    return (*config_pairs(reads=reads), *HOUSEKEEPING_OFF)


def require_housekeeping_off(pairs: Sequence[tuple[str, str]]) -> None:
    """Refuse a config that lets git start gc or maintenance (it detaches with ``setsid`` and escapes the group kill)."""
    have = dict(pairs)
    missing = [k for k, v in HOUSEKEEPING_OFF if have.get(k) != v]
    if missing:
        raise ValueError(f"git config must switch background housekeeping off: {', '.join(missing)}")


def fsck_args() -> list[str]:
    return config_args((f"fetch.fsck.{msg}", "ignore") for msg in FSCK_TOLERATED)


def fsck_check_args() -> list[str]:
    """The same policy for ``git fsck`` itself (its keys are ``fsck.<id>``, the fetch's ``fetch.fsck.<id>``): the tolerated
    messages are ignored and the fatal ones are errors (fsck only warns of ``hasDotgit`` and others by default)."""
    return config_args(
        [*((f"fsck.{msg}", "ignore") for msg in FSCK_TOLERATED), *((f"fsck.{msg}", "error") for msg in sorted(FSCK_FATAL))]
    )


def fetch_config(git_dir: Path, url: str, *, threads: int, ca_file: str | None = None) -> list[str]:
    """``-c`` pairs of a blob-by-sha fetch. No ``core.bigFileThreshold`` (git's default is kept); a pack is always
    kept (``unpackLimit=1``) because the chunk's members are read from its index; the URL is on argv only."""
    pairs = [
        *fetch_config_pairs(),
        ("pack.threads", str(threads)),
        ("fetch.unpackLimit", "1"),
        ("transfer.unpackLimit", "1"),
        ("safe.directory", str(git_dir)),
    ]
    if ca_file:
        pairs.append(("http.sslCAInfo", ca_file))
    require_housekeeping_off(pairs)
    return [*config_args(pairs), "-c", f"remote.origin.url={url}"]


def read_config(git_dir: Path) -> list[str]:
    pairs = (*fetch_config_pairs(reads=True), ("safe.directory", str(git_dir)))
    require_housekeeping_off(pairs)
    return config_args(pairs)


def fetch_env(home: Path, url: str, token: str | None) -> dict[str, str]:
    """The environment of a fetch, built from nothing. The token is one URL-scoped header in the environment: it is on
    no command line and in no file."""
    env = git_env(home)
    env["GIT_NO_LAZY_FETCH"] = "1"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
    return env


class UnsafeRepository(RuntimeError):
    """A read command was asked to run in a repository that could fetch lazily: it is a promisor repository or its
    config names a remote. Never run, because the read could reach the network or die at the first missing object."""


def assert_readable(git_dir: Path) -> None:
    pack = git_dir / "objects" / "pack"
    if pack.is_dir() and any(name.endswith(".promisor") for name in os.listdir(pack)):
        raise UnsafeRepository("promisor repository")
    try:
        text = (git_dir / "config").read_text("utf-8", "replace").lower()
    except FileNotFoundError:
        text = ""
    if "promisor" in text or "partialclone" in text:
        raise UnsafeRepository("promisor repository")
    if config_names_a_remote(git_dir):
        raise UnsafeRepository("remote url in config")


_NOT_OUR_REF: Final = re.compile(r"not our ref ([0-9a-f]{40})")


def not_our_ref_sha(stderr: str) -> str | None:
    found = _NOT_OUR_REF.search(stderr)
    return found[1] if found else None


@dataclass(frozen=True, slots=True)
class RunResult:
    returncode: int
    stdout: bytes
    stderr: str
    stopped: bool = False
    stalled: bool = False
    pid: int = 0
    # What the run showed of the host and of git, measured here and fed to the cost model (never to a log):
    elapsed_s: float = 0.0
    first_progress_s: float | None = None  # spawn to the first sign of life: connect plus the server's build
    gap_p99_s: float = 0.0  # p99 of the gaps between signs of life
    peak_anon_bytes: int = 0  # peak anonymous memory of the command and its children


def tree_size(root: Path) -> int:
    """Bytes of every file under ``root`` (0 when it is gone): the growth of a temporary pack is a fetch's sign of life."""
    total = 0
    try:
        for base, _dirs, files in os.walk(root):
            for name in files:
                with contextlib.suppress(OSError):
                    total += os.lstat(os.path.join(base, name)).st_size
    except OSError:
        pass
    return total


def reached_file_limit(root: Path, fsize_bytes: int) -> bool:
    """Whether a file under ``root`` stopped growing exactly at the ``ulimit -f`` the command ran under."""
    limit = ulimit_blocks(fsize_bytes) * FSIZE_BLOCK
    for base, _dirs, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):
                if os.stat(os.path.join(base, name)).st_size >= limit:
                    return True
    return False


@dataclass(frozen=True, slots=True)
class FetchObservation:
    """One finished transport fetch as the cost model learns from it. ``blob_bytes`` is the measured size of what the
    wants named (zero for a tree-only listing, which prices nothing in want mode)."""

    kind: str  # "chunk" | "listing"
    bytes_received: int
    blob_bytes: int
    elapsed_s: float
    first_progress_s: float | None
    gap_p99_s: float
    objects: int = 0
    largest: int = 0
    peak_anon_bytes: int = 0
    # The measured sizes of the blobs this fetch brought: what the next chunk's unknown members are priced at.
    blob_p99_bytes: int = 0

    @classmethod
    def of(
        cls, kind: str, run: RunResult, *, received: int, blob_bytes: int = 0, objects: int = 0, largest: int = 0,
        blob_p99: int = 0,
    ) -> FetchObservation:
        return cls(
            kind, received, blob_bytes, run.elapsed_s, run.first_progress_s, run.gap_p99_s, objects, largest,
            run.peak_anon_bytes, blob_p99,
        )


async def run_git(
    git_args: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    stdin: bytes | None = None,
    fsize_bytes: int | None = None,
    stop: Callable[[], bool] | None = None,
    tick_s: float = 0.25,
    silence_s: float | None = None,
    progress_of: Callable[[], int] | None = None,
    on_spawn: Callable[[int], None] | None = None,
    git_bin: str = "git",
    sample_memory: bool = False,
    weak_life_s: float | None = None,
) -> RunResult:
    """Runs one git command in its own session, draining stderr into a bounded tail. ``stop`` is asked every tick and
    kills the whole group; ``silence_s`` kills it when neither stderr nor ``progress_of()`` (a size, for a growing
    temporary pack) has moved for that long. Progress text, including the host's ``remote:`` lines, is only used as
    a sign of life and is never kept."""
    process = await asyncio.create_subprocess_exec(
        *spawn_argv(git_args, git_bin=git_bin, fsize_bytes=fsize_bytes),
        env=dict(env),
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    if on_spawn is not None:
        on_spawn(process.pid)
    started = time.monotonic()
    seen = {"at": started}
    signs: list[float] = []  # gaps between signs of life, spawn to the first included
    first: list[float] = []
    peak = 0

    def alive(_line: str = "") -> None:
        now = time.monotonic()
        if not first:
            first.append(now - started)
        signs.append(now - seen["at"])
        del signs[:-4096]
        seen["at"] = now

    percents: dict[str, str] = {}
    data_mark = {"at": started}

    def line(text: str) -> None:
        """A progress line is a sign of life; one whose percentage moved (``Compressing objects: 45% (3/7)``) is also
        progress of the work itself, which the host cannot fake with a byte every tenth of a second."""
        alive(text)
        found = _PERCENT.search(text)
        if found and percents.get(found[1]) != found[2]:
            percents[found[1]] = found[2]
            data_mark["at"] = time.monotonic()

    tail = drain_stderr(process.stderr, on_progress=line)

    pipe = process.stdin

    async def feed() -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            if stdin:
                pipe.write(stdin)
                await pipe.drain()
            pipe.close()

    async def collect() -> bytes:
        return await process.stdout.read()  # type: ignore[union-attr]

    feeding = asyncio.ensure_future(feed())
    out = asyncio.ensure_future(collect())
    waiter = asyncio.ensure_future(process.wait())
    stopped = stalled = False
    last_data: object = progress_of() if progress_of else 0
    last_io = 0
    io_mark = 0
    data_at = started  # when the received data (a growing file) last moved
    # Lines on stderr and I/O of the group are weak signs of life (a host can send them for ever without sending the
    # pack): they extend the stall limit only while the data moves, or for ``weak_life_s`` since it last did.
    weak_life = weak_life_s if weak_life_s is not None else (silence_s * 4 if silence_s is not None else None)
    try:
        while True:
            done, _ = await asyncio.wait({waiter}, timeout=tick_s)
            if done:
                break
            if stop is not None and stop():
                stopped = True
            else:
                if progress_of is not None:
                    # A file growing, or the group reading and writing at all: the process group's own I/O is a sign of
                    # life in the phases that print nothing (checking the connectivity of a received pack).
                    data_now, io_now = await asyncio.to_thread(lambda: (progress_of(), group_io_bytes(process.pid)))
                    if data_now != last_data:
                        last_data, data_at = data_now, time.monotonic()
                        alive()
                    elif io_now != last_io:
                        alive()
                    # Group I/O is progress of the work (a connectivity check reads the whole received pack, silently) only
                    # when it is a real volume: a host's trickle of a few bytes a second is not.
                    if io_now - io_mark >= _MEANINGFUL_IO:
                        io_mark, data_at = io_now, time.monotonic()
                    last_io = io_now
                moment = time.monotonic()
                if silence_s is not None and moment - seen["at"] > silence_s:
                    stalled = True
                elif weak_life is not None and progress_of is not None and moment - max(data_at, data_mark["at"]) > weak_life:
                    stalled = True  # alive by its own account, but nothing of the data has arrived for that long
            if sample_memory:
                peak = max(peak, group_rss_anon(process.pid))
            if stopped or stalled:
                kill_group(process.pid)
                await waiter
                break
    except BaseException:
        kill_group(process.pid)
        raise
    finally:
        if not waiter.done():
            kill_group(process.pid)
            await asyncio.shield(waiter)
        feeding.cancel()
    # A straggler outside the session that still holds the pipes must not hold us.
    done, _ = await asyncio.wait({out, tail}, timeout=5 if (stopped or stalled) else None)
    data = out.result() if out in done else b""
    text = tail.result().text() if tail in done else ""
    for task in (out, tail):
        task.cancel()
    # A command that was killed can leave a pipe open (a straggler holding it): close the transport now, not in its
    # destructor, which may run after the event loop is gone.
    with contextlib.suppress(Exception):
        process._transport.close()  # type: ignore[attr-defined]
    if stopped or stalled:
        kill_group(process.pid)  # a member that left the group (setsid) is found by session
    if not first:  # it ended between two looks: the end is the first sign of life it gave
        first.append(time.monotonic() - started)
        signs.append(first[0])
    gaps = sorted(signs)
    p99 = gaps[min(len(gaps) - 1, int(len(gaps) * 0.99))] if gaps else 0.0
    return RunResult(
        process.returncode if process.returncode is not None else -1, data, text, stopped, stalled, process.pid,
        elapsed_s=time.monotonic() - started, first_progress_s=first[0] if first else None, gap_p99_s=p99,
        peak_anon_bytes=peak,
    )
