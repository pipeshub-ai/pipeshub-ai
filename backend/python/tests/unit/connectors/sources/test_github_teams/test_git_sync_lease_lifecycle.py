"""The lease's life: a claim that lands while another account's check scans, a holder killed with its claim on disk, the drain
giving its lease back (failing, cancelled before its first step, a caller that gave up), nested and double claims, a claim
file removed under its count, two instances of one account, and a claim of another host."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from app.connectors.core.base.content_cache import access as access_mod
from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import (
    CacheAccess,
    Lease,
    access_stamp,
)
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    new_owner,
    reader_owner_file,
)
from tests.support.eventually import until
from tests.support.git_sync_rig import git as run_git
from tests.support.setpriv import needs_setpriv
from tests.unit.connectors.sources.test_github_teams.test_git_sync_account_callers import (
    HOSTS,
    _state,
    _sync,
    rig3,  # noqa: F401
)

pytestmark = [needs_setpriv, pytest.mark.timeout(300)]


def _stamp(g) -> str:
    return access_stamp(g._account_key(), str(getattr(g.c, "auth_type", "") or ""))


def _ids(g):  # noqa: ANN202
    return str(g.c.data_entities_processor.org_id), str(g.c.connector_id)


def _mark(g, i: int, who: str):  # noqa: ANN202
    p = layout.repo_dir(g.cache_root, g.key_of(i)) / "content.git" / f"{who}-only"
    p.write_text(who)
    return p


# ---- 1. another account's check that has already scanned a repository, then the old account claims it -------------------
@pytest.mark.parametrize("host", HOSTS)
async def test_claim_after_the_check_scanned_but_before_it_wrote_the_state(rig3, host: str, monkeypatch) -> None:  # noqa: F811
    """rita's check judges r1 free and drops it; while the check goes on to r2, maya (old instance) claims r1: owns(maya) still
    reads the old 'maya settled' (the state is written after the scan), so maya fetches into r1. The check then writes
    'rita settled' over a repository holding maya's fresh fill."""
    s1, s2, s3 = (rig3.sources[i] for i in (1, 2, 3))
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    assert await maya.full_sync(s2.repo(), s2.head()) is True
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    loop = asyncio.get_running_loop()
    r1 = layout.repo_dir(maya.cache_root, maya.key_of(1)).name
    real_in_use = CacheAccess._in_use
    fired: list[object] = []

    def in_use(self, repo):  # noqa: ANN202
        busy = real_in_use(self, repo)
        if not fired and repo.name != r1:  # r1 was scanned (and dropped) before this one
            fired.append(asyncio.run_coroutine_threadsafe(maya.full_sync(s1.repo(), s1.head()), loop).result(120))
        return busy

    monkeypatch.setattr(CacheAccess, "_in_use", in_use)
    assert await rita.full_sync(s3.repo(), s3.head()) is True
    monkeypatch.setattr(CacheAccess, "_in_use", real_in_use)
    m1 = layout.repo_dir(maya.cache_root, maya.key_of(1)) / "content.git"
    org, conn = _ids(rita)
    owns = CacheAccess(rita.cache_root).owns(org, conn, _stamp(rita))
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    got = await rita.read_blob(1, blob)
    assert fired, "the interleaving did not happen"
    assert not (fired[0] is True and owns and m1.exists() and got is not None), (
        f"maya filled r1 after rita's check scanned it; state={_state(rita, rita.c)!r} rita owns={owns} "
        f"rita read maya's r1 fill={got is not None}"
    )


# ---- 2. a process killed while it holds a lease ------------------------------------------------------------------------------
_HOLDER = r"""
import json, os, sys, time
sys.path.insert(0, os.getcwd())
from pathlib import Path
from app.connectors.core.base.content_cache.access import Lease
Lease.claim(Path(sys.argv[1]))
print("claimed", flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize("host", HOSTS)
async def test_a_process_killed_while_holding_a_lease_does_not_block_for_ever(rig3, host: str) -> None:  # noqa: F811
    s1, s2 = rig3.sources[1], rig3.sources[2]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    rdir = layout.repo_dir(maya.cache_root, maya.key_of(1))
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(rdir)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "claimed"
        claim = reader_owner_file(rdir, proc.pid)
        assert claim.exists()
        org, conn = _ids(maya)
        live = CacheAccess(maya.cache_root, HeartbeatWatcher()).check(org, conn, access_stamp("rita", ""))
        assert not live and rdir.name in live.busy, "a live holder of another process was not seen"
    finally:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
    assert claim.exists(), "the killed holder's claim is left on disk (expected)"
    # the account that owns the cache keeps going over the stale claim
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    # rita's check above left the state 'rita unsettled'; another rita check now finds the holder dead and drops r1
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    assert await rita.full_sync(s2.repo(), s2.head()) is True
    assert _state(rita, rita.c).split()[1] == "settled", "a dead holder's claim keeps the cache unsettled"
    assert not claim.exists(), "the dead holder's claim file was not cleared with the repository"
    assert await rita.full_sync(s1.repo(), s1.head()) is True
    assert await rita.read_blob(1, blob) is not None


async def test_a_dead_claim_under_the_owners_own_settled_cache_is_harmless_but_stays(tmp_path) -> None:
    """Same account: owns() goes straight through; the dead claim is not cleared by anybody until a check of another account
    or the sweeper's idle drop. Records whether it leaks."""
    cache = tmp_path / "c"
    rdir = cache / "o" / "c" / "1"
    rdir.mkdir(parents=True)
    dead = new_owner()
    dead_file = reader_owner_file(rdir, 999_999)
    dead_file.write_text(json.dumps({**{k: getattr(dead, k) for k in dead.__slots__}, "pid": 999_999, "start_ticks": 1}))
    acc = CacheAccess(cache, HeartbeatWatcher())
    assert not acc._in_use(rdir), "a dead local claim must not count as in use"


# ---- 3. the lease handed to the drain, and the drain failing ----------------------------------------------------------
@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("how", ["read_fetch_raises", "footprint_raises", "read_fetch_false", "drain_cancelled"])
async def test_the_drain_gives_the_lease_back_when_it_fails(rig3, host: str, how: str, monkeypatch) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    s1.write({"d/late.py": b"late\n"})
    s1.commit("late")
    late = run_git("rev-parse", "HEAD:d/late.py", cwd=s1.seed)
    rdir = layout.repo_dir(maya.cache_root, maya.key_of(1))

    async def boom(*_a, **_k):  # noqa: ANN202
        raise RuntimeError("boom")

    async def false(*_a, **_k):  # noqa: ANN202
        return False

    if how == "read_fetch_raises":
        monkeypatch.setattr(type(maya), "_read_fetch", boom)
    elif how == "read_fetch_false":
        monkeypatch.setattr(type(maya), "_read_fetch", false)
    elif how == "footprint_raises":
        maya._own_at = -1e9
        monkeypatch.setattr(maya, "_footprint", boom)
    if how == "drain_cancelled":
        fut = asyncio.ensure_future(maya.fetch_blobs(s1.repo(), {late: ["d/late.py"]}))
        for _ in range(200):
            await asyncio.sleep(0)
            if maya.key_of(1) in maya._reading:
                break
        maya._reading[maya.key_of(1)].cancel()  # before the drain's first step: its own cleanup never runs
        assert await until(fut.done), f"{how}: the read waited READ_FETCH_S for a drain that never started"
        out = await fut
    else:
        out = await maya.fetch_blobs(s1.repo(), {late: ["d/late.py"]})
    for _ in range(100):
        if maya.key_of(1) not in maya._reading:
            break
        await asyncio.sleep(0.01)
    assert out is False
    assert access_mod._LEASES == {}, f"{how}: the drain kept its lease: {access_mod._LEASES}"
    assert not list(rdir.glob("owner.*.json")), f"{how}: claim file left"
    # another account is no longer blocked
    org, conn = _ids(maya)
    assert CacheAccess(maya.cache_root, HeartbeatWatcher()).check(org, conn, access_stamp("rita", "")), f"{how}: still busy"


@pytest.mark.parametrize("host", HOSTS)
async def test_a_caller_giving_up_while_the_drain_runs_does_not_free_the_repository(rig3, host: str, monkeypatch) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    s1.write({"d/late.py": b"late\n"})
    s1.commit("late")
    late = run_git("rev-parse", "HEAD:d/late.py", cwd=s1.seed)
    gate = asyncio.Event()
    seen: list = []
    real = type(maya)._read_fetch

    async def slow(self, key, members):  # noqa: ANN202
        await gate.wait()
        org, conn = _ids(maya)
        seen.append(CacheAccess(maya.cache_root, HeartbeatWatcher()).check(org, conn, access_stamp("rita", "")))
        return await real(self, key, members)

    monkeypatch.setattr(type(maya), "_read_fetch", slow)
    caller = asyncio.ensure_future(maya.fetch_blobs(s1.repo(), {late: ["d/late.py"]}))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if maya.key_of(1) in maya._reading:
            break
    caller.cancel()  # the reader gives up
    with pytest.raises(asyncio.CancelledError):
        await caller
    gate.set()
    for _ in range(500):
        if maya.key_of(1) not in maya._reading:
            break
        await asyncio.sleep(0.01)
    (result,) = seen
    assert not result, "rita's check settled while maya's drain was fetching after the caller gave up"
    assert access_mod._LEASES == {}


# ---- 4. nested and double claims in one process ---------------------------------------------------------------------------
def test_nested_and_double_claims(tmp_path) -> None:
    d = tmp_path / "r"
    a = Lease.claim(d)
    b = Lease.claim(d)
    f = reader_owner_file(d, os.getpid())
    a.release()
    a.release()  # double release must not count twice
    assert f.exists(), "the second lease lost its file after the first was released twice"
    assert access_mod._LEASES == {str(d): 1}
    b.release()
    assert not f.exists() and access_mod._LEASES == {}


def test_a_claim_whose_file_was_removed_under_it_is_rewritten_by_the_next_claim(tmp_path) -> None:
    """The count says held while the file is gone (somebody removed it): a later claim does not write it again."""
    d = tmp_path / "r"
    a = Lease.claim(d)
    f = reader_owner_file(d, os.getpid())
    f.unlink()
    b = Lease.claim(d)
    present = f.exists()
    a.release()
    b.release()
    assert present, "the repository reads free while two leases are held (the file is only written on the first claim)"


@pytest.mark.parametrize("host", HOSTS)
async def test_a_nested_lease_in_one_process_keeps_another_accounts_check_away(rig3, host: str) -> None:  # noqa: F811
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    outer = await maya._lease(maya.key_of(1))
    inner = await maya._lease(maya.key_of(1))
    assert outer is not None and inner is not None
    inner.release()
    org, conn = _ids(maya)
    r = CacheAccess(maya.cache_root, HeartbeatWatcher()).check(org, conn, access_stamp("rita", ""))
    outer.release()
    assert not r, "the outer lease was lost when the inner one ended"


# ---- 5. two instances of the same account --------------------------------------------------------------------------------
@pytest.mark.parametrize("host", HOSTS)
async def test_two_instances_of_the_same_account_share_the_cache(rig3, host: str) -> None:  # noqa: F811
    s1, s2 = rig3.sources[1], rig3.sources[2]
    a, _ = _sync(rig3, host)
    a.c._github_login = "maya"
    b, _ = _sync(rig3, host)
    b.c._github_login = "MAYA"
    assert await a.full_sync(s1.repo(), s1.head()) is True
    la = await a._lease(a.key_of(1))
    assert await b.full_sync(s2.repo(), s2.head()) is True
    assert await b.full_sync(s1.repo(), s1.head()) is True, "the second instance was turned away while the first held a lease"
    blob = run_git("rev-parse", "HEAD:d/f1.py", cwd=s1.seed)
    assert await b.read_blob(1, blob) is not None
    la.release()
    assert _state(a, a.c).split()[1] == "settled"
    assert access_mod._LEASES == {}


# ---- 6. another host's lease: it never beats --------------------------------------------------------------------------
def test_a_claim_of_another_host_is_not_stale_while_it_is_young_and_is_named_once(tmp_path, caplog) -> None:
    """The cache directory is per host. A claim of another host (which never beats) is taken as live for FOREIGN_CLAIM_TTL_S, one
    static warning names both hosts, and it counts as stale only once it is older than that."""
    cache = tmp_path / "c"
    rdir = cache / "o" / "c" / "1"
    rdir.mkdir(parents=True)
    (cache / "o" / "c" / ".access").write_text(f"{access_stamp('maya', '')} settled")
    owner = new_owner()
    data = {k: getattr(owner, k) for k in owner.__slots__}
    data["hostname"] = "other-host-" + data["hostname"]
    claim = reader_owner_file(rdir, 4242)
    claim.write_text(json.dumps(data))
    t = [0.0]
    access_mod._WARNED_FOREIGN.clear()
    acc = CacheAccess(cache, HeartbeatWatcher(lambda: t[0]))
    with caplog.at_level("WARNING"):
        first = acc.check("o", "c", access_stamp("rita", ""))
        t[0] = 5.0
        second = acc.check("o", "c", access_stamp("rita", ""))
    assert not first and not second and rdir.exists(), "another host's live claim was called dead and its repository dropped"
    warned = [r.message for r in caplog.records if "claim_of_another_host" in r.message]
    assert len(warned) == 1 and "other-host-" in warned[0], warned
    old = time.time() - access_mod.FOREIGN_CLAIM_TTL_S - 60
    os.utime(claim, (old, old))
    assert acc.check("o", "c", access_stamp("rita", "")) and not rdir.exists(), "an old claim of another host is stale"


def test_a_dead_local_claim_is_cleared_with_its_repository(tmp_path) -> None:
    cache = tmp_path / "c"
    rdir = cache / "o" / "c" / "1"
    rdir.mkdir(parents=True)
    (cache / "o" / "c" / ".access").write_text(f"{access_stamp('maya', '')} settled")
    dead = new_owner()
    data = {k: getattr(dead, k) for k in dead.__slots__}
    data.update(pid=999_999, start_ticks=1)
    claim = reader_owner_file(rdir, 999_999)
    claim.write_text(json.dumps(data))
    assert CacheAccess(cache, HeartbeatWatcher()).check("o", "c", access_stamp("rita", "")), "a dead process's claim blocks for ever"
    assert not rdir.exists()


@pytest.mark.parametrize("host", HOSTS)
async def test_another_account_checking_between_current_and_the_claim_cannot_be_missed(rig3, host: str, monkeypatch) -> None:  # noqa: F811
    """The claim comes before ``current``: another account's check that runs right after ``current`` found the state this
    account's sees the repository in use."""
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    org, conn = _ids(maya)
    real_current = CacheAccess.current
    seen: list = []

    def current_then_rita(self, org_id, connector_id, stamp):  # noqa: ANN202
        found = real_current(self, org_id, connector_id, stamp)
        seen.append(CacheAccess(maya.cache_root, HeartbeatWatcher()).check(org, conn, _stamp(rita)))
        return found

    # make maya take the check path: another account owns the cache first
    omar, _ = _sync(rig3, host)
    omar.c._github_login = "omar"
    assert await omar.full_sync(rig3.sources[2].repo(), rig3.sources[2].head()) is True
    monkeypatch.setattr(CacheAccess, "current", current_then_rita)
    lease = await maya._lease(maya.key_of(1))
    if lease is not None:
        lease.release()
    (result,) = seen
    assert layout.repo_dir(maya.cache_root, maya.key_of(1)).name in result.busy or result.contended or lease is None, (
        "another account's check ran over the repository between current and the claim"
    )


# ---- 7. the gate gives its claim back and keeps away while another check runs -------------------------------------------
@pytest.mark.parametrize("host", HOSTS)
async def test_a_gate_that_turns_away_gives_its_claim_back(rig3, host: str, monkeypatch) -> None:  # noqa: F811
    """The gate claims, finds the state is not this account's after the check, and returns no lease: nothing of its claim may
    stay, in the process count or on disk."""
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    rita, _ = _sync(rig3, host)
    rita.c._github_login = "rita"
    monkeypatch.setattr(CacheAccess, "current", lambda self, *a: False)
    assert await rita._lease(rita.key_of(1)) is None
    assert access_mod._LEASES == {}, "the gate kept its claim after turning away"
    assert not list(layout.repo_dir(rita.cache_root, rita.key_of(1)).glob("owner.*.json")), "the claim file stayed"


@pytest.mark.parametrize("host", HOSTS)
async def test_a_check_running_elsewhere_means_no_git_even_for_a_state_of_this_account(rig3, host: str) -> None:  # noqa: F811
    """The state names this account but is unsettled (a check is under way) and the check lock is held: this caller must not
    use git, for the repository may be dropped under it."""
    s1 = rig3.sources[1]
    g, _ = _sync(rig3, host)
    g.c._github_login = "maya"
    assert await g.full_sync(s1.repo(), s1.head()) is True
    org, conn = _ids(g)
    state = g.cache_root / org / conn / ".access"
    state.write_text(f"{_stamp(g)} unsettled")
    import fcntl

    fd = os.open(g.cache_root / org / conn / access_mod.LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        lease = await g._lease(g.key_of(1))
        assert lease is None, "git was used while another check held the lock"
    finally:
        os.close(fd)


# ---- 8. the warning for a claim of another host is made once per host, not per look --------------------------------------
def test_the_claim_of_another_host_is_named_once_over_many_looks(tmp_path, caplog) -> None:
    cache = tmp_path / "c"
    rdir = cache / "o" / "c" / "1"
    rdir.mkdir(parents=True)
    owner = new_owner()
    data = {k: getattr(owner, k) for k in owner.__slots__}
    data["hostname"] = "other-host-" + data["hostname"]
    reader_owner_file(rdir, 4243).write_text(json.dumps(data))
    access_mod._WARNED_FOREIGN.clear()
    t = [0.0]
    acc = CacheAccess(cache, HeartbeatWatcher(lambda: t[0]))
    with caplog.at_level("WARNING"):
        for i in range(3):
            t[0] = 5.0 * i
            assert acc._in_use(rdir) is True
    assert len([r for r in caplog.records if "claim_of_another_host" in r.message]) == 1


# ---- 9. close() while the gate checks ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("host", HOSTS)
async def test_close_while_the_gate_checks_starts_no_read_fetch_after_close(rig3, host: str, monkeypatch) -> None:  # noqa: F811
    """fetch_blobs passed its closed test and awaits the gate's check in a thread; close() runs meanwhile and finds no drain to
    cancel. When the gate then grants, fetch_blobs must not start a git read fetch after close() returned."""
    s1 = rig3.sources[1]
    maya, _ = _sync(rig3, host)
    maya.c._github_login = "maya"
    assert await maya.full_sync(s1.repo(), s1.head()) is True
    s1.write({"d/late.py": b"late\n"})
    s1.commit("late")
    late = run_git("rev-parse", "HEAD:d/late.py", cwd=s1.seed)
    entered, go = threading.Event(), threading.Event()
    real_check = CacheAccess.check
    monkeypatch.setattr(CacheAccess, "owns", lambda self, *a: False)  # the gate takes the check path

    def check(self, *a):  # noqa: ANN202
        entered.set()
        go.wait(30)
        return real_check(self, *a)

    monkeypatch.setattr(CacheAccess, "check", check)
    fetches_after_close: list = []
    closed_at: list = []
    real_read_fetch = type(maya)._read_fetch

    async def read_fetch(self, key, members):  # noqa: ANN202
        if closed_at:
            fetches_after_close.append(key)
        return await real_read_fetch(self, key, members)

    monkeypatch.setattr(type(maya), "_read_fetch", read_fetch)
    fut = asyncio.ensure_future(maya.fetch_blobs(s1.repo(), {late: ["d/late.py"]}))
    await asyncio.to_thread(entered.wait, 30)
    await maya.close()
    closed_at.append(time.monotonic())
    go.set()
    out = await fut
    for _ in range(300):
        if maya.key_of(1) not in maya._reading:
            break
        await asyncio.sleep(0.02)
    leases = dict(access_mod._LEASES)
    assert not fetches_after_close, f"a git read fetch ran after close() returned (out={out})"
    assert out is False, "fetch_blobs answered from git after close()"
    assert leases == {}, f"lease left: {leases}"
