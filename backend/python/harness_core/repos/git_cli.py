"""One hardened way to run git against a repository that must be treated as hostile.

The primitives every caller that runs git on untrusted content shares; each caller keeps its own messages and policy
on top (``fetch`` maps a failure to the harness's refusals):

- **config**: ``-c`` pairs for every command (``HARDENED_BASE``), with the transport chosen per kind of command: a fetch
  may use https, a read command may not use any transport (``FETCH_TRANSPORT`` / ``READ_TRANSPORT``).
- **environment**: built from nothing (``git_env``), never from the process's. For a read command
  ``GIT_ALLOW_PROTOCOL`` is empty: git documents that variable as overriding ``protocol.*.allow``, so a config value
  alone would not stop a lazy fetch of a missing object. Keep the remote URL out of the repository's config as well
  (``remote_url_args`` passes it on a fetch only; ``config_names_a_remote`` checks).
- **version**: ``read_git_version`` and ``git_version``.
- **ls-tree**: ``iter_ls_tree`` parses ``git ls-tree -r -t -z`` as a stream of raw-byte entries.
- **processes**: ``kill_group`` (the process group, and any member of its session that left the group) and
  ``drain_stderr`` (read continuously, bounded tail, so a chatty git never blocks on a full pipe).
- **failures**: ``classify_failure`` gives a neutral class from git's own text; it never returns text.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

# http.curloptResolve (the harness fetch pins the checked address with it; the connector's git probe refuses an older git too) arrived in git 2.37.
MIN_GIT: Final = (2, 37)

HARDENED_BASE: Final = (
    ("protocol.allow", "never"),
    ("protocol.file.allow", "never"),
    ("protocol.ext.allow", "never"),
    ("http.followRedirects", "false"),
    ("http.proxy", ""),
    ("core.hooksPath", "/dev/null"),
    ("core.fsmonitor", "false"),
    ("core.askPass", ""),
    ("credential.helper", ""),
    ("submodule.recurse", "false"),
    ("transfer.fsckObjects", "true"),
    ("fetch.fsckObjects", "true"),
    ("init.templateDir", ""),
    ("filter.lfs.process", ""),
    ("filter.lfs.smudge", ""),
    ("filter.lfs.required", "false"),
)
FETCH_TRANSPORT: Final = (("protocol.https.allow", "always"),)
READ_TRANSPORT: Final = (("protocol.https.allow", "never"),)
# Nothing a command of ours needs, and each can start a background process that outlives it.
HOUSEKEEPING_OFF: Final = (
    ("gc.auto", "0"),
    ("gc.autoDetach", "false"),
    ("maintenance.auto", "false"),
    ("fetch.writeCommitGraph", "false"),
)


def config_pairs(*, reads: bool = False) -> tuple[tuple[str, str], ...]:
    """The hardened pairs for a fetch, or for a command that only reads the repository (``reads``)."""
    return (*HARDENED_BASE, *(READ_TRANSPORT if reads else FETCH_TRANSPORT))


def config_args(pairs: Iterable[tuple[str, str]]) -> list[str]:
    args: list[str] = []
    for key, value in pairs:
        args += ["-c", f"{key}={value}"]
    return args


def remote_url_args(url: str) -> list[str]:
    """The remote's URL for one fetch, on the command line: it is not a secret, and a repository whose config has no
    URL cannot lazily fetch anything from anywhere."""
    return ["-c", f"remote.origin.url={url}"]


def config_names_a_remote(git_dir: Path) -> bool:
    """Whether the repository's own config names a remote URL (a read command's repository should have none)."""
    try:
        text = (git_dir / "config").read_text("utf-8", "replace")
    except FileNotFoundError:
        return False
    return re.search(r"^\s*url\s*=", text, re.MULTILINE | re.IGNORECASE) is not None


def git_env(home: Path, *, reads: bool = False) -> dict[str, str]:
    """The command's whole environment: nothing of the process's (no proxy, token or config) reaches git."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "SSH_ASKPASS": "/bin/false",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_ALLOW_PROTOCOL": "" if reads else "https",
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
    }
    if reads:
        env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def git_version(text: str) -> tuple[int, int] | None:
    found = re.search(r"git version (\d+)\.(\d+)", text)
    return (int(found[1]), int(found[2])) if found else None


async def read_git_version(git_bin: str, *, timeout_s: float = 10.0) -> tuple[int, int] | None:
    """``git --version`` of the pinned binary. ``OSError`` (not runnable) and ``TimeoutError`` are the caller's."""
    process = await asyncio.create_subprocess_exec(
        git_bin, "--version", env={"PATH": "/usr/bin:/bin"}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout_s)
    except TimeoutError:
        kill_group(process.pid)
        raise
    return git_version(out.decode("ascii", "replace"))


@dataclass(frozen=True, slots=True)
class TreeEntry:
    mode: bytes
    kind: bytes
    sha: bytes
    path: bytes
    # A file's bytes, listed with ``-l``; 0 without it and for a folder.
    size: int = 0

    def decoded_path(self) -> str | None:
        """The path as text, or ``None`` when it is not valid UTF-8 (never collapsed into another name)."""
        try:
            return self.path.decode("utf-8")
        except UnicodeDecodeError:
            return None


def iter_ls_tree(chunks: Iterable[bytes]) -> Iterator[TreeEntry]:
    """``git ls-tree -r -t -z``'s ``<mode> <type> <sha>\\t<path>`` records (``-l`` adds the size), from a stream of byte
    chunks cut anywhere."""
    pending = b""
    for chunk in chunks:
        pending += chunk
        *records, pending = pending.split(b"\0")
        for record in records:
            entry = _tree_entry(record)
            if entry is not None:
                yield entry
    entry = _tree_entry(pending)
    if entry is not None:
        yield entry


def _tree_entry(record: bytes) -> TreeEntry | None:
    meta, _, path = record.partition(b"\t")
    parts = meta.split()
    if len(parts) not in (3, 4) or not path:
        return None
    size = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0
    return TreeEntry(parts[0], parts[1], parts[2], path, size)


def kill_group(pid: int) -> None:
    """SIGKILL to the process group started with ``start_new_session=True``, to any member of its session that left
    the group, and to every descendant of ``pid`` by the parent-pid tree, so a child that called ``setsid`` (a new
    session and group, as git's detached gc does) is still reached. The tree is read before the signal: once the
    leader is dead its children are reparented and the chain is lost."""
    table = _process_table()
    doomed = {m for m, (_ppid, _pgrp, session) in table.items() if session == pid}
    doomed |= _descendants(table, pid)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    for member in doomed:
        if member != os.getpid():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(member, signal.SIGKILL)


def session_members(session: int) -> list[int]:
    """The processes whose session id is ``session`` (Linux ``/proc``; none elsewhere)."""
    return [m for m, (_ppid, _pgrp, sid) in _process_table().items() if sid == session and m != os.getpid()]


def descendants(pid: int) -> list[int]:
    """Every process below ``pid`` in the parent-pid tree."""
    return sorted(_descendants(_process_table(), pid))


def _descendants(table: dict[int, tuple[int, int, int]], pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for member, (ppid, _pgrp, _sid) in table.items():
        children.setdefault(ppid, []).append(member)
    found: set[int] = set()
    todo = [pid]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found and child != os.getpid():
                found.add(child)
                todo.append(child)
    return found


def _process_table() -> dict[int, tuple[int, int, int]]:
    """``{pid: (ppid, pgrp, session)}`` from one pass over ``/proc`` (empty where there is none)."""
    table: dict[int, tuple[int, int, int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                stat = handle.read().decode("ascii", "replace")
        except OSError:
            continue
        # ``pid (comm) state ppid pgrp session ...``: comm may hold spaces and parentheses, so split after the last one.
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) > 3:
            try:
                table[int(name)] = (int(fields[1]), int(fields[2]), int(fields[3]))
            except ValueError:
                continue
    return table


@dataclass(slots=True)
class StderrTail:
    """What ``drain_stderr`` kept: the last bytes git wrote, however much it wrote."""

    limit: int
    data: bytes = b""
    total: int = 0

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        self.data = (self.data + chunk)[-self.limit :]

    def text(self) -> str:
        return self.data.decode("utf-8", "replace")


def drain_stderr(
    stream: asyncio.StreamReader, *, tail_bytes: int = 64 * 1024, on_progress: Callable[[str], None] | None = None
) -> asyncio.Task[StderrTail]:
    """Reads ``stream`` to its end in the background so git never blocks on a full pipe; keeps the last
    ``tail_bytes`` and hands each progress line (git ends them with a carriage return) to ``on_progress``."""

    async def run() -> StderrTail:
        tail = StderrTail(tail_bytes)
        line = b""
        while chunk := await stream.read(8192):
            tail.feed(chunk)
            if on_progress is None:
                continue
            *lines, line = re.split(rb"[\r\n]", line + chunk)
            line = line[-4096:]
            for text in lines:
                if text:
                    on_progress(text.decode("utf-8", "replace"))
        return tail

    return asyncio.ensure_future(run())


_NOT_OUR_REF_LINE = re.compile(r"^fatal: (?:git )?(?:remote error: )?(?:git )?upload-pack: not our ref [0-9a-f]{40,64}$")


def without_remote_lines(stderr: str) -> str:
    """git's stderr minus the lines the server wrote: ``remote: ...`` and ``fatal: remote error: ...`` (git's echo of an error
    packet the host sent): that text is the host's, never ours to show or to classify by. The one exception is the protocol's
    own ``not our ref <40-hex sha>`` answer to a want, which is how a missing object is told; a host can steer only into that
    class, and only by naming a sha (which the caller checks against the wants it sent)."""
    return "\n".join(
        line
        for line in stderr.splitlines()
        if _NOT_OUR_REF_LINE.match(line) or not line.startswith(("remote:", "fatal: remote error:"))
    )


@dataclass(frozen=True, slots=True)
class GitFailure:
    """A neutral class of failure; ``detail`` is a status code or a fsck message id, never git's text."""

    kind: str
    detail: str | None = None


# Windows has no SIGXFSZ, and the module must still import there; 25 is its number on Linux and macOS.
_SIGXFSZ: Final = int(getattr(signal, "SIGXFSZ", 25))


def classify_failure(stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> GitFailure:
    """The class of a failed git command from its stderr (and exit code): ``redirect``, ``ref_not_found``,
    ``not_our_ref``, ``object_format``, ``auth``, ``not_found``, ``fsck(<msg-id>)``, ``tls``, ``disk``, ``memory``, ``http_status(<n>)``,
    ``stopped``, ``transport``, ``other``. A 401 is reported by git as a refused prompt, a 404 as a missing repository: the words
    are matched, not only numbers. ``hit_file_limit``: the caller saw a file stop growing exactly at the
    ``ulimit -f`` it ran under; git reports the index-pack it lost to SIGXFSZ only as ``invalid index-pack output``
    (exit 128), so that text with a file at the limit is a disk breach. The host's own ``remote:`` lines never take
    part: only git's text decides the class, so a repository cannot steer it."""
    stderr = without_remote_lines(stderr)
    text = stderr.lower()
    if re.search(r"returned error: 30[0-9]|redirect", text):
        return GitFailure("redirect")
    if "remote branch" in text and "not found" in text:
        return GitFailure("ref_not_found")
    if "not our ref" in text:
        return GitFailure("not_our_ref")
    if re.search(r"mismatched algorithms|object[- ]format|hash algorithm", text):
        return GitFailure("object_format")  # a SHA-256 repository: git mode is for SHA-1 hosts, the API lists it
    if re.search(r"returned error: (401|403)|authentication|could not read username", text):
        return GitFailure("auth")
    if re.search(r"returned error: 404|not found", text):
        return GitFailure("not_found")
    if "fsck" in text or "bad object" in text or "malformed" in text:
        found = re.search(r"object \S+: (\w+)", stderr)
        return GitFailure("fsck", found[1] if found else None)
    if "ssl" in text or "certificate" in text or "tls" in text:
        return GitFailure("tls")
    if returncode == -_SIGXFSZ or re.search(r"no space left|disk quota|file size limit|died of signal 25", text):
        return GitFailure("disk")
    if hit_file_limit and "invalid index-pack output" in text:
        return GitFailure("disk")
    if re.search(r"out of memory|cannot allocate memory|unable to create thread", text):
        return GitFailure("memory")
    status = re.search(r"returned error: (\d{3})", text)
    if status:
        return GitFailure("http_status", status[1])
    if returncode is not None and returncode < 0:
        return GitFailure("stopped", str(-returncode))
    if re.search(r"could not resolve (host|proxy)|failed to connect to|couldn't connect to server|connection (refused|reset|timed out)|network is unreachable", text):
        return GitFailure("transport")  # curl's words: the host could not be reached (not a local failure)
    return GitFailure("other")


__all__ = [
    "FETCH_TRANSPORT",
    "HARDENED_BASE",
    "HOUSEKEEPING_OFF",
    "MIN_GIT",
    "READ_TRANSPORT",
    "GitFailure",
    "StderrTail",
    "TreeEntry",
    "classify_failure",
    "config_args",
    "config_names_a_remote",
    "config_pairs",
    "drain_stderr",
    "git_env",
    "git_version",
    "iter_ls_tree",
    "descendants",
    "kill_group",
    "read_git_version",
    "remote_url_args",
    "session_members",
    "without_remote_lines",
]
