"""TG-12 real-kill matrix: a worker process is SIGKILLed at each step of a listing refresh (a-h), then the next fetch
succeeds, ``listing.current`` names a complete version, the kept version is byte- and inode-identical, no ``FETCH_HEAD``
exists, no git of the dead worker survives, and the sweeper removes what it left (TG-12, TG-60 (i), TG-28, TG-29)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache.owner import owner_files, read_owner
from app.connectors.core.base.content_cache.sweeper import Sweeper
from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.sources.github_teams.git_source import (
    SYNCED_REF,
    GitFetchRunner,
    ListingRepo,
)
from harness_core.repos.git_cli import session_members
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = needs_setpriv

KEY = RepoKey("org1", "conn1", "42")
WORKER = Path(__file__).with_name("_listing_worker.py")
BACKEND = Path(__file__).resolve().parents[5]


class Never:
    def reason(self) -> None:
        return None


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[tuple[Path, Path, Path, str, str]]:
    seed = working_copy(tmp_path / "seed")
    for i in range(300):
        p = seed / f"d{i % 9}" / f"f{i}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{i}\n" * 20)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "1", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        git("config", key, "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield tmp_path, seed, bare, f"https://localhost:{host.port}/acme/widgets.git", str(tmp_path / "ca.pem")
    await host.stop()


def snapshot(version: Path) -> dict[str, tuple[int, str]]:
    out = {}
    for p in sorted(version.rglob("*")):
        if p.is_file() and not p.name.startswith("owner."):
            out[str(p.relative_to(version))] = (p.stat().st_ino, hashlib.sha1(p.read_bytes(), usedforsecurity=False).hexdigest())
    return out


@pytest.mark.parametrize("step", list("abcdefgh"))
async def test_kill_each_step_then_next_fetch_succeeds(world, step: str) -> None:
    tmp, seed, bare, url, ca = world
    cache = tmp / "cache"
    home = cache / ".git-home"
    home.mkdir(parents=True)
    runner = GitFetchRunner("git", url, lambda: "tok", home, ca_file=ca)
    repo = ListingRepo(cache, runner, home=home, claim=lifecycle.claim)
    head1 = git("rev-parse", "HEAD", cwd=seed)
    first = await repo.refresh(KEY, head1, stop=Never())
    kept = snapshot(first.version_dir)
    (seed / "new.txt").write_text("new\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "2", cwd=seed)
    git("push", "-q", str(bare), "main", cwd=seed)
    head2 = git("rev-parse", "HEAD", cwd=seed)

    env = {**os.environ, "PYTHONPATH": str(BACKEND)}
    # off the event loop: the host that answers the worker's fetch runs on it
    killed = await asyncio.to_thread(
        subprocess.run, [sys.executable, str(WORKER), str(cache), url, ca, head2, step], env=env, check=False,
        capture_output=True, timeout=900,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr.decode()[-800:]

    # the pointer names a complete version, whichever step it died at
    current = repo.current(KEY)
    assert current is not None
    synced = (current / SYNCED_REF).read_text().strip()
    assert synced in {head1, head2}
    names = {t.path for t in repo.list_tree(__import__("app.connectors.sources.github_teams.git_source", fromlist=["x"]).ListingResult(current, synced, False, 0))}
    assert b"d0/f0.txt" in names and (b"new.txt" in names) == (synced == head2)
    # the kept version is untouched, byte for byte and inode for inode; no FETCH_HEAD anywhere
    assert snapshot(first.version_dir) == kept
    assert not list(cache.rglob("FETCH_HEAD"))

    # no git of the dead worker survives (pdeathsig, and the recorded group is killed by whoever finds it)
    for staging in (layout.repo_dir(cache, KEY) / "staging").glob("*"):
        for path in owner_files(staging) or owner_files(staging / "repo"):
            owner = read_owner(path)
            if owner and owner.pgid > 1:
                deadline = time.monotonic() + 5
                while session_members(owner.pgid) and time.monotonic() < deadline:  # noqa: ASYNC110  (polls another process's state; there is no event to await)
                    await asyncio.sleep(0.05)
                assert not session_members(owner.pgid), "a git of the killed worker is still running"

    async def live(_org: str, _connector: str) -> str:
        return "ACTIVE"

    report = await Sweeper(cache).run_once(time.time() + 10**6, live)
    assert not list((layout.repo_dir(cache, KEY) / "staging").glob("*")), "staging left by the dead worker is removed"
    versions = [p for p in layout.listing_dir(cache, KEY).iterdir() if p.name.startswith("v.")]
    assert [v.name for v in versions] == [repo.current(KEY).name], "only the pointer's version is left"
    assert report is not None

    # the next fetch succeeds and the pointer names head2
    after = await repo.refresh(KEY, head2, stop=Never())
    assert (after.version_dir / SYNCED_REF).read_text().strip() == head2
    assert repo.current(KEY) == after.version_dir
    assert b"new.txt" in {t.path for t in repo.list_tree(after)}


async def test_two_runs_of_one_repository_each_have_their_own_staging_and_the_last_pointer_wins(world) -> None:
    """TG-12d / TG-60 (i): concurrent refreshes (two processes' worth: two ListingRepo objects) end with a valid pointer;
    the sweeper removes the loser's version only when nobody reads it."""
    tmp, seed, bare, url, ca = world
    cache = tmp / "cache"
    home = cache / ".git-home"
    home.mkdir(parents=True)
    repos = [ListingRepo(cache, GitFetchRunner("git", url, lambda: "tok", home, ca_file=ca), home=home, claim=lifecycle.claim)
             for _ in range(2)]
    head = git("rev-parse", "HEAD", cwd=seed)
    results = await asyncio.gather(*(r.refresh(KEY, head, stop=Never()) for r in repos))
    current = repos[0].current(KEY)
    assert current in {r.version_dir for r in results} and len({r.version_dir for r in results}) == 2
    reader = lifecycle.claim_reader(next(r.version_dir for r in results if r.version_dir != current))

    async def live(_o: str, _c: str) -> str:
        return "ACTIVE"

    await Sweeper(cache).run_once(time.time() + 10**6, live)
    assert {p.name for p in layout.listing_dir(cache, KEY).iterdir() if p.name.startswith("v.")} == {r.version_dir.name for r in results}
    lifecycle.release_reader(reader)
    await Sweeper(cache).run_once(time.time() + 10**6, live)
    assert {p.name for p in layout.listing_dir(cache, KEY).iterdir() if p.name.startswith("v.")} == {current.name}
