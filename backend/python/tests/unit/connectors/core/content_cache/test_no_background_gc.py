"""TG-28: with the housekeeping-off set no fetch leaves a background gc behind; without it git repacks on its own."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.lifecycle import (
    background_leftovers,
    fetch_config_pairs,
    spawn_owned,
)
from harness_core.repos.git_cli import HOUSEKEEPING_OFF, config_args
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    commit,
    git,
    working_copy,
)

if TYPE_CHECKING:
    from pathlib import Path

FETCHES = 5


async def _run_fetches(tmp_path: Path, pairs: list[tuple[str, str]]) -> tuple[int, list[str]]:
    seed = working_copy(tmp_path / "seed")
    commit(seed, "a.txt", "0\n")
    server = tmp_path / "srv"
    bare = bare_repository(server, "r", seed)
    host = GitHttpHost(root=server)
    base = await host.start()
    client = tmp_path / "client.git"
    git("init", "-q", "--bare", "-b", "main", str(client))
    leftovers: list[str] = []
    try:
        for i in range(FETCHES):
            commit(seed, f"f{i}.txt", f"{i}\n" * 50)
            git("push", "-q", str(bare), "main", cwd=seed)
            argv = ["git", *config_args(pairs), "-c", "protocol.http.allow=always", "-c", "gc.autoPackLimit=1",
                    "-c", "fetch.unpackLimit=1", "-c", "transfer.unpackLimit=1",
                    "-C", str(client), "fetch", "--no-tags", "--no-write-fetch-head",
                    f"{base}/r.git", "+refs/heads/main:refs/heads/main"]  # fmt: skip
            proc, owner = await spawn_owned(
                argv, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_ALLOW_PROTOCOL": "http",
                           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
                cwd=tmp_path, budget_bytes=64 << 20, owner_path=layout.owner_file(tmp_path),
            )  # fmt: skip
            _, err = await proc.communicate()
            assert proc.returncode == 0, err.decode()
            leftovers += background_leftovers(client, owner.pgid)
        await asyncio.sleep(0.3)
        deadline = time.monotonic() + 5
        while (client / "gc.pid").exists() and time.monotonic() < deadline:  # noqa: ASYNC110  (polls another process's state; there is no event to await)
            await asyncio.sleep(0.05)
    finally:
        await host.stop()
    packs = len(list((client / "objects" / "pack").glob("*.pack")))
    return packs, leftovers


async def test_no_background_gc_or_escape(tmp_path: Path) -> None:
    pairs = [*fetch_config_pairs()[len(fetch_config_pairs()) - len(HOUSEKEEPING_OFF) :]]
    packs, leftovers = await _run_fetches(tmp_path, pairs)
    assert leftovers == []
    assert packs == FETCHES, "nothing may repack the fetched packs"


async def test_without_the_housekeeping_pairs_git_repacks_by_itself(tmp_path: Path) -> None:
    """The control that proves the test above can fail: gc.auto on lets a fetch consolidate packs in the background."""
    packs, _ = await _run_fetches(tmp_path, [("gc.auto", "1"), ("gc.autoDetach", "true")])
    assert packs < FETCHES
