"""The lease the gate gives, on the real rig, on GitHub's host and on a host that drops its cache on refusal: an old instance
kept across two account changes, a new instance's every first entry, unresolved accounts, a check that fails, an instance
that was the owner asking the disk again, and another account's check landing between the gate and the git use (a queued
read fetch, the start of a full sync, the start of a history walk)."""
from __future__ import annotations

import pytest

from app.connectors.core.base.content_cache import access as access_mod
from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import CacheAccess, access_stamp
from tests.support.git_sync_rig import git as run_git
from tests.support.setpriv import needs_setpriv
from tests.unit.connectors.sources.test_github_teams.test_git_sync_account_callers import (  # noqa: F401
    HOSTS,
    _state,
    _sync,
    rig3,
)

pytestmark = [needs_setpriv, pytest.mark.timeout(300)]


def _mark(g, i: int, who: str):  # noqa: ANN202
    p = layout.repo_dir(g.cache_root, g.key_of(i)) / "content.git" / f"{who}-only"
    p.write_text(who)
    return p


@pytest.mark.parametrize("host", HOSTS)
async def test_an_old_instance_kept_alive_across_two_account_changes(rig3, host: str) -> None:  # noqa: F811
    s1, s2, s3 = (rig3.sources[i] for i in (1, 2, 3))
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    m1 = _mark(maya, 1, "maya")
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    assert await rita.full_sync(s2.repo(), s2.head()) is True
    assert not m1.exists(), "rita's check keeps maya's r1"
    r2 = _mark(rita, 2, "rita")
    omar, _ = _sync(rig3, host)
    omar.c._github_login = "omar"
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s2.seed)
    assert await omar.read_blob(2, blob) is None, "omar read rita's r2"
    assert not r2.exists()
    assert await omar.full_sync(s3.repo(), s3.head()) is True
    o3 = _mark(omar, 3, "omar")
    # both old instances go on
    assert await maya.full_sync(s3.repo(), s3.head()) is True
    assert not o3.exists(), "maya (old) used omar's r3"
    m3 = _mark(maya, 3, "maya")
    b3 = run_git("rev-parse", "HEAD:d/f1.py", cwd=s3.seed)
    got = await rita.read_blob(3, b3)
    assert got is None or not m3.exists(), "rita (old) read maya's r3"
    fetched = await rita.fetch_blobs(s3.repo(), {b3: ["d/f1.py"]})
    assert not m3.exists() or not fetched, "rita fetched into maya's r3"
    dates = await omar.history.commit_dates(s3.repo(), s3.head(), ["d/f1.py"])
    assert dates is None or not m3.exists()


@pytest.mark.parametrize("host", HOSTS)
async def test_a_new_instance_every_entry_before_its_first_sync(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    repo = s1.repo()
    repo.size = 100
    assert await maya.full_sync(repo, s1.head()) is True
    m = _mark(maya, 1, "maya")
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    first = s1.head()
    s1.write({"d/new.py": b"n\n"})
    new = s1.commit("n")
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    for name, call in [
        ("commit_dates", lambda: rita.history.commit_dates(repo, new, ["d/f1.py"])),
        ("delta_content", lambda: rita.delta_content(repo, {"d/new.py": run_git("rev-parse", "HEAD:d/new.py", cwd=s1.seed)}, new)),
        ("delta", lambda: rita.delta(repo, first, new)),
        ("read_blob", lambda: rita.read_blob(1, blob)),
    ]:
        await call()
        assert not m.exists(), f"{name}: rita's first git use kept maya's r1"


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("login", [None, "", 0])
async def test_unresolved_account_shapes(rig3, host: str, login: object) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    m = _mark(maya, 1, "maya")
    g, _ = _sync(rig3, host)
    g.c._github_login = login
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    assert await g.read_blob(1, blob) is None
    assert await g.fetch_blobs(s1.repo(), {blob: ["d/f1.py"]}) is False
    assert await g.full_sync(s1.repo(), s1.head()) is None
    assert m.exists(), "an unresolved account must keep the cache"


@pytest.mark.parametrize("host", HOSTS)
async def test_owns_raising_fails_closed(rig3, host: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True

    def broken(*_a: object) -> bool:
        raise OSError(24, "EMFILE")

    monkeypatch.setattr(CacheAccess, "owns", broken)
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    assert await maya.read_blob(1, blob) is None
    assert await maya.full_sync(s1.repo(), s1.head()) is None


@pytest.mark.parametrize("host", HOSTS)
async def test_another_account_checks_between_the_gate_and_the_queued_read_fetch(rig3, host: str) -> None:  # noqa: F811
    """Residual race, made deterministic: maya's fetch_blobs passes the gate, its batch waits (linger); rita's check runs
    and settles; then maya's drain fetches into r1. Does rita's settled cache then hold maya's fetch?"""
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    s1.write({"d/late.py": b"late\n"})
    s1.commit("late")
    late = run_git("rev-parse", "HEAD:d/late.py", cwd=s1.seed)
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    real_gathered = type(maya)._gathered

    async def gathered(self, key):  # noqa: ANN202
        if self is maya and not getattr(self, "_qa_once", False):
            self._qa_once = True
            await rita.full_sync(rig3.sources[2].repo(), rig3.sources[2].head())  # rita's check: drops r1, settles
        return await real_gathered(self, key)

    type(maya)._gathered = gathered
    try:
        fetched = await maya.fetch_blobs(s1.repo(), {late: ["d/late.py"]})
    finally:
        type(maya)._gathered = real_gathered
    org, conn = str(rita.c.data_entities_processor.org_id), str(rita.c.connector_id)
    owns = CacheAccess(rita.cache_root).owns(org, conn, rita_stamp(rita))
    got = await rita.read_blob(1, late)
    assert fetched is True, "maya's own fetch ran under her lease"
    assert not (fetched and got is not None), "rita read a blob maya fetched after rita's check (gate-to-fetch race)"
    assert not owns or got is None


def rita_stamp(g):  # noqa: ANN201
    from app.connectors.core.base.content_cache.access import access_stamp

    return access_stamp(g._account_key(), str(getattr(g.c, "auth_type", "") or ""))




@pytest.mark.parametrize("host", HOSTS)
async def test_an_old_instance_that_was_owner_asks_the_disk_again(rig3, host: str) -> None:  # noqa: F811
    """Kills "gate remembers its answer per instance": the old instance passed the owns() fast path before the switch."""
    s1, s2 = rig3.sources[1], rig3.sources[2]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True  # first look (check)
    assert await maya.full_sync(s2.repo(), s2.head()) is True  # owns() says yes
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    assert await rita.full_sync(s1.repo(), s1.head()) is True
    r1 = _mark(rita, 1, "rita")
    b1 = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    got = await maya.read_blob(1, b1)
    assert not (got is not None and r1.exists()), "the old instance read rita's r1 on a remembered answer"


def _rita_check_during(g, name: str, rita_stamp_of, seen: list, owner=None):  # noqa: ANN202
    """Runs another account's ``check`` at the start of ``<owner or g>.<name>``: after the gate said yes, before the git use began.
    ``g``'s listing fetch has no time limit: one killed on a loaded machine is retried under a new lease, and that retry's own
    gate rightly drops the copy the other account's check left unsettled. The lease of one use is under test, not the retry."""
    g._listing_limits = lambda _key: (None, None)
    owner = owner or g
    real = getattr(owner, name)

    def wrapped(*a, **k):  # noqa: ANN202
        org, conn = str(g.c.data_entities_processor.org_id), str(g.c.connector_id)
        seen.append(CacheAccess(g.cache_root, access_mod.HeartbeatWatcher()).check(org, conn, rita_stamp_of()))
        return real(*a, **k)

    setattr(owner, name, wrapped)


@pytest.mark.parametrize("host", HOSTS)
async def test_another_account_checking_after_the_gate_finds_the_repository_in_use_full_sync(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    old = _mark(maya, 1, "maya")
    s1.write({"d/more.py": b"more\n"})
    head = s1.commit("more")
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    seen: list = []
    _rita_check_during(maya, "_start", lambda: rita_stamp(rita), seen)
    assert await maya.full_sync(s1.repo(), head) is True
    assert seen, "rita's check did not run"
    for result in seen:
        assert not result and result.busy == frozenset({layout.repo_dir(maya.cache_root, maya.key_of(1)).name}), "maya's lease was not seen"
    assert old.exists(), "rita's check dropped the repository maya was using"
    assert _state(maya, maya.c).split()[1] == "unsettled", "rita settled with a repository maya was using"


@pytest.mark.parametrize("host", HOSTS)
async def test_another_account_checking_after_the_gate_finds_the_repository_in_use_history_walk(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    repo = s1.repo()
    repo.size = 100
    assert await maya.full_sync(repo, s1.head()) is True
    old = _mark(maya, 1, "maya")
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    seen: list = []
    _rita_check_during(maya, "_start", lambda: rita_stamp(rita), seen)
    await maya.history.commit_dates(repo, s1.head(), ["d/f1.py"])
    assert seen and all(not result for result in seen) and old.exists(), "rita's check ran over the repository maya's history walk was using"


@pytest.mark.parametrize("host", HOSTS)
async def test_the_lease_is_given_back_when_the_operation_ends(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    repo = s1.repo()
    repo.size = 100
    assert await maya.full_sync(repo, s1.head()) is True
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    await maya.read_blob(1, blob)
    await maya.fetch_blobs(repo, {blob: ["d/f1.py"]})
    await maya.history.commit_dates(repo, s1.head(), ["d/f1.py"])
    await maya.delta_content(repo, {"d/f1.py": blob}, s1.head())
    await maya.delta(repo, s1.head(), s1.head())
    assert access_mod._LEASES == {}, f"a lease was kept after its operation: {access_mod._LEASES}"
    assert not list(layout.repo_dir(maya.cache_root, maya.key_of(1)).glob("owner.*.json"))


@pytest.mark.parametrize("host", HOSTS)
async def test_an_account_that_did_not_resolve_at_init_is_asked_for_again(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    g, c = _sync(rig3, host)
    c._github_login = None
    asked: list[int] = []

    async def resolve_login() -> bool:
        asked.append(1)
        if len(asked) >= 2:  # the first retry fails too (the rate limit has not reset)
            c._github_login = "maya"
        return c._github_login is not None

    c.resolve_login = resolve_login
    assert await g.full_sync(s1.repo(), s1.head()) is None, "unresolved: git is off"
    assert len(asked) == 1
    assert await g.full_sync(s1.repo(), s1.head()) is None, "asked at most once per interval"
    assert len(asked) == 1
    g._login_retry_at = 0.0  # the next run
    assert await g.full_sync(s1.repo(), s1.head()) is True, "resolved on the retry: git is on again"
    assert len(asked) == 2


@pytest.mark.parametrize("host", HOSTS)
async def test_a_failing_login_retry_never_raises_out_of_the_sync(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    g, c = _sync(rig3, host)
    c._github_login = None

    async def resolve_login() -> bool:
        raise RuntimeError("boom")

    c.resolve_login = resolve_login
    assert await g.full_sync(s1.repo(), s1.head()) is None


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("entry", ["delta", "delta_content", "read_blob"])
async def test_another_account_checking_after_the_gate_finds_the_repository_in_use_other_entries(rig3, host: str, entry: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    repo = s1.repo()
    repo.size = 100
    assert await maya.full_sync(repo, s1.head()) is True
    first = s1.head()
    s1.write({"d/new.py": b"n\n"})
    new = s1.commit("n")
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    new_blob = run_git("rev-parse", "HEAD:d/new.py", cwd=s1.seed)
    old = _mark(maya, 1, "maya")
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    seen: list = []
    hook = {"delta": ("_refresh_own", None), "delta_content": ("_price", None), "read_blob": ("read_blob", maya.content)}[entry]
    _rita_check_during(maya, hook[0], lambda: rita_stamp(rita), seen, owner=hook[1])
    if entry == "delta":
        await maya.delta(repo, first, new)
    elif entry == "delta_content":
        await maya.delta_content(repo, {"d/new.py": new_blob}, new)
    else:
        await maya.read_blob(1, blob)
    assert seen and all(not result for result in seen) and old.exists(), f"rita's check ran over the repository maya's {entry} was using"


@pytest.mark.parametrize("host", HOSTS)
async def test_the_claim_comes_before_the_question(rig3, host: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    order: list[str] = []
    real_claim, real_owns = CacheAccess.claim, CacheAccess.owns
    monkeypatch.setattr(CacheAccess, "claim", lambda self, key: (order.append("claim"), real_claim(self, key))[1])
    monkeypatch.setattr(CacheAccess, "owns", lambda self, *a: (order.append("owns"), real_owns(self, *a))[1])
    lease = await maya._lease(maya.key_of(1))
    assert lease is not None
    lease.release()
    assert order == ["claim", "owns"], order


@pytest.mark.parametrize("host", HOSTS)
async def test_a_sweep_starts_a_new_run_for_the_stuck_repository_warning(rig3, host: str) -> None:  # noqa: F811
    g, _c = _sync(rig3, host)
    access_mod._WARNED_STUCK.add(("somewhere", "r1"))
    await g.sweep()
    assert access_mod._WARNED_STUCK == set()


@pytest.mark.parametrize("host", HOSTS)
async def test_another_account_taking_over_after_the_check_turns_the_gate_away(rig3, host: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """The gate's check has run and dropped what was not this account's; before the gate claims the repository again another
    account's check writes its state. The state is no longer this account's, so there is no lease."""
    s1 = rig3.sources[1]
    omar, _ = _sync(rig3, host)
    omar.c._github_login = "omar"
    assert await omar.full_sync(s1.repo(), s1.head()) is True  # the stored state is omar's
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    real = CacheAccess.check

    def check_then_someone_else(self, org_id, connector_id, stamp):  # noqa: ANN202
        result = real(self, org_id, connector_id, stamp)
        real(self, org_id, connector_id, access_stamp("someone-else", ""))
        return result

    monkeypatch.setattr(CacheAccess, "check", check_then_someone_else)
    assert await maya._lease(maya.key_of(1)) is None, "a lease was given although another account's state was written after the check"
    assert access_mod._LEASES == {}
