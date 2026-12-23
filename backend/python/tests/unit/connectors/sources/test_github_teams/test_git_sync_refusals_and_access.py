"""The 401/403/404/429 rules and the account rule through a real ``GitSync`` on the in-process rig (not the helpers alone).

Host faults are answered by the rig's loopback git host. The other host here has the split classifier, an OAuth-style
``refresh_token`` and drops a repository's cache when it is refused; GitHub is ``GitSync``'s default host, which keeps what it
has."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.git_host import classify_git_failure
from tests.support.git_sync_rig import TOKEN, SyncRig, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv, pytest.mark.timeout(300)]


@dataclass
class OAuthLikeHost:
    drops_cache_on_refusal: bool = True
    connector_type: str = "other-host"
    basic_user: str = "oauth2"
    date_format: str = "%ct"
    merge_flag: tuple[str, ...] = ()
    fresh: str | None = "fresh-token"
    calls: list[str | None] = field(default_factory=list)

    def url_for(self, repo: str) -> str:
        return f"https://unused.example/{repo}.git"

    def classify(self, stderr, returncode=None, *, hit_file_limit=False):  # noqa: ANN201
        return classify_git_failure(stderr, returncode, hit_file_limit=hit_file_limit)

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        self.calls.append(token_at_entry)
        return self.fresh


async def allowed(g, key) -> bool:
    """Whether the gate gives a lease for ``key`` (the lease is given back at once)."""
    lease = await g._lease(key)
    if lease is None:
        return False
    lease.release()
    return True


MODE: dict[str, object] = {"status": None, "accept_fresh": False, "seen": []}


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SyncRig]:
    import base64

    from tests.support.git_host import GitHttpHost

    real = GitHttpHost._handle

    async def handle(self: GitHttpHost, request: web.Request) -> web.StreamResponse:
        status = MODE["status"]
        auth = request.headers.get("Authorization")
        renewed = bool(auth) and base64.b64decode(auth.split()[-1]).decode().endswith(":fresh-token")
        if status is None or (MODE["accept_fresh"] and renewed):
            return await real(self, request)
        MODE["seen"].append(auth)  # type: ignore[union-attr]
        headers = {"WWW-Authenticate": 'Basic realm="x"'} if status == 401 else {}
        return web.Response(status=int(status), body=b"refused", headers=headers)  # type: ignore[arg-type]

    monkeypatch.setattr(GitHttpHost, "_handle", handle)
    MODE.update(status=None, accept_fresh=False, seen=[])
    r = await make_rig(tmp_path, {1: {f"d/f{i}.py": f"{i}\n".encode() for i in range(20)}})
    try:
        yield r
    finally:
        try:
            await r.close()
        finally:
            await r.host.stop()


def _refuse_token(rig: SyncRig, status: int, *, accept_fresh: bool) -> list[str | None]:
    """Every request is answered ``status``, except one carrying the renewed token (Basic oauth2:fresh-token) when
    ``accept_fresh``."""
    MODE.update(status=status, accept_fresh=accept_fresh, seen=[])
    return MODE["seen"]  # type: ignore[return-value]


async def _first_sync(rig: SyncRig, host: object | None):  # noqa: ANN202
    repos = rig.repos()[0]
    if host is not None:
        repos.git.host = host
    repo = rig.source.repo()
    assert await repos.git.full_sync(repo, rig.source.head()) is True
    key = repos.git.key_of(1)
    assert layout.repo_dir(repos.git.cache_root, key).exists()
    rig.source.write({"d/new.py": b"new\n"})
    return repos, repo, key, rig.source.commit("next")


async def test_a_401_renews_once_with_the_entry_token_and_keeps_the_cache(rig: SyncRig) -> None:
    host = OAuthLikeHost()
    repos, repo, key, head = await _first_sync(rig, host)
    _refuse_token(rig, 401, accept_fresh=True)
    assert await repos.git.full_sync(repo, head) is True, "the renewed token should have served the listing"
    # the fake's renewal does not change the token the connector hands out, so the listing, the content fetch and the
    # background history fetch (when it starts before this line) each renew once, every one with the token its refused process ran with
    assert host.calls and set(host.calls) == {TOKEN}, f"renewals not given the entry token: {host.calls}"
    assert len(host.calls) <= 3, host.calls
    assert layout.repo_dir(repos.git.cache_root, key).exists(), "a cured 401 must keep the cache"


@pytest.mark.parametrize(("status", "dropped", "renews"), [(401, True, True), (403, True, False), (404, True, False), (429, False, False), (502, False, False)])
async def test_a_refusal_drops_or_keeps_the_cache(rig: SyncRig, status: int, dropped: bool, renews: bool) -> None:
    host = OAuthLikeHost()
    repos, repo, key, head = await _first_sync(rig, host)
    _refuse_token(rig, status, accept_fresh=False)
    out = await repos.git.full_sync(repo, head)
    assert out is None, f"a refused listing hands the sync to the API path, got {out}"
    assert bool(host.calls) is renews, f"{status}: refresh calls {host.calls}"
    assert len(host.calls) <= 1, f"{status}: renewed more than once: {host.calls}"
    assert (not layout.repo_dir(repos.git.cache_root, key).exists()) is dropped, f"{status}: cache dropped should be {dropped}"


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_github_keeps_its_cache_on_a_refused_listing_as_before(rig: SyncRig, status: int) -> None:
    """Byte-for-byte GitHub: before this change a refused listing left the repository's cache in place."""
    repos, repo, key, head = await _first_sync(rig, None)
    _refuse_token(rig, status, accept_fresh=False)
    assert await repos.git.full_sync(repo, head) is None
    assert layout.repo_dir(repos.git.cache_root, key).exists(), f"GitHub {status} dropped the repository's cache"


# -- the account rule through GitSync: the cache is the account's that filled it
async def test_the_account_rule_through_the_sync(rig: SyncRig) -> None:
    from app.connectors.core.base.content_cache.access import STAMP_FILE

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    repo = rig.source.repo()
    assert await g.full_sync(repo, rig.source.head()) is True
    key = g.key_of(1)
    stamp_file = layout.connector_dir(g.cache_root, str(c.data_entities_processor.org_id), str(c.connector_id)) / STAMP_FILE
    repo_dir = layout.repo_dir(g.cache_root, key)
    assert repo_dir.exists() and stamp_file.exists(), "the first sync stores whose cache this is"
    # the same account, a refreshed token: what is cached stays and git is allowed
    c.get_token = lambda *_a, **_k: "another-token"
    assert await allowed(g, key)
    assert repo_dir.exists()
    # the account is not known (the login did not resolve): nothing is judged and nothing is dropped, but git is not used
    c._github_login = None
    assert not await allowed(g, key)
    assert repo_dir.exists()
    # another account: the cache goes
    c._github_login = "rita"
    assert await allowed(g, key)
    assert not (repo_dir / "content.git").exists(), "another account kept the previous account's cache"


async def test_a_busy_repository_leaves_the_account_question_open(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.base.content_cache.access import CacheAccess

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    key = g.key_of(1)
    repo_dir = layout.repo_dir(g.cache_root, key)
    c._github_login = "rita"
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, _repo: True)
    assert not await allowed(g, key), "the previous account's busy repository would be read or fetched into by the new account"
    assert repo_dir.exists(), "a repository another process uses was dropped"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is None, "the REST path serves a repository git must not touch"
    assert await g.delta_content(rig.source.repo(), {"d/f1.py": "x"}, rig.source.head()) is None and await g.read_blob(1, "x") is None
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, _repo: False)
    assert await allowed(g, key)
    assert not (repo_dir / "content.git").exists()


@pytest.mark.parametrize(("status", "other_host", "dropped"), [(403, True, True), (404, True, True), (403, False, False), (429, True, False)])
async def test_a_refused_delta_drops_or_keeps_the_cache(rig: SyncRig, status: int, other_host: bool, dropped: bool) -> None:
    repos = rig.repos()[0]
    if other_host:
        repos.git.host = OAuthLikeHost()
    repo = rig.source.repo()
    first = rig.source.head()
    assert await repos.git.full_sync(repo, first) is True
    key = repos.git.key_of(1)
    assert layout.repo_dir(repos.git.cache_root, key).exists()
    rig.source.write({"d/new.py": b"new\n"})
    second = rig.source.commit("next")
    _refuse_token(rig, status, accept_fresh=False)
    out = await repos.git.delta(repo, first, second)
    assert out is None, f"a refused delta hands over to the API path, got {type(out)}"
    gone = not layout.repo_dir(repos.git.cache_root, key).exists()
    assert gone is dropped, f"{status} other_host={other_host}: cache dropped={gone}, expected {dropped}"


import shutil  # noqa: E402

from app.connectors.core.base.content_cache import lifecycle  # noqa: E402


async def test_a_repository_busy_at_the_account_change_is_dropped_once_free(rig: SyncRig) -> None:
    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    key = g.key_of(1)
    repo_dir = layout.repo_dir(g.cache_root, key)
    assert repo_dir.exists()
    stage = layout.staging_dir(g.cache_root, key, "busy")
    stage.mkdir(parents=True)
    lifecycle.claim(stage)  # a fetch of this repository is running
    c._github_login = "rita"
    assert not await allowed(g, key)
    assert (repo_dir / "content.git").exists(), "busy: kept for now"
    shutil.rmtree(stage)  # the fetch ended
    assert await allowed(g, key), "the same process, next sync: dropped once free, then allowed"
    assert not repo_dir.exists() or not (repo_dir / "content.git").exists(), "maya's bytes are still served to rita"


@pytest.mark.parametrize("content", [b"", b"\xff\xfe", b"\n"], ids=["empty", "not-ascii", "blank"])
async def test_an_unreadable_stamp_file_never_raises_out_of_the_sync_and_drops_the_cache(rig: SyncRig, content: bytes) -> None:
    from app.connectors.core.base.content_cache.access import STAMP_FILE

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    repo_dir = layout.repo_dir(g.cache_root, g.key_of(1))
    (layout.connector_dir(g.cache_root, str(c.data_entities_processor.org_id), str(c.connector_id)) / STAMP_FILE).write_bytes(content)
    assert await allowed(g, g.key_of(1))
    assert not (repo_dir / "content.git").exists(), "a cache whose owner cannot be read was kept"


@pytest.mark.parametrize("error", [PermissionError("read-only"), RuntimeError("anything else")], ids=["os-error", "other-error"])
async def test_a_failing_access_check_blocks_git_for_the_run_and_the_sync_uses_the_api_path(
    rig: SyncRig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    from app.connectors.core.base.content_cache.access import CacheAccess

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    key = g.key_of(1)
    marker = layout.repo_dir(g.cache_root, key) / "content.git" / "maya-only"
    marker.write_text("maya")
    real = CacheAccess.check

    def broken(*_a: object, **_k: object) -> object:
        raise error

    monkeypatch.setattr(CacheAccess, "check", broken)
    c._github_login = "rita"
    with caplog.at_level("WARNING"):
        assert await g.full_sync(rig.source.repo(), rig.source.head()) is None, "git ran over a cache nobody could vouch for"
        assert await g.full_sync(rig.source.repo(), rig.source.head()) is None
    assert [r.message for r in caplog.records].count(f"github.git_sync.access_check_failed error_class={type(error).__name__}") == 2
    assert not await allowed(g, key) and not await allowed(g, g.key_of(2))
    assert marker.exists(), "nothing was judged, so nothing was dropped"
    monkeypatch.setattr(CacheAccess, "check", real)  # the disk is back: the next run settles and may use git again
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    assert not marker.exists()


_JUNK = {"empty": b"", "nl": b"\n", "bad-utf8": b"\xff\xfe\xfd", "nul": b"\x00\x00", "nonascii": "\u00e9".encode(), "torn": b"387410e0", "stamp-only": b"abc"}


@pytest.mark.parametrize("junk", list(_JUNK))
async def test_a_corrupt_state_file_never_raises_out_of_full_sync_and_the_previous_cache_goes_first(rig: SyncRig, junk: str) -> None:
    from app.connectors.core.base.content_cache.access import (
        STAMP_FILE,
        CacheAccess,
        access_stamp,
    )

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    marker = layout.repo_dir(g.cache_root, g.key_of(1)) / "content.git" / "maya-only"
    marker.write_text("maya")
    org, connector = str(c.data_entities_processor.org_id), str(c.connector_id)
    (layout.connector_dir(g.cache_root, org, connector) / STAMP_FILE).write_bytes(_JUNK[junk])
    c._github_login = "rita"
    assert await g.full_sync(rig.source.repo(), rig.source.head()) is True
    assert not marker.exists(), "rita's sync ran over a cache whose owner could not be read"
    assert CacheAccess(g.cache_root).owns(org, connector, access_stamp(g._account_key(), ""))


async def _git_entry_points(rig: SyncRig, g, repo, first: str, new: str, blob: str, new_blob: str) -> dict[str, object]:
    return {
        "delta": await g.delta(repo, first, new),
        "delta_content": await g.delta_content(repo, {"d/new.py": new_blob}, new),
        "read_blob": await g.read_blob(1, blob),
        "fetch_blobs": await g.fetch_blobs(repo, {blob: ["d/f1.py"]}),
        "commit_dates": await g.history.commit_dates(repo, new, ["d/f1.py"]),
    }


async def test_every_git_entry_point_is_closed_to_a_blocked_repository_and_open_otherwise(rig: SyncRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each way into git (delta, delta content, blob read, content fetch, history dates) answers 'use the REST path' for a
    repository the account check blocked, and gives its real answer otherwise (so the closed answer is the block's doing)."""
    from tests.support.git_sync_rig import git as run_git

    repos, c = rig.repos()
    g = repos.git
    c._github_login = "maya"
    repo = rig.source.repo()
    repo.size = 100
    first = rig.source.head()
    assert await g.full_sync(repo, first) is True
    key = g.key_of(1)
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=rig.source.seed)
    rig.source.write({"d/new.py": b"new\n"})
    new = rig.source.commit("next")
    new_blob = run_git("rev-parse", "HEAD:d/new.py", cwd=rig.source.seed)
    opened = await _git_entry_points(rig, g, repo, first, new, blob, new_blob)
    assert opened["delta"] is not None and opened["commit_dates"] is not None and opened["read_blob"] is not None, opened
    assert opened["delta_content"] is not None and opened["fetch_blobs"] is True, opened
    from app.connectors.core.base.content_cache.access import CacheAccess

    c._github_login = "rita"  # another account takes over while a process still uses the repository
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, _repo: True)
    assert not await allowed(g, key)
    closed = await _git_entry_points(rig, g, repo, first, new, blob, new_blob)
    assert closed == {"delta": None, "delta_content": None, "read_blob": None, "fetch_blobs": False, "commit_dates": None}
