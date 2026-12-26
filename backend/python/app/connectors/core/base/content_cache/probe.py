"""Startup behaviour probes of git mode. Any failure closes git mode: the connector keeps its per-file REST path.

A probe checks behaviour, not only version strings:
- ``git`` is at or above the floor, and its libcurl, when ``git version --build-options`` names it, is at or above its
  floor (a build that does not print it is left to the image CI's package floor and the behaviour probes);
- ``setpriv`` exists and ``/bin/sh`` honours ``ulimit -c`` and ``ulimit -f`` (read back from ``/proc/self/limits`` of a
  probe child that runs inside the real spawn chain);
- a read command in a repository whose object is missing makes **no request** with the read environment: a fake git that
  ignores ``GIT_NO_LAZY_FETCH`` is still held back by the second layer (empty ``GIT_ALLOW_PROTOCOL``, no remote URL),
  and when both layers are removed the probe sees the request and closes.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import socket
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache.git_spawn import (
    FSIZE_BLOCK,
    read_config,
    run_git,
    safe_directory,
    spawn_argv,
)
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import Mapping

LIBCURL_FLOOR: Final = (7, 88)
_LIBCURL: Final = re.compile(r"libcurl:\s*(\d+)\.(\d+)")


@dataclass(frozen=True, slots=True)
class ProbeResult:
    ok: bool
    reason: str  # a short neutral class when not ok, "ok" otherwise


def libcurl_version(build_options: str) -> tuple[int, int] | None:
    found = _LIBCURL.search(build_options)
    return (int(found[1]), int(found[2])) if found else None


async def probe_git_mode(
    git_bin: str = "git", *, min_git: tuple[int, int] = git_cli.MIN_GIT, libcurl_floor: tuple[int, int] = LIBCURL_FLOOR
) -> ProbeResult:
    version = await git_cli.read_git_version(git_bin)
    if version is None or version < min_git:
        return ProbeResult(False, "git_version")
    if not await _libcurl_ok(git_bin, libcurl_floor):
        return ProbeResult(False, "libcurl_version")
    if not await _chain_ok(git_bin):
        return ProbeResult(False, "spawn_chain")
    if not await _no_lazy_fetch_ok(git_bin):
        return ProbeResult(False, "lazy_fetch")
    return ProbeResult(True, "ok")


async def _libcurl_ok(git_bin: str, floor: tuple[int, int]) -> bool:
    try:
        process = await asyncio.create_subprocess_exec(
            git_bin, "version", "--build-options",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(process.communicate(), 10)
    except (OSError, TimeoutError):
        return False
    found = libcurl_version(out.decode("utf-8", "replace"))
    # Older git builds do not print libcurl in ``--build-options``: the package floor is then the image CI's check, and
    # the behaviour probes below are the runtime one. A version that is printed and below the floor closes git mode.
    return found is None or found >= floor


async def _chain_ok(git_bin: str) -> bool:
    """The chain exists and sets both limits: a probe child prints its own limits through it."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            result = await run_git(
                ["-c", "cat /proc/self/limits"], env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                fsize_bytes=4 * FSIZE_BLOCK, git_bin="/bin/sh", cwd=Path(tmp),
            )
        except OSError:
            return False
    text = result.stdout.decode("utf-8", "replace")
    core = re.search(r"Max core file size\s+(\S+)", text)
    fsize = re.search(r"Max file size\s+(\S+)", text)
    return (
        result.returncode == 0
        and core is not None and core[1] == "0"
        and fsize is not None and fsize[1] == str(4 * FSIZE_BLOCK)
    )


class _CountingServer:
    """A loopback listener that counts connections: a read command that reaches the network shows up here."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.hits = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def port(self) -> int:
        return self.sock.getsockname()[1]

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (TimeoutError, OSError):
                continue
            self.hits += 1
            with contextlib.suppress(OSError):
                conn.close()

    def __enter__(self) -> _CountingServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(2)
        self.sock.close()


async def _no_lazy_fetch_ok(git_bin: str, *, read_env: Mapping[str, str] | None = None) -> bool:
    """A promisor-looking repository with a missing blob, read with the production read environment: 0 requests."""
    with tempfile.TemporaryDirectory() as tmp, _CountingServer() as server:
        home = Path(tmp) / "home"
        home.mkdir()
        repo = Path(tmp) / "r.git"
        env = git_cli.git_env(home, reads=True)
        init = await run_git([*read_config(repo), "init", "--bare", "-q", str(repo)], env=env, git_bin=git_bin)
        if init.returncode != 0:
            return False
        # The tree below names a blob that is not in the repository.
        missing = "0123456789abcdef0123456789abcdef01234567"
        (repo / "config").write_text(
            f"[core]\n\trepositoryformatversion = 1\n[extensions]\n\tpartialClone = origin\n"
            f'[remote "origin"]\n\turl = http://127.0.0.1:{server.port}/x.git\n\tpromisor = true\n'
            "\tpartialclonefilter = blob:none\n"
        )
        probe_env = dict(read_env) if read_env is not None else env
        # Not through ``read_config``: that refuses a config naming a remote, which is exactly what is probed.
        argv = spawn_argv(
            [*git_cli.config_args((safe_directory(repo),)), "--git-dir", str(repo), "cat-file", "-p", missing], git_bin=git_bin, fsize_bytes=0
        )
        process = await asyncio.create_subprocess_exec(
            *argv, env=probe_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        try:
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            git_cli.kill_group(process.pid)
            return False
        await asyncio.sleep(0.1)
        return server.hits == 0
