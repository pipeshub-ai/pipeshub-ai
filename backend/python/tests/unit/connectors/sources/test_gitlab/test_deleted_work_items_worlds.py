"""Generated worlds for the deleted-item check.

Each world is a project that creates, edits, deletes, hides and shows items between hourly runs while GitLab gives
or withholds ``X-Total`` and answers a few calls with a 500. After every run no item GitLab shows may have been removed;
after the changes stop, every deleted or hidden item is gone and every visible one is stored. A failing seed is printed
and goes in ``FIXED_SEEDS``; ``GITLAB_DELETION_SEED`` replays one and
``GITLAB_DELETION_SEED_BASE`` moves the range (the nightly picks a new one).
"""

from __future__ import annotations

import os
import random
from datetime import datetime, timezone

import pytest

from app.connectors.sources.gitlab import deleted_work_items as dwi

from .deletion_world import DAY, OLD, PROJECT, T0, Harness, fail

FIXED_SEEDS: list[int] = []
WORLDS = int(os.environ.get("GITLAB_DELETION_WORLDS", "200"))
_SEED = os.environ.get("GITLAB_DELETION_SEED")


def _seeds(count: int) -> list[int]:
    if _SEED:
        return [int(_SEED)]
    base = int(os.environ.get("GITLAB_DELETION_SEED_BASE", "1000"))     # fixed: parallel workers must collect the same ids
    return [*FIXED_SEEDS, *(base + i for i in range(count))]


def _check_run_removed_nothing_visible(h: Harness, before: int, when: str) -> None:
    for iid in h.store.removed[before:]:
        item = h.world.items[iid]
        assert not h.world._shown(item) or h.world.clock.now_ms() < item.visible_from, f"{when}: removed {iid}, which GitLab shows"


async def _world(seed: int) -> None:
    rnd = random.Random(seed)
    h = Harness()
    n = rnd.randrange(20, 120)
    h.world.add(*range(1, n + 1))
    h.sync_all()
    h.world.x_total_cap = rnd.choice([10_000, 10_000, 5])
    next_iid = n + 1
    hidden_until: dict[int, int] = {}
    for step in range(16):
        live = [i for i, it in h.world.items.items() if not it.deleted]
        for _ in range(rnd.randrange(0, 4)):
            what = rnd.choice(["create", "delete", "hide", "edit", "move_in"])
            if what == "create":
                now = h.clock.now_ms()
                h.world.add(next_iid, created=now, updated=now)
                h.store.put(next_iid, now // 1000 * 1000, now // 1000 * 1000)
                h.items.note_stored(PROJECT, [])
            elif what == "move_in":
                h.world.add(next_iid, created=OLD, updated=h.clock.now_ms())     # arrives with an old created time
            elif live and what == "delete":
                h.world.delete(rnd.choice(live))
            elif live and what == "hide":
                iid = rnd.choice(live)
                h.world.hide(iid)
                hidden_until[iid] = step + rnd.randrange(1, 4)
            elif live and what == "edit":
                h.world.items[rnd.choice(live)].updated = h.clock.now_ms()
            if what in ("create", "move_in"):
                next_iid += 1
        for iid, until in list(hidden_until.items()):
            if until <= step:
                h.world.show(iid)
                del hidden_until[iid]
        if rnd.random() < 0.15:
            h.world.faults["get_issue"] = [fail(rnd.choice([500, 503]))]
        before = len(h.store.removed)
        await h.run()
        _check_run_removed_nothing_visible(h, before, f"seed {seed} step {step}")
        h.clock.advance(3600)
    for iid in list(hidden_until):
        h.world.show(iid)
    h.world.faults.clear()
    for _ in range(14):
        before = len(h.store.removed)
        await h.run()
        _check_run_removed_nothing_visible(h, before, f"seed {seed} settle")
        h.clock.advance(3600)
    for iid, item in h.world.items.items():
        row = h.store.rows.get(iid)
        if item.deleted:
            assert row is None or row["isDeleted"], f"seed {seed}: deleted {iid} is still stored"
        elif iid <= n:
            assert row is not None and not row["isDeleted"], f"seed {seed}: visible {iid} is not stored"


@pytest.mark.parametrize("seed", _seeds(WORLDS))
async def test_no_visible_item_is_removed_and_every_deletion_is_found(seed: int) -> None:
    await _world(seed)


@pytest.mark.parametrize("spacing_min", [1, 3, 6, 15, 60])
@pytest.mark.parametrize("seed", _seeds(int(os.environ.get("GITLAB_DELETION_LAG_WORLDS", "30"))))
async def test_replica_lag_never_removes_at_any_schedule(seed: int, spacing_min: int) -> None:
    """A replica shows a changed item up to 10 minutes late: such an item is a 404 for a while, and must not be removed."""
    rnd = random.Random(seed)
    h = Harness()
    h.world.add(*range(1, 41))
    h.sync_all()
    next_iid = 41
    for _ in range(40):
        now = h.clock.now_ms()
        for _ in range(rnd.randrange(0, 3)):
            lag = rnd.randrange(0, 10 * 60_000)
            h.world.add(next_iid, created=now, updated=now)
            h.world.items[next_iid].visible_from = now + lag
            h.store.put(next_iid, now // 1000 * 1000, now // 1000 * 1000)    # the listing stored it when it was shown
            next_iid += 1
        before = len(h.store.removed)
        await h.run()
        for iid in h.store.removed[before:]:
            assert h.world.items[iid].deleted or h.world.items[iid].hidden, f"seed {seed}: lagging {iid} was removed"
        h.clock.advance(spacing_min * 60)


# --------------------------------------------------------------------------- lag with an old modified time

def _lagging(h: Harness, x: int, shown_at: int, lag_ms: int) -> None:
    """From ``shown_at`` the item is visible, but every read of the check (batch, scan, GET) lands on a replica that is
    ``lag_ms`` behind, so nothing the check reads shows it again before the lag ends."""
    rows, page, get = h.world.work_item_rows, h.world.work_item_page, h.world.get_issue

    def lagging() -> bool:
        return h.clock.now_ms() < shown_at + lag_ms

    async def rows_lagging(project_id, kind, iids):  # noqa: ANN202
        if not lagging():
            return await rows(project_id, kind, iids)
        h.world.items[x].hidden = True
        try:
            return await rows(project_id, kind, iids)
        finally:
            h.world.items[x].hidden = False

    async def page_lagging(project_id, kind, after=None, **kw):  # noqa: ANN202
        if not lagging():
            return await page(project_id, kind, after, **kw)
        h.world.items[x].hidden = True
        try:
            return await page(project_id, kind, after, **kw)
        finally:
            h.world.items[x].hidden = False

    def get_lagging(project_id, issue_iid):  # noqa: ANN202
        if lagging() and issue_iid == x:
            h.world.calls.append(("get_issue", {"iid": issue_iid}))
            return fail(404, "404 Not Found")
        return get(project_id, issue_iid)

    h.world.work_item_rows = rows_lagging
    h.world.work_item_page = page_lagging
    h.world.get_issue = get_lagging


@pytest.mark.parametrize("lag_min", [2, 10, 14, 20])
@pytest.mark.parametrize("how", ["shown_again", "imported"])
@pytest.mark.parametrize("spacing_min", [1, 3, 6])
async def test_an_item_shown_with_an_old_modified_time_is_not_removed_on_a_lagging_replica(
    how: str, spacing_min: int, lag_min: int,
) -> None:
    """An item becomes visible without its ``updated_at`` moving (shown again, access granted, an import that keeps
    source times), is stored by the listing from an up-to-date replica, and every read of the next runs lands on a
    replica up to 14 minutes behind. Two 404s 15 minutes apart are needed to remove, so a lag under 15 minutes
    never removes it, at any spacing; a lag of 20 minutes does (the control)."""
    h = Harness()
    h.world.add(*range(1, 32))
    h.sync_all()
    x = 31
    if how == "shown_again":
        h.world.hide(x)
        await h.run_confirmed()                         # truly hidden: removed
        assert x in h.store.removed
        h.clock.advance(3600)
        h.world.show(x)
        h.sync_all()                                    # the listing stores it again, with its old times
    else:
        h.store.rows.pop(x)
        h.store.put(x, OLD, OLD)                        # created long ago elsewhere, stored with its old times
    h.items.note_stored(PROJECT, [])
    shown_at = h.clock.now_ms()
    _lagging(h, x, shown_at, lag_min * 60_000)
    removed_before = len(h.store.removed)
    for _ in range(int(40 / spacing_min)):
        await h.run()
        h.clock.advance(spacing_min * 60)
    if lag_min >= 15:
        assert x in h.store.removed[removed_before:]                    # control: the rule is what keeps it
        return
    assert x not in h.store.removed[removed_before:], "a live item was removed on a lagging replica's 404"
    assert x in h.store.live() and h.state()["confirm"] == []          # the first 404 was dropped when it was seen


@pytest.mark.parametrize("spacing_min", [1, 3, 6])
@pytest.mark.parametrize("seed", _seeds(int(os.environ.get("GITLAB_DELETION_LAG_WORLDS", "30")) // 3))
async def test_new_items_lagging_up_to_14_minutes_are_never_removed(seed: int, spacing_min: int) -> None:
    """Generated worlds with lags up to 14 minutes: no removal of an item GitLab has."""
    rnd = random.Random(seed)
    h = Harness()
    h.world.add(*range(1, 41))
    h.sync_all()
    nxt = 41
    for _ in range(60):
        now = h.clock.now_ms()
        for _ in range(rnd.randrange(0, 3)):
            h.world.add(nxt, created=now, updated=now)
            h.world.items[nxt].visible_from = now + rnd.randrange(0, 14 * 60_000)
            h.store.put(nxt, now // 1000 * 1000, now // 1000 * 1000)
            nxt += 1
        if rnd.random() < 0.2:
            h.world.delete(rnd.choice([i for i, it in h.world.items.items() if it.visible] or [1]))
        before = len(h.store.removed)
        await h.run()
        for iid in h.store.removed[before:]:
            assert h.world.items[iid].deleted, f"seed {seed}: lagging {iid} removed"
        h.clock.advance(spacing_min * 60)


# --------------------------------------------------------------------------- a poison node in a tie group

def _tie_world(rnd: random.Random, tie: tuple[int, int], unstored_from_tie: bool) -> tuple[Harness, set[int]]:
    h = Harness()
    before, after = rnd.randrange(0, 150), rnd.randrange(0, 150)
    ms = OLD + 3 * DAY + rnd.choice([0, 1, 456, 999])
    iid = 1
    for _ in range(before):
        h.world.add(iid, created=OLD + iid * 1000)
        iid += 1
    tie_ids = []
    for _ in range(rnd.randrange(*tie)):
        h.world.add(iid, created=ms)
        tie_ids.append(iid)
        iid += 1
    for _ in range(after):
        h.world.add(iid, created=ms + 5000 + iid * 1000)
        iid += 1
    h.sync_all()
    first = tie_ids[0] if unstored_from_tie else 1
    unstored = set(rnd.sample(range(first, iid), min(iid - first, rnd.randrange(1, 40))))
    for u in unstored:
        h.store.rows.pop(u, None)
    h.world.poison[rnd.choice(tie_ids)] = rnd.choice(["node", "node", "field"])
    return h, unstored


@pytest.mark.parametrize(("tie", "unstored_from_tie"), [((2, 320), False), ((100, 320), True)], ids=["any", "over99"])
@pytest.mark.parametrize("seed", _seeds(int(os.environ.get("GITLAB_DELETION_POISON_WORLDS", "40"))))
async def test_a_poison_node_in_a_tie_group_loses_no_visible_item(
    seed: int, tie: tuple[int, int], unstored_from_tie: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visible items PipesHub lacks, anywhere around a node GraphQL can never read (in a group of 2-320 items sharing
    one millisecond), are all brought in, and nothing is removed. The ladder takes the good pages it reads, so items
    on the failing page before the poison node are not skipped."""
    rnd = random.Random(seed)
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MIN", (5, rnd.choice([3, 10, 200])))
    h, unstored = _tie_world(rnd, tie, unstored_from_tie)
    for _ in range(40):
        await h.run()
        h.clock.advance(3600)
        if unstored <= h.store.live():
            break
    assert h.store.removed == []
    missing = sorted(unstored - h.store.live())
    assert not missing, f"seed {seed}: never brought in: {missing[:10]} (of {len(missing)})"


# --------------------------------------------------------------------------- an item reached late in a run

def _late_world(latency_s: float, target: int, shown_at_s: float, lag_s: float) -> Harness:
    """2,000 stored issues; each GraphQL batch takes ``latency_s``, so ``target`` is looked up minutes into the run. It
    is live on GitLab's primary from ``shown_at_s`` after the first run starts (old modified time, so no row hold), and
    every replica the check reads lags ``lag_s`` behind."""
    h = Harness()
    h.world.add(*range(1, 2001))
    h.sync_all()
    h.world.latency["work_item_rows"] = latency_s
    h.world.items[target].visible_from = T0 + int((shown_at_s + lag_s) * 1000)
    return h


@pytest.mark.parametrize("lag_min", [0, 5, 8, 9, 12, 14])
async def test_a_lag_under_15_minutes_never_removes_an_item_looked_up_late_in_the_run(lag_min: int) -> None:
    """The item's first 404 comes 425 s into the run; the next run starts 15 minutes after the first
    one started. Stamped with the run's start, lags of 9-14 minutes removed it."""
    h = _late_world(25.0, 1650, 400.0, lag_min * 60.0)
    run1 = h.clock.t
    await h.run()
    for at in (15, 30, 45):
        h.clock.t = max(h.clock.t, run1 + at * 60)
        await h.run()
    assert 1650 not in h.store.removed


@pytest.mark.parametrize("seed", _seeds(int(os.environ.get("GITLAB_DELETION_LAG_WORLDS", "30"))))
async def test_random_late_lookups_with_lags_under_15_minutes_never_remove(seed: int) -> None:
    """Random worlds: random batch latency, item position, showing time and lag (< 15 min); the second
    run 15-18 minutes after the first started, then a run every 15 minutes for 2 hours."""
    rnd = random.Random(seed)
    lat = rnd.uniform(0.3, 30.0)
    k = min(int(400 / (lat + 0.1)), 19)
    target = 100 * rnd.randrange(0, k + 1) + rnd.randrange(1, 101)
    get1 = (target - 1) // 100 * (lat + 0.1) + lat + 0.1
    lag = rnd.uniform(0.0, 15 * 60 - 1)
    h = _late_world(lat, target, rnd.uniform(0.0, max(0.0, get1 - 1)), lag)
    run1 = h.clock.t
    await h.run()
    h.clock.t = run1 + 15 * 60 + rnd.uniform(0, 3 * 60)
    for _ in range(8):
        start = h.clock.t
        await h.run()
        h.clock.t = start + 15 * 60
    assert target not in h.store.removed, f"seed {seed}: live item {target} removed with a lag of {lag / 60:.1f} min"


MODIFIED = (datetime.fromtimestamp((OLD - DAY) / 1000, tz=timezone.utc), None)   # a bound every stored item meets


def _count_reads(h: Harness, mode: str) -> None:
    """``zero``: GitLab counts nothing; ``missing``: no X-Total and the GraphQL count fails; ``nonzero``: GitLab still
    counts the items while each lookup answers 404 (a per-item fault)."""
    w = h.world
    w.count_override = 37 if mode == "nonzero" else None
    w.x_total_cap = -1 if mode == "missing" else 10_000
    w.fault_when[:] = [lambda name, kw: fail(500) if name == "count_work_items" else None] if mode == "missing" else []


@pytest.mark.parametrize("seed", _seeds(int(os.environ.get("GITLAB_DELETION_HOLD_WORLDS", "60"))))
async def test_no_item_is_removed_while_the_zero_count_hold_runs_without_a_report(seed: int) -> None:
    """Every stored item is gone on GitLab; runs 1-150 minutes apart for 3 days, the count reading zero, missing or
    non-zero in random stretches, or turned off by a Modified bound. Each run is checked against a model of the hold:
    the clock starts at the first 0 (with items stored), a non-zero count or an empty project clears it, a missing
    count (a Modified-bound run is one) neither starts nor clears it and keeps its verdict. A held run looks nothing up, removes nothing and says so; the first run past 24 hours says
    once that the items are now removed; no removal happens while the clock runs before that report."""
    rnd = random.Random(seed)
    h = Harness()
    h.world.add(*range(1, rnd.choice([30, 150, 450]) + 1))
    h.sync_all()
    for item in h.world.items.values():
        item.hidden = True
    z0 = last = 0
    held = released = 0
    reported = False
    mode, left = "zero", 0
    end = h.clock.now_ms() + 3 * DAY
    while h.clock.now_ms() < end:
        if left == 0:
            mode, left = rnd.choices(["zero", "missing", "modified", "nonzero"], [5, 2, 2, 1])[0], rnd.randint(1, 12)
        left -= 1
        _count_reads(h, "zero" if mode == "modified" else mode)
        now, stored = h.clock.now_ms(), len(h.store.live())
        gets, removed = h.world.n_calls("get_issue"), len(h.store.removed)
        await h.run(modified=MODIFIED if mode == "modified" else (None, None))
        missing = mode in ("missing", "modified")
        hold = False
        if stored and (mode == "zero" or (missing and z0)):
            z0 = z0 or now
            hold = now - z0 < DAY
            held += hold
            if not hold and last < z0 + DAY:
                released, reported = released + 1, True
        elif not missing:
            z0, reported = 0, False
        removed = len(h.store.removed) - removed
        assert not (removed and z0 and not reported), f"seed {seed}: {removed} removed with no report ({mode} count)"
        assert h.state()["z0"] == z0, f"seed {seed}: clock {h.state()['z0']}, model {z0}"
        assert not hold or (removed == 0 and h.world.n_calls("get_issue") == gets), f"seed {seed}: a held run acted"
        assert len([p for p in h.problems if "until this has lasted 24 hours" in p]) == held, f"seed {seed}"
        assert len([p for p in h.problems if "they are now removed" in p]) == released, f"seed {seed}"
        last = now
        h.clock.advance(rnd.randint(1, 150) * 60)
