"""Listing with git: concurrent listings on one cache, a crash in the middle of a listing, names that cannot be matched, and no git process left behind."""

from __future__ import annotations

import asyncio

import pytest

from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.sources.gitlab import git_sync
from app.connectors.sources.gitlab.repos import ReposSync
from tests.integration.gitlab_simulated.test_gitlab_sim_git_listing import (
    blob,
    code_ids,
    listing_calls,
)

pytestmark = pytest.mark.git


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(git_sync, "_sleep", instant)


async def test_concurrent_listings_same_cache(world, org) -> None:
    """Two connectors on the same project and account (one cache root) and a second run of the same connector list the same head at
    once: every open succeeds, all list the same entries, both sweeps run, and the next sync is clean."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {f"d{i % 7}/f{i}.py": f"v = {i}\n" for i in range(300)})
    await world.sync()
    gl.commit(p, {"new.py": "n = 1\n"})
    head = p.branches[p.default_branch]
    repos = world.connector.repos
    g1 = repos.git

    def twin(connector_id: str | None) -> git_sync.GitLabGit:
        g = git_sync.GitLabGit(repos)
        g.configure(cache_root=g1.cache_root, ca_file=g1.ca_file, base_url=g1.base_override)
        if connector_id is not None:
            g.key_of = lambda pid, cid=connector_id: RepoKey(str(world.connector.data_entities_processor.org_id), cid, str(pid))
        return g

    gs = [g1, twin("other-connector-on-same-account"), twin(None), twin("third-connector")]
    opened = await asyncio.gather(*(g.open(p.id, p.path_with_namespace, head) for g in gs))
    assert all(isinstance(o, git_sync.GitReady) for o in opened), opened
    listings = [sorted(e.path for e in await o.session.entries()) for o in opened]
    assert all(lst == listings[0] for lst in listings) and b"new.py" in listings[0]
    for g in gs:
        g._last_sweep = 0.0
    await asyncio.gather(*(g.sweep() for g in gs))
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    assert blob(p, "new.py") in await code_ids(world)
    assert (await world.diff()).clean(), await world.diff()


async def test_crash_mid_listing_then_complete(world, org, monkeypatch) -> None:
    """The process dies while the second page of a 1,200-file git listing is written: no checkpoint; the next run (a restarted
    connector) completes from git with every file once."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {f"bulk/f{i:04d}.py": f"v = {i}\n" for i in range(1_200)} | {"top.py": "t = 1\n"})
    real = ReposSync.build_code_file_records
    calls = {"n": 0}

    async def dying(self, *a, **k) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("process killed mid-listing")
        return await real(self, *a, **k)

    monkeypatch.setattr(ReposSync, "build_code_file_records", dying)
    await world.sync(expect_error=True)
    cp = await world.checkpoint(f"{p.id}-code-repository")
    assert not (cp or {}).get("last_commit_sha"), "no checkpoint after a listing that did not finish"
    partial = await code_ids(world)
    monkeypatch.setattr(ReposSync, "build_code_file_records", real)
    await world.restart()
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    done = await code_ids(world)
    assert all(done[k] == v for k, v in partial.items()), "records written before the crash keep their ids"
    assert sum(1 for k in done if "/-/blob/HEAD/bulk/" in k) == 1_200 and blob(p, "top.py") in done
    assert (await world.diff()).clean(), await world.diff()


async def test_unresolved_name_does_not_block_issue_unlink(world, org, monkeypatch) -> None:
    """A name git cannot resolve keeps its records, and an issue deleted in GitLab is still removed by the same full sync (the
    unresolved name is a notice, never a sync problem)."""
    gl, p = world.gl, org["project"]
    keep = gl.add_issue(p, "Keep", author=org["dev"])
    gone = gl.add_issue(p, "Delete me", author=org["dev"])
    gl.commit(p, {"bad\udce9/sub\udce8/n.py": "n = 1\n", "a.py": "a = 1\n"})
    await world.sync()

    async def unreadable(*_a, **_k) -> None:
        return None

    monkeypatch.setattr(world.connector.repos, "_gitlab_folder_listing", unreadable)
    gone.deleted = True
    await world.sync_confirmed(full=True)
    assert await world.names("TICKET") == [keep.title]


async def test_gitattributes_read_leaves_no_git_process(world, org) -> None:
    """Reading .gitattributes (and the contents) at sync time must not leave a long-lived `git cat-file --batch` per project behind
    the sync, and the connector's cleanup must stop whatever the index-time reads started after it."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {".gitattributes": "*.gen.py linguist-generated\n", "a.py": "a = 1\n"})
    await world.sync(index=False)
    git = world.connector.repos.git
    servers = dict(getattr(git._content, "_servers", {}) or {}) if git._content is not None else {}
    alive_after_sync = [s.process.pid for s in servers.values() if s.process.returncode is None]
    await world.index()
    servers = dict(getattr(git._content, "_servers", {}) or {}) if git._content is not None else {}
    assert servers, "the index-time reads went through git"
    await world.connector.cleanup()
    await asyncio.sleep(0.2)
    alive_after_cleanup = [s.process.pid for s in servers.values() if s.process.returncode is None]
    world.connector = None
    assert not alive_after_cleanup, f"git cat-file servers still running after the connector's cleanup: {alive_after_cleanup}"
    assert not alive_after_sync, f"git cat-file servers left running after the sync: {alive_after_sync}"


async def test_cleanup_closes_the_git_helpers(world, org, monkeypatch) -> None:
    """The connector's cleanup closes what the git listing started (the cached object servers)."""
    from app.connectors.sources.gitlab.git_sync import GitLabGit

    closed: list[int] = []
    real = GitLabGit.close

    async def counting(self) -> None:
        closed.append(1)
        await real(self)

    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n"})
    await world.sync()
    monkeypatch.setattr(GitLabGit, "close", counting)
    await world.connector.cleanup()
    world.connector = None
    assert closed, "cleanup did not close the git listing helpers"
