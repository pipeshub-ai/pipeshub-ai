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

# http.curloptResolve arrived in git 2.37: an older git could not be held to the checked address.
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

    def decoded_path(self) -> str | None:
        """The path as text, or ``None`` when it is not valid UTF-8 (never collapsed into another name)."""
        try:
            return self.path.decode("utf-8")
        except UnicodeDecodeError:
            return None


def iter_ls_tree(chunks: Iterable[bytes]) -> Iterator[TreeEntry]:
    """``git ls-tree -r -t -z``'s ``<mode> <type> <sha>\\t<path>`` records, from a stream of byte chunks cut anywhere."""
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
    parts = meta.split(b" ")
    if len(parts) != 3 or not path:
        return None
    return TreeEntry(parts[0], parts[1], parts[2], path)


def kill_group(pid: int) -> None:
    """SIGKILL to the process group started with ``start_new_session=True``, and to any member of its session that
    left the group (``setsid`` again)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    for member in session_members(pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(member, signal.SIGKILL)


def session_members(session: int) -> list[int]:
    """The processes whose session id is ``session`` (Linux ``/proc``; none elsewhere)."""
    found: list[int] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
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
        if len(fields) > 3 and fields[3] == str(session) and int(name) != os.getpid():
            found.append(int(name))
    return found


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


def without_remote_lines(stderr: str) -> str:
    """git's stderr minus the lines the server wrote (``remote: ...``): that text is the host's, never ours to show."""
    return "\n".join(line for line in stderr.splitlines() if not line.startswith("remote:"))


@dataclass(frozen=True, slots=True)
class GitFailure:
    """A neutral class of failure; ``detail`` is a status code or a fsck message id, never git's text."""

    kind: str
    detail: str | None = None


_SIGXFSZ: Final = int(signal.SIGXFSZ)


def classify_failure(stderr: str, returncode: int | None = None) -> GitFailure:
    """The class of a failed git command from its stderr (and exit code): ``redirect``, ``ref_not_found``,
    ``not_our_ref``, ``auth``, ``not_found``, ``fsck(<msg-id>)``, ``tls``, ``disk``, ``memory``, ``http_status(<n>)``,
    ``stopped``, ``other``. A 401 is reported by git as a refused prompt, a 404 as a missing repository: the words
    are matched, not only numbers."""
    text = stderr.lower()
    if re.search(r"returned error: 30[0-9]|redirect", text):
        return GitFailure("redirect")
    if "remote branch" in text and "not found" in text:
        return GitFailure("ref_not_found")
    if "not our ref" in text:
        return GitFailure("not_our_ref")
    if re.search(r"returned error: (401|403)|authentication|could not read username", text):
        return GitFailure("auth")
    if re.search(r"returned error: 404|not found", text):
        return GitFailure("not_found")
    if "fsck" in text or "bad object" in text or "malformed" in text:
        found = re.search(r"object \S+: (\w+)", stderr)
        return GitFailure("fsck", found[1] if found else None)
    if "ssl" in text or "certificate" in text or "tls" in text:
        return GitFailure("tls")
    if returncode == -_SIGXFSZ or re.search(r"no space left|disk quota|file size limit", text):
        return GitFailure("disk")
    if re.search(r"out of memory|cannot allocate memory|unable to create thread", text):
        return GitFailure("memory")
    status = re.search(r"returned error: (\d{3})", text)
    if status:
        return GitFailure("http_status", status[1])
    if returncode is not None and returncode < 0:
        return GitFailure("stopped", str(-returncode))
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
    "kill_group",
    "read_git_version",
    "remote_url_args",
    "session_members",
    "without_remote_lines",
]
