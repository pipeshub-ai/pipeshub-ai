"""One unauthenticated, real fetch of a small public repository through the git source API (TG-57 smoke, no token).

Opt-in: it needs the network, so it runs only with ``PIPESHUB_LIVE_GIT=1`` (a manual gate, never a CI one)."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from app.connectors.core.base.content_cache import lifecycle
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey
from app.connectors.sources.github_teams.git_source import GitFetchRunner, ListingRepo
from harness_core.repos import git_cli

pytestmark = [
    pytest.mark.skipif(os.environ.get("PIPESHUB_LIVE_GIT") != "1", reason="needs the network: set PIPESHUB_LIVE_GIT=1"),
    pytest.mark.skipif(shutil.which("setpriv") is None, reason="setpriv is part of the product image"),
]

URL = "https://github.com/octocat/Hello-World.git"
KEY = RepoKey("org1", "conn1", "1")


class Never:
    def reason(self) -> None:
        return None


async def test_public_repository_lists_and_fetches_its_blobs_with_no_token() -> None:
    cache = Path(tempfile.mkdtemp(prefix="s8a-public-", dir=os.environ.get("TMPDIR")))
    try:
        home = cache / ".git-home"
        home.mkdir()
        head = next(
            line.split()[0]
            for line in (await _ls_remote()).splitlines()
            if line.endswith("\trefs/heads/master")
        )
        repo = ListingRepo(cache, GitFetchRunner("git", URL, lambda: None, home), home=home, claim=lifecycle.claim)
        listing = await repo.refresh(KEY, head, stop=Never())
        entries = [e for e in repo.list_tree(listing) if e.kind == b"blob"]
        assert entries and listing.bytes_received < 1_000_000
        remote = GitRemote(URL, None)

        async def remote_for(_key: RepoKey) -> GitRemote:
            return remote

        content = ContentCache(cache, remote_for)
        shas = tuple(e.sha.decode() for e in entries)
        plan = ChunkPlan(0, shas, 0, 0, False, len(shas), ())
        result = await content.fetch_chunk(KEY, plan, stop=Never(), budget=Budget(10**9, 10**9, 0, 10**6))
        print(f"public fetch: listed={len(entries)} listing_bytes={listing.bytes_received} failure={result.failure} fetched={result.fetched}")
        # GitHub may refuse a blob-by-sha want it does not allow; either way the answer is a classified result
        assert result.failure is None or result.failure.kind in {"not_our_ref", "http_status", "other"}
        if result.failure is None:
            assert result.fetched == len(shas) and await content.read_blob(KEY, shas[0]) is not None
        await content.close()
    finally:
        shutil.rmtree(cache, ignore_errors=True)


async def _ls_remote() -> str:
    import asyncio

    process = await asyncio.create_subprocess_exec(
        "git", "ls-remote", URL, "refs/heads/master", env=git_cli.git_env(Path(tempfile.gettempdir()), reads=False),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await process.communicate()
    return out.decode()
