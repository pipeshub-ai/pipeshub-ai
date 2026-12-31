"""Running git on a hostile repository: the spawn chain, the environment, the fsck policy and the process watch.

Every command goes through ``setpriv --pdeathsig KILL -- /bin/sh -c 'ulimit -c 0 && ulimit -f "$1" && shift && exec
"$@"'``: git dies with its parent, writes no core file (which would hold the token), and cannot write a file larger
than the chunk's budget. ``prlimit`` is not in the product image, and no Python runs between fork and exec.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import certifi

from app.connectors.core.base.content_cache.rss_ledger import (
    group_rss_anon,
)
from app.utils.web_fetch_proxy import proxy_ca_file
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


# The bundles written by ``_with_public_roots``: the certificates of the server's file -> the file git is given.
_bundles: dict[bytes, str] = {}


def _with_public_roots(ca_file: str) -> str | None:
    """The server's CA file with the public roots added, as one file: git trusts nothing but the file it is given, so with a
    file that holds only a private CA it would refuse github.com. None when the server's file cannot be read, so that git
    keeps its own roots. The server's file as it is when no combined one can be written: it is set for the private host,
    which would fail without it, and set up as documented it holds the public roots already."""
    try:
        own = Path(ca_file).read_bytes()
    except OSError:
        return None
    if (made := _bundles.get(own)) and os.path.exists(made):
        return made
    path = None
    try:
        public = Path(certifi.where()).read_bytes()
        fd, path = tempfile.mkstemp(prefix="git-ca-", suffix=".pem")
        with os.fdopen(fd, "wb") as out:
            out.write(own + b"\n" + public)
    except OSError:
        if path:
            with contextlib.suppress(OSError):
                os.unlink(path)
        return ca_file
    atexit.register(Path(path).unlink, missing_ok=True)
    _bundles[own] = path
    return path


def fetch_config(
    git_dir: Path, url: str, *, threads: int, ca_file: str | None = None, resolve: Sequence[str] = (),
) -> list[str]:
    """``-c`` pairs of a blob-by-sha fetch. No ``core.bigFileThreshold`` (git's default is kept); a pack is always
    kept (``unpackLimit=1``) because the chunk's members are read from its index; the URL is on argv only. ``resolve``:
    ``http.curloptResolve`` entries (``host:port:address[,address]``) that hold the connection to checked addresses.
    ``ca_file``: by default the CA bundle the server is set up with, and the public roots. git's environment is built from nothing, so it is
    told here, or a host behind a private certificate would answer the API and refuse every fetch."""
    if not ca_file and (ca_file := proxy_ca_file()) and not os.path.isdir(ca_file):
        ca_file = _with_public_roots(ca_file)
    pairs = [
        *fetch_config_pairs(),
        ("pack.threads", str(threads)),
        ("fetch.unpackLimit", "1"),
        ("transfer.unpackLimit", "1"),
        safe_directory(git_dir),
    ]
    if ca_file:
        # OpenSSL takes a folder of hashed certificates too; git has a setting of its own for one.
        pairs.append(("http.sslCAPath" if os.path.isdir(ca_file) else "http.sslCAInfo", ca_file))
    pairs.extend(("http.curloptResolve", entry) for entry in resolve)
    require_housekeeping_off(pairs)
    return [*config_args(pairs), "-c", f"remote.origin.url={url}"]


def safe_directory(git_dir: Path) -> tuple[str, str]:
    """The one ``safe.directory`` pair this package writes: exactly the cache repository being read (an absolute path of this
    connector's own cache), never ``*`` and never a pattern. A cache volume restored or shared between replicas can hold
    repositories another uid owns; git then refuses them unless the repository is named."""
    text = str(git_dir)
    if not git_dir.is_absolute() or "*" in text or "\n" in text or text.strip() != text:
        raise ValueError("safe.directory names exactly one absolute repository path")
    return ("safe.directory", text)


def read_config(git_dir: Path) -> list[str]:
    pairs = (*fetch_config_pairs(reads=True), safe_directory(git_dir))
    require_housekeeping_off(pairs)
    return config_args(pairs)


# The Basic user GitHub takes with an access token; a host that takes another (GitLab: ``oauth2``) says so in its ``GitHost``.
DEFAULT_BASIC_USER: Final = "x-access-token"


def fetch_env(home: Path, url: str, token: str | None, user: str = DEFAULT_BASIC_USER) -> dict[str, str]:
    """The environment of a fetch, built from nothing. The token is one URL-scoped header in the environment: it is on
    no command line and in no file. ``user`` is the host's Basic user (the token is the password)."""
    env = git_env(home)
    env["GIT_NO_LAZY_FETCH"] = "1"
    if token:
        basic = base64.b64encode(f"{user}:{token}".encode()).decode()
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
# The exit code ``run_git`` reports for a command that exited while something outside it still held its pipes: its output
# is not known to be complete. Positive, so every caller's ``returncode`` check fails it and ``classify_failure`` reads it
# as "other"; a negative code would read as a signal ("stopped").
PIPES_HELD_EXIT: Final = 255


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
    # Which limit ended it: "first_byte" or "deadline" (empty when it was not killed for time).
    stall: str = ""
    # Bytes received when it ended (growth of ``progress_of`` since it started): a killed fetch's real rate sample.
    progress_bytes: int = 0
    # What the run showed of the host and of git, measured here and fed to the cost model (never to a log):
    elapsed_s: float = 0.0
    first_progress_s: float | None = None  # spawn to the first byte received: connect plus the server's enumeration and build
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
    objects: int = 0
    largest: int = 0
    peak_anon_bytes: int = 0
    # The measured sizes of the blobs this fetch brought: what the next chunk's unknown members are priced at.
    blob_p99_bytes: int = 0
    # The size of the work known before the fetch: tree entries of a listing, wants of a chunk.
    units: int = 0
    # Killed at its deadline (not finished): ``bytes_received`` over ``elapsed_s`` is a rate sample, ``expected_bytes`` what it was
    # expected to bring.
    killed: bool = False
    expected_bytes: float = 0.0

    @classmethod
    def of(
        cls, kind: str, run: RunResult, *, received: int, blob_bytes: int = 0, objects: int = 0, largest: int = 0,
        blob_p99: int = 0, units: int = 0, killed: bool = False, expected_bytes: float = 0.0,
    ) -> FetchObservation:
        return cls(
            kind, received, blob_bytes, run.elapsed_s, run.first_progress_s, objects, largest,
            run.peak_anon_bytes, blob_p99, units, killed, expected_bytes,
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
    first_byte_s: float | None = None,
    deadline_s: float | None = None,
    progress_of: Callable[[], int] | None = None,
    on_spawn: Callable[[int], None] | None = None,
    git_bin: str = "git",
    sample_memory: bool = False,
) -> RunResult:
    """Runs one git command in its own session, draining stderr into a bounded tail.

    Life is measured one way only: **bytes received**, as ``progress_of()`` (the size of what git has written to its
    object store: a growing temporary pack is the transport's data, which a host cannot fake with text). Nothing git prints
    is a sign of life: stderr is attacker-controlled and size-blind, so it is read for the failure class and never
    trusted for time. Two derived limits bound what a host can cost:

    * ``first_byte_s``: no byte has arrived by then (the server enumerates before it sends; the limit scales with the work
      and the account's own observed first-byte times, see ``source_choice.first_byte_limit_s``);
    * ``deadline_s``: the whole command, from the bytes expected over a low percentile of the observed throughput
      (``source_choice.deadline_s``). It covers the silent phases after the pack is in (the connectivity check) and a host
      that drips bytes; a host can hold a fetch no longer than that.
    ``stop`` is asked every tick and kills the whole group."""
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
    first: list[float] = []  # seconds from the spawn to the first byte received
    peak = 0
    tail = drain_stderr(process.stderr)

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
    stall = ""
    last_data = progress_of() if progress_of else 0
    baseline = last_data
    # While no byte has come, the store is looked at often enough to stamp the first byte close to when it arrives (a fraction
    # of the limit, not the runner's tick): the stamp is what the first-byte history is learned from.
    quick = min(tick_s, max(0.01, min(0.05, (first_byte_s or tick_s) / 20)))  # sampling resolution: 50 ms at most
    # After the command has exited, how long its pipes may stay open (a daemon outside the process tree can hold them): the
    # time the fetch is allowed for its first byte, or for the whole run when that is the only limit.
    grace = min((limit for limit in (first_byte_s, deadline_s) if limit), default=5.0)
    exited_at: float | None = None
    straggler = False
    try:
        while True:
            done, _ = await asyncio.wait({waiter}, timeout=tick_s if first or progress_of is None else quick)
            if done:
                break
            if process.returncode is not None:  # exited, but something still holds its pipes
                exited_at = exited_at or time.monotonic()
                if time.monotonic() - exited_at >= grace:
                    straggler = True  # the transport is closed below, once, for every way out
                    break
                continue
            if stop is not None and stop():
                stopped = True
            else:
                moment = time.monotonic()
                if progress_of is not None and not first and await asyncio.to_thread(progress_of) != last_data:
                    first.append(moment - started)
                if first_byte_s is not None and not first and moment - started > first_byte_s:
                    stalled, stall = True, "first_byte"
                elif deadline_s is not None and moment - started > deadline_s:
                    stalled, stall = True, "deadline"
            if sample_memory:
                peak = max(peak, group_rss_anon(process.pid))
            if stopped or stalled:
                kill_group(process.pid)
                await asyncio.wait({waiter}, timeout=grace)
                if not waiter.done():  # a daemon outside the tree holds the pipes: the transport is closed below, then go on
                    straggler = True
                break
    except BaseException:
        kill_group(process.pid)
        raise
    finally:
        if not waiter.done() and not straggler:
            kill_group(process.pid)
            await asyncio.shield(waiter)
        feeding.cancel()
    # A straggler outside the session that still holds the pipes must not hold us. That includes a clean exit: when the
    # exit was reaped before the first look, ``process.wait()`` returns at once while the pipes may still be open.
    done, _ = await asyncio.wait({out, tail}, timeout=grace)
    data = out.result() if out in done else b""
    text = tail.result().text() if tail in done else ""
    held = not (stopped or stalled) and len(done) < 2  # exited, but its output never reached its end
    for task in (out, tail):
        task.cancel()
    if stopped or stalled:
        kill_group(process.pid)  # a member that left the group (setsid) is found by session
    with contextlib.suppress(Exception):  # a killed command can leave a pipe open: close the transport here, not in its destructor
        process._transport.close()  # type: ignore[attr-defined]
    if not waiter.done():
        waiter.cancel()  # a straggler held the pipes: the process was reaped, nothing is left to wait for
    # it ended between two looks, having received bytes: its end is the first byte's upper bound
    if (
        not first and progress_of is not None and not stopped and not stalled and not held and process.returncode == 0
        and await asyncio.to_thread(progress_of) != last_data
    ):
        first.append(time.monotonic() - started)
    if held:
        returncode = PIPES_HELD_EXIT
    else:
        returncode = process.returncode if process.returncode is not None else -1
    return RunResult(
        returncode, data, text, stopped, stalled, process.pid, stall,
        elapsed_s=time.monotonic() - started, first_progress_s=first[0] if first else None, peak_anon_bytes=peak,
        progress_bytes=max(0, (await asyncio.to_thread(progress_of) - baseline) if progress_of is not None else 0),
    )
