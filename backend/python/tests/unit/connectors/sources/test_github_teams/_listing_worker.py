"""A process that refreshes a listing repository and kills itself (SIGKILL) at one step: the real-kill half of TG-12.

usage: _listing_worker.py CACHE URL CA HEAD STEP   (STEP is a to h; see test_git_kill_matrix.py)
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

from app.connectors.core.base.content_cache import lifecycle
from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.sources.github_teams import git_source as gs
from app.connectors.sources.github_teams.git_source import GitFetchRunner, ListingRepo


def die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


class Never:
    def reason(self) -> None:
        return None


async def main(cache: Path, url: str, ca: str, head: str, step: str) -> None:
    home = cache / ".git-home"
    home.mkdir(parents=True, exist_ok=True)

    def on_spawn(directory: Path, pid: int) -> None:
        lifecycle.record_group(directory.parent if directory.name == "repo" else directory, pid)
        if step == "a":
            die()  # git just started: nothing has been received
        if step == "b":
            time.sleep(0.15)  # git is talking to the host
            die()

    runner = GitFetchRunner("git", url, lambda: "tok", home, ca_file=ca, on_spawn=on_spawn, tick_s=0.01)
    repo = ListingRepo(cache, runner, home=home, claim=lifecycle.claim)
    real_tree_bytes = gs._tree_bytes

    if step == "c":
        def watch(path: Path) -> int:
            pack = path / "objects" / "pack"
            if pack.is_dir() and any(n.startswith(("tmp_pack", "pack-")) for n in os.listdir(pack)):
                die()  # the pack is arriving or being resolved
            return real_tree_bytes(path)

        gs._tree_bytes = watch
    real_run = repo._run_git

    async def run_git(r: Path, *args: str, init: bool = False) -> None:
        await real_run(r, *args, init=init)
        if step == "d" and "update-ref" in args:
            die()
        if step == "e" and "rev-parse" in args:
            die()

    repo._run_git = run_git  # type: ignore[method-assign]
    if step == "f":
        real_replace = os.replace

        def replace(src: object, dst: object) -> None:
            if str(src).endswith(".tmp"):
                die()  # the pointer's temporary file is written, not yet renamed
            real_replace(src, dst)

        gs.os.replace = replace  # type: ignore[assignment]
    if step == "g":
        real_swap = repo._swap_pointer

        def swap(key: RepoKey, name: str) -> None:
            real_swap(key, name)
            die()  # the pointer is swapped; nothing was removed (the sweeper does that)

        repo._swap_pointer = swap  # type: ignore[method-assign]
    if step == "h":
        real_exec = asyncio.create_subprocess_exec

        async def create(*argv: str, **kw: object) -> asyncio.subprocess.Process:
            proc = await real_exec(*argv, **kw)
            if argv and argv[0] == "/bin/cp":
                die()  # mid-copy of the staging version
            return proc

        asyncio.create_subprocess_exec = create  # type: ignore[assignment]
    await repo.refresh(RepoKey("org1", "conn1", "42"), head, stop=Never())
    if step in {"a", "b", "c", "d", "e", "f", "g", "h"}:
        die()  # the step was not reached (a very fast fetch): still a kill, after the version was published


if __name__ == "__main__":
    cache, url, ca, head, step = sys.argv[1:6]
    asyncio.run(main(Path(cache), url, ca, head, step))
