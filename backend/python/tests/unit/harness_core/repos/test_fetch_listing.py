"""The fetch's own reads of a cloned repository: a listing is bounded however small the repository is, and no git process
outlives the read that started it."""

from __future__ import annotations

import asyncio
import json
import subprocess
from typing import TYPE_CHECKING, Any, cast

import pytest

from harness_core.repos import fetch
from harness_core.repos.fetch import FetchConfig, RepositoryFetcher
from harness_core.repos.git_cli import git_env
from harness_core.repos.location import RepositoryRefused
from tests.support.eventually import until

if TYPE_CHECKING:
    from pathlib import Path

GIT = "/usr/bin/git"
KILLED = -9


def _repository(root: Path, *, levels: int, width: int) -> Path:
    """A bare repository of ``levels`` folders below its root, each naming the one below it ``width`` times: a few small
    objects, about ``width ** levels`` paths."""
    bare = root / "repo.git"
    who = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x"}

    def git(*args: str, stdin: str = "") -> str:
        done = subprocess.run(
            [GIT, "--git-dir", str(bare), *args], input=stdin.encode(), env={**git_env(root), **who}, check=True, capture_output=True
        )
        return done.stdout.decode().strip()

    subprocess.run([GIT, "init", "-q", "--bare", str(bare)], env=git_env(root), check=True)
    blob = git("hash-object", "-w", "--stdin", stdin="payload")
    tree = git("mktree", stdin=f"100644 blob {blob}\tf\n")
    for _ in range(levels):
        tree = git("mktree", stdin="".join(f"040000 tree {tree}\td{i:02}\n" for i in range(width)))
    git("update-ref", "--no-deref", "HEAD", git("commit-tree", tree, "-m", "c"))
    return bare


def _fetcher(root: Path, git_bin: str = GIT) -> RepositoryFetcher:
    return RepositoryFetcher(FetchConfig(cache_dir=root / "cache", git_bin=git_bin), cast("Any", None))


def _stuck_git(root: Path) -> str:
    script = root / "stuck-git"
    script.write_text("#!/bin/sh\nexec sleep 60\n")
    script.chmod(0o755)
    return str(script)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.subprocess.Process]:
    """Every process the code under test starts."""
    processes: list[asyncio.subprocess.Process] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:  # noqa: ANN401
        process = await real(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    return processes


@pytest.mark.parametrize(("limit", "value"), [("LISTING_MAX_ENTRIES", 5_000), ("LISTING_MAX_BYTES", 500_000)])
async def test_a_small_repository_that_lists_without_end_is_refused_at_the_limit_and_git_is_ended(
    limit: str, value: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, started: list[asyncio.subprocess.Process]
) -> None:
    monkeypatch.setattr(fetch, limit, value)
    bare, out = _repository(tmp_path, levels=10, width=10), tmp_path / "tree.json"
    with pytest.raises(RepositoryRefused) as refused:
        _ = await asyncio.wait_for(_fetcher(tmp_path)._write_tree(bare, tmp_path, out), 30)
    assert refused.value.reason == "repository_too_large"
    assert [p.returncode for p in started] == [KILLED], "ended and reaped, though its output was never read to the end"
    assert not out.exists()


async def test_a_listing_exactly_at_the_limit_is_kept_whole(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bare, out = _repository(tmp_path, levels=1, width=3), tmp_path / "tree.json"
    monkeypatch.setattr(fetch, "LISTING_MAX_ENTRIES", 6)
    assert await _fetcher(tmp_path)._write_tree(bare, tmp_path, out) == 3 * 4096
    assert json.loads(out.read_text()) == {"files": ["d00/f", "d01/f", "d02/f"], "folders": ["d00", "d01", "d02"]}


async def test_a_listing_that_takes_too_long_is_given_up_and_git_is_ended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, started: list[asyncio.subprocess.Process]
) -> None:
    monkeypatch.setattr(fetch, "LISTING_TIMEOUT_S", 0.2)
    assert await _fetcher(tmp_path, _stuck_git(tmp_path))._write_tree(tmp_path, tmp_path, tmp_path / "tree.json") is None
    assert [p.returncode for p in started] == [KILLED]


async def test_a_fetch_cancelled_while_it_reads_the_head_leaves_no_git_behind(
    tmp_path: Path, started: list[asyncio.subprocess.Process]
) -> None:
    reading = asyncio.create_task(_fetcher(tmp_path, _stuck_git(tmp_path))._head(tmp_path, tmp_path))
    assert await until(lambda: bool(started))
    _ = reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await reading
    assert [p.returncode for p in started] == [KILLED]


def test_a_listing_longer_than_one_piece_is_parsed_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = b"040000 tree aa       -\td\x00100644 blob bb       1\td/a b\x00100644 blob cc    5000\tc\x00"
    monkeypatch.setattr(fetch, "_PIECE", 7)
    tree = fetch.parse_tree_listing(listing)
    assert (tree.files, tree.folders) == (frozenset({"d/a b", "c"}), frozenset({"d"}))
    assert fetch.tree_bytes(listing) == 3 * 4096
