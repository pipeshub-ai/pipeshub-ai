"""The callers of ``CacheAccess`` (``GitSync`` and the history walk) on the real rig, on GitHub's host and on a host that drops
its cache on refusal: one gate in front of every way into git, asked of the disk at the time of use. An instance of another
account (a replaced one still finishing), a new instance that has not synced yet, and an account that did not resolve all
turn away from a cache they did not fill."""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import access as access_mod
from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import (
    STAMP_FILE,
    CacheAccess,
    access_stamp,
)
from tests.support.git_sync_rig import git as run_git
from tests.support.git_sync_rig import make_rig
from tests.support.setpriv import needs_setpriv
from tests.unit.connectors.sources.test_github_teams.test_git_sync_refusals_and_access import (
    OAuthLikeHost,
    allowed,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [needs_setpriv, pytest.mark.timeout(300)]

HOSTS = ["github", "other-host"]


@pytest.fixture
async def rig3(tmp_path: Path):  # noqa: ANN201
    r = await make_rig(tmp_path, {i: {f"d/f{j}.py": f"{i}-{j}\n".encode() for j in range(6)} for i in (1, 2, 3)})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()


def _sync(rig3, host: str):  # noqa: ANN202
    repos, c = rig3.repos()
    if host != "github":
        repos.git.host = OAuthLikeHost()
    return repos.git, c


def _state(g, c) -> str:
    return (layout.connector_dir(g.cache_root, str(c.data_entities_processor.org_id), str(c.connector_id)) / STAMP_FILE).read_text()


@pytest.mark.parametrize("host", HOSTS)
async def test_an_unresolved_account_does_not_use_the_previous_accounts_cache(rig3, host: str) -> None:
    """The account is unknown (the login did not resolve): nothing is dropped, but git is not used over the old cache either."""
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    src = rig3.sources[1]
    assert await g.full_sync(src.repo(), src.head()) is True
    marker = layout.repo_dir(g.cache_root, g.key_of(1)) / "content.git" / "maya-only"
    marker.write_text("maya")
    g2, c2 = _sync(rig3, host)  # a new process; the credentials are now another account's, /user failed at init
    c2._github_login = None
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=src.seed)
    read = await g2.read_blob(1, blob)
    out = await g2.full_sync(src.repo(), src.head())
    assert read is None and out is None and marker.exists(), (
        f"an unknown account used the previous account's cache: read_blob={read is not None} full_sync={out}"
    )


@pytest.mark.parametrize("host", HOSTS)
async def test_a_new_process_does_not_read_before_its_first_check(rig3, host: str) -> None:
    """A new process of another account serves a stream read (read_blob, fetch_blobs) before its first sync ran the check."""
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    src = rig3.sources[1]
    assert await g.full_sync(src.repo(), src.head()) is True
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=src.seed)
    marker = layout.repo_dir(g.cache_root, g.key_of(1)) / "content.git" / "maya-only"
    marker.write_text("maya")
    g2, c2 = _sync(rig3, host)
    c2._github_login = "rita"
    read = await g2.read_blob(1, blob)
    fetched = await g2.fetch_blobs(src.repo(), {blob: ["d/f1.py"]})
    assert read is None, "rita read maya's blob without a check"
    assert not marker.exists(), "maya's copy was still there after rita's first gate (what rita fetched since is hers)"
    assert fetched is not None


@pytest.mark.parametrize("host", HOSTS)
async def test_a_repository_that_cannot_be_removed_is_moved_aside_and_the_cache_settles(rig3, host: str) -> None:
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    for i in (1, 2, 3):
        s = rig3.sources[i]
        assert await g.full_sync(s.repo(), s.head()) is True
    stuck = layout.repo_dir(g.cache_root, g.key_of(1))
    os.chmod(stuck, 0o500)  # its children cannot be removed
    try:
        c._github_login = "rita"
        outs, posts = [], []
        for _run in range(2):
            for i in (1, 2, 3):
                s = rig3.sources[i]
                before = len(rig3.uploads())
                outs.append(await g.full_sync(s.repo(), s.head()))
                posts.append(len(rig3.uploads()) - before)
        assert outs == [True] * 6, outs
        assert _state(g, c).split()[1] == "settled"
        assert not (stuck / "maya-only").exists()
        assert posts[3:] == [0, 0, 0] or all(p <= 1 for p in posts[3:]), f"the second run fetched everything again: {posts}"
    finally:
        for p in stuck.parent.glob(".trash.*"):
            os.chmod(p, 0o700)


@pytest.mark.parametrize("host", HOSTS)
async def test_a_repository_that_cannot_be_moved_either_keeps_the_cache_unsettled_with_one_warning_per_run(
    rig3, host: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    for i in (1, 2):
        s = rig3.sources[i]
        assert await g.full_sync(s.repo(), s.head()) is True
    stuck = layout.repo_dir(g.cache_root, g.key_of(1))
    real_rmtree = access_mod.shutil.rmtree
    monkeypatch.setattr(access_mod.shutil, "rmtree", lambda p, *a, **k: None if os.fspath(p) == os.fspath(stuck) else real_rmtree(p, *a, **k))
    monkeypatch.setattr(access_mod.os, "rename", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("no")))
    access_mod._WARNED_STUCK.clear()
    c._github_login = "rita"
    with caplog.at_level(logging.WARNING):
        outs = [await g.full_sync(rig3.sources[1].repo(), rig3.sources[1].head()) for _ in range(3)]
    assert outs == [None, None, None] and _state(g, c).split()[1] == "unsettled"
    warned = [r.message for r in caplog.records if "cannot_be_removed" in r.message]
    assert warned == [f"content_cache.access_repo_cannot_be_removed repo={stuck.name}"], warned


@pytest.mark.parametrize("host", HOSTS)
async def test_busy_repository_blocks_every_entry_point_on_both_hosts(rig3, host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    for i in (1, 2):
        s = rig3.sources[i]
        assert await g.full_sync(s.repo(), s.head()) is True
    busy_name = layout.repo_dir(g.cache_root, g.key_of(1)).name
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, repo: repo.name == busy_name)
    c._github_login = "rita"
    s1, s2 = rig3.sources[1], rig3.sources[2]
    repo1 = s1.repo()
    repo1.size = 100
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    first = s1.head()
    s1.write({"d/new.py": b"n\n"})
    new = s1.commit("n")
    assert await g.full_sync(s2.repo(), s2.head()) is True, "a free repository uses git under rita"
    assert not await allowed(g, g.key_of(1)) and await allowed(g, g.key_of(2))
    out = {
        "full_sync": await g.full_sync(repo1, new),
        "delta": await g.delta(repo1, first, new),
        "delta_content": await g.delta_content(repo1, {"d/new.py": "0" * 40}, new),
        "read_blob": await g.read_blob(1, blob),
        "fetch_blobs": await g.fetch_blobs(repo1, {blob: ["d/f1.py"]}),
        "commit_dates": await g.history.commit_dates(repo1, new, ["d/f1.py"]),
    }
    assert out == {"full_sync": None, "delta": None, "delta_content": None, "read_blob": None, "fetch_blobs": False, "commit_dates": None}, out
    assert (layout.repo_dir(g.cache_root, g.key_of(1)) / "content.git").exists(), "busy: kept, untouched"
    assert _state(g, c).split()[1] == "unsettled"


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("error", [OSError(5, "EIO"), ValueError("x"), KeyError("k")])
async def test_any_exception_from_check_fails_closed_on_both_hosts(rig3, host: str, error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    s = rig3.sources[1]
    repo = s.repo()
    repo.size = 100
    assert await g.full_sync(repo, s.head()) is True
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s.seed)

    def broken(*_a: object, **_k: object) -> object:
        raise error

    monkeypatch.setattr(CacheAccess, "check", broken)
    c._github_login = "rita"
    first = s.head()
    s.write({"d/new.py": b"n\n"})
    new = s.commit("n")
    out = {
        "full_sync": await g.full_sync(repo, new),
        "delta": await g.delta(repo, first, new),
        "read_blob": await g.read_blob(1, blob),
        "fetch_blobs": await g.fetch_blobs(repo, {blob: ["d/f1.py"]}),
        "commit_dates": await g.history.commit_dates(repo, new, ["d/f1.py"]),
        "other_repo": await g.full_sync(rig3.sources[2].repo(), rig3.sources[2].head()),
    }
    assert out == {"full_sync": None, "delta": None, "read_blob": None, "fetch_blobs": False, "commit_dates": None, "other_repo": None}, out


@pytest.mark.parametrize("host", HOSTS)
async def test_the_same_account_after_a_restart_keeps_its_cache(rig3, host: str) -> None:
    g, c = _sync(rig3, host)
    c._github_login = "maya"
    s = rig3.sources[1]
    assert await g.full_sync(s.repo(), s.head()) is True
    marker = layout.repo_dir(g.cache_root, g.key_of(1)) / "content.git" / "maya-only"
    marker.write_text("maya")
    g2, c2 = _sync(rig3, host)
    c2._github_login = "MAYA"  # logins are case-insensitive on GitHub
    assert await g2.full_sync(s.repo(), s.head()) is True
    assert marker.exists() and _state(g2, c2).split()[1] == "settled"


@pytest.mark.parametrize("host", HOSTS)
async def test_an_old_instance_still_syncing_after_the_account_change_does_not_use_the_new_accounts_cache(rig3, host: str) -> None:
    """event_service._store_connector keeps a replaced instance running while its sync finishes ("leaving the previous
    instance open so it can finish"). The old instance settled for maya and caches ``_access_for``; the new one is rita's.
    Sequential stand-in for the interleaving: the old sync moves to its next repositories after rita's check ran."""
    old, c_old = _sync(rig3, host)
    c_old._github_login = "maya"
    s1, s2, s3 = (rig3.sources[i] for i in (1, 2, 3))
    assert await old.full_sync(s1.repo(), s1.head()) is True
    new, c_new = _sync(rig3, host)  # the re-initialised connector, rita's credentials
    c_new._github_login = "rita"
    assert await new.full_sync(s1.repo(), s1.head()) is True  # rita's check: maya's r1 dropped, rita fetches r1
    rita_mark = layout.repo_dir(new.cache_root, new.key_of(1)) / "content.git" / "rita-only"
    rita_mark.write_text("rita")
    posts = len(rig3.uploads())
    assert await old.full_sync(s1.repo(), s1.head()) is True  # the old sync goes on: r1 again (e.g. a retry), then r3
    old_used_ritas = rita_mark.exists() and len(rig3.uploads()) == posts
    assert await old.full_sync(s3.repo(), s3.head()) is True
    maya_mark = layout.repo_dir(old.cache_root, old.key_of(3)) / "content.git" / "maya-only"
    maya_mark.write_text("maya")
    assert await new.full_sync(s3.repo(), s3.head()) is True
    org, connector = str(c_new.data_entities_processor.org_id), str(c_new.connector_id)
    rita_kept_mayas = maya_mark.exists()
    owns_rita = CacheAccess(new.cache_root).owns(org, connector, access_stamp(new._account_key(), ""))
    assert not old_used_ritas and not rita_kept_mayas, (
        f"old instance (maya) used rita's r1 without asking={old_used_ritas}; rita's settled cache kept maya's later r3={rita_kept_mayas}; "
        f"owns(rita)={owns_rita}; state={_state(new, c_new).split()[1]}"
    )
