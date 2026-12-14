"""The deleted-item check: deletions found at any size, items that come back, and no live item removed.

Each test drives the real ``DeletedWorkItems`` and ``DeletionStateStore`` against ``deletion_world.World`` (GitLab for
one project) and ``Store`` (what PipesHub holds), on a clock that moves only when something sleeps or a call has a
latency.
"""

from __future__ import annotations

import asyncio
import json
import random
import tracemalloc
from types import SimpleNamespace

import pytest

from app.connectors.sources.gitlab import deleted_work_items as dwi
from app.connectors.sources.gitlab import deletion_index as dix
from app.connectors.sources.gitlab.common.utils import parse_item_id_from_url
from app.connectors.sources.gitlab.deletion_state import (
    default_state,
    encode_state,
    merge_states,
)

from .deletion_world import DAY, OLD, PROJECT, T0, FakeClock, Harness, fail, ok


def stored_world(n: int, **fields) -> Harness:
    """A project of ``n`` issues, all stored."""
    h = Harness()
    h.world.add(*range(1, n + 1), **fields)
    h.sync_all()
    return h


def dt(ms: int):  # noqa: ANN201
    return dwi._ms_to_dt(ms)


# --------------------------------------------------------------------------- lookups, removal and the stored side

async def test_no_count_above_ten_thousand_still_finds_deletions() -> None:
    h = stored_world(30)
    h.world.x_total_cap = 5            # GitLab gives no X-Total, as above 10,000 items
    h.world.delete(7)
    await h.run_confirmed()
    assert h.store.removed == [7]
    assert h.store.live() == set(range(1, 31)) - {7}


async def test_the_same_holds_for_merge_requests() -> None:
    h = Harness(dwi.MERGE_REQUESTS)
    h.world.add(1, 2, 3)
    for i in (1, 2, 3):
        h.store.put(i, webUrl=f"https://gitlab.com/acme/web/-/merge_requests/{i}")
    h.world.x_total_cap = 1
    h.world.delete(2)
    h.store.rows = {i: {**r, "webUrl": f"https://gitlab.com/acme/web/-/merge_requests/{i}"} for i, r in h.store.rows.items()}
    await h.run_confirmed()
    assert h.store.removed == [2]
    assert h.world.n_calls("get_merge_request") == 2 and h.world.n_calls("get_issue") == 0


@pytest.mark.parametrize("failure", [fail(500), fail(503), fail(403, "403 Forbidden"), fail(504, "timeout"), fail(None, "boom")])
async def test_a_failed_existence_read_removes_nothing_and_retries(failure) -> None:
    h = stored_world(5)
    h.world.delete(2)
    h.world.faults["get_issue"] = [failure]
    await h.run()
    assert h.store.removed == []
    assert h.state()["retry"] == [2]
    assert h.problems == []                       # a transient failure is not a sync problem
    assert h.c.run_state.rate_limited is False
    h.clock.advance(3600)
    await h.run()
    assert h.store.removed == [] and [i for i, _ in h.state()["confirm"]] == [2]   # the retried lookup's 404 is a first one
    assert h.state()["retry"] == []
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert h.store.removed == [2]


# --------------------------------------------------------------------------- batches and their fallback

async def test_the_check_never_holds_one_op_over_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """10,000 stored merge requests with 0.5 s per read: no run spends more than its own budget, and a pass of
    hourly-sized runs completes within 24 runs."""
    h = stored_world(10_000)
    h.world.latency = {"work_item_rows": 0.5, "work_item_page": 0.5}
    longest_run = 0.0
    for _run in range(24):
        before = h.clock.monotonic()
        await h.run()
        longest_run = max(longest_run, h.clock.monotonic() - before)
        h.clock.advance(3600)
        if h.state()["passes"] >= 1:
            break
    assert h.state()["passes"] >= 1
    assert longest_run <= dwi.DELETION_KIND_SECONDS + 1
    assert h.store.removed == []


async def test_an_outlier_iid_does_not_slow_the_check() -> None:
    h = stored_world(2000)
    h.world.add(10_000_000)
    h.sync_all()
    h.world.delete(50)
    for _ in range(2):
        await h.run()
        h.clock.advance(3600)
    assert 50 in h.store.removed and len(h.store.removed) == 1


# --------------------------------------------------------------------------- failures that never remove

async def test_a_constant_count_gap_does_not_boost() -> None:
    h = stored_world(10)
    h.world.count_extra = 5                        # the count includes types the lists omit
    susp = []
    for _ in range(6):
        await h.run()
        susp.append(h.state()["susp"])
        h.clock.advance(3600)
    assert h.state()["gap"] == 5
    assert susp[2:] == [0, 0, 0, 0]
    assert h.state()["bused"] == 0


async def test_an_old_check_state_is_ignored() -> None:
    h = stored_world(3)
    h.sp.docs[h.items._key(PROJECT)] = {"total": 9, "checked_at": 1, "sweep_pending": True}
    h.world.delete(2)
    await h.run_confirmed()
    assert h.store.removed == [2]                  # only a 404 removes, whatever the old state said
    doc = h.sp.docs[h.items._key(PROJECT)]
    assert doc["v"] == 2 and "sweep_pending" not in doc and "total" not in doc


async def test_an_unreadable_count_still_checks_and_removes_only_on_404() -> None:
    h = stored_world(6)
    h.world.x_total_cap = 0
    h.world.faults["count_work_items"] = [fail(503)] * 5
    h.world.delete(4)
    await h.run()
    assert h.state()["cfail"] == 1
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert h.store.removed == [4] and h.problems == []


async def test_the_count_breaker_opens_after_three_failures() -> None:
    h = stored_world(4)
    h.world.x_total_cap = 0
    h.world.faults["count_work_items"] = [fail(503)] * 20
    for _ in range(3):
        await h.run()
        h.clock.advance(3600)
    assert h.world.n_calls("count_work_items") == 3 and h.state()["cskip"] > h.clock.now_ms()
    await h.run()
    assert h.world.n_calls("count_work_items") == 3        # no count for 24 h
    h.clock.advance(25 * 3600)
    await h.run()
    assert h.world.n_calls("count_work_items") == 4


async def test_the_count_never_removes() -> None:
    h = stored_world(8)
    h.world.count_override = 0                      # GitLab claims there is nothing
    for _ in range(4):
        await h.run()
        h.clock.advance(3600)
    assert h.store.removed == [] and h.store.live() == set(range(1, 9))


# --------------------------------------------------------------------------- budgets and pacing

async def test_a_failing_batch_is_retried_then_skipped_with_one_notice() -> None:
    h = stored_world(150)
    h.world.fault_when.append(
        lambda name, kw: fail(500) if name == "work_item_rows" and kw["iids"][0] == 1 else
        (fail(500) if name == "list_issues" and kw.get("iids") and "created_after" not in kw and kw["iids"][0] == 1 else None))
    for _ in range(3):
        await h.run()
        h.clock.advance(3600)
    assert h.store.removed == []
    assert len([p for p in h.problems if "could not be checked" in p]) == 1
    assert h.state()["bad"] == [[1, 2]]           # reset to 2 at the pass end: retried once at the next pass start


async def test_lookups_that_keep_failing_do_not_hold_the_sweep() -> None:
    """200 lookups wait to be retried and keep failing: each is dropped after its retry (the sweep reaches it again),
    so the sweep goes on and a deleted item further on still gets its first 404. A failed lookup removes nothing."""
    h = stored_world(250)
    h.world.delete(240)
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "get_issue" and kw["iid"] <= 200 else None)
    h.edit_state(retry=list(range(1, 201)))
    await h.run()
    assert h.world.n_calls("get_issue") == 201                 # each retry once, then 240's first 404
    assert h.state()["retry"] == [] and [i for i, _ in h.state()["confirm"]] == [240] and h.store.removed == []
    h.clock.advance(3600)
    await h.run()
    assert h.store.removed == [240] and h.world.n_calls("get_issue") == 202
    stale = stored_world(30)
    stale.edit_state(retry=list(range(1000, 1200)))        # entries that are no longer stored are dropped
    await stale.run()
    assert stale.state()["retry"] == []


async def test_removals_are_capped_per_run() -> None:
    """At most 100 first 404s wait at a time, so a run removes at most 100; a full list stops the sweep with its cursor
    kept and drops no entry."""
    h = stored_world(1000)
    h.world.delete(*[i for i in range(1, 1001) if i % 20 < 9])      # 450
    per_run = []
    for _ in range(12):
        before = len(h.store.removed)
        await h.run()
        per_run.append(len(h.store.removed) - before)
        assert len(h.state()["confirm"]) <= dwi.DELETION_CONFIRM_MAX
        h.clock.advance(3600)
        if len(h.store.removed) == 450:
            break
    assert per_run[0] == 0 and per_run[1] == 100 and max(per_run) <= 100
    assert len(h.store.removed) == 450 and h.store.live() == {i for i in range(1, 1001) if i % 20 >= 9}


async def test_a_404_removes_only_with_a_second_one_15_minutes_later() -> None:
    """The first 404 waits in ``confirm`` with its time; runs within 15 minutes do not look it up again; the first
    run 15 minutes after it does, and a second 404 removes."""
    h = stored_world(100)
    h.world.delete(*range(1, 61))
    await h.run()
    first = dict(h.state()["confirm"])
    assert h.store.removed == [] and sorted(first) == list(range(1, 61))
    assert all(T0 < at <= h.clock.now_ms() for at in first.values())         # each stamped at its own GET
    gets = h.world.n_calls("get_issue")
    early = min(first.values())
    for at_ms in [*(early + m * 60_000 for m in range(1, 15)), early + 15 * 60_000 - 1]:
        h.clock.t = at_ms / 1000                                              # a run starting exactly then
        await h.run()
    assert h.store.removed == [] and h.world.n_calls("get_issue") == gets    # inside 15 minutes: no second lookup
    h.clock.t = (max(first.values()) + 15 * 60_000) / 1000
    await h.run()
    assert sorted(h.store.removed) == list(range(1, 61)) and h.state()["confirm"] == []


async def test_a_lying_server_loses_the_second_vote() -> None:
    h = stored_world(100)
    h.world.delete(*range(1, 61))
    await h.run()
    h.world.items.update({i: h.world.items[i] for i in range(1, 61)})
    for i in range(1, 61):
        h.world.items[i].deleted = False           # the first answer was a lag or a fault
    h.clock.advance(3600)
    await h.run()
    assert h.store.removed == []


# --------------------------------------------------------------------------- passes and cursors

async def test_a_missing_project_removes_nothing() -> None:
    h = stored_world(5)
    h.world.delete(2)
    h.world.get_404_text = "404 Project Not Found"      # python-gitlab's real text for a project, not an item
    await h.run()
    assert h.store.removed == []
    h2 = stored_world(5)
    h2.world.project_gone = True
    await h2.run()
    assert h2.store.removed == [] and h2.world.n_calls("get_issue") == 0


async def test_an_item_the_user_trashed_is_not_brought_back() -> None:
    h = stored_world(6)
    h.store.rows[4].update(isDeleted=True, deleteSource="USER")
    h.store.rows[5].update(isDeleted=True, deleteSource="CONNECTOR")
    await h.run()
    ingested = {i for batch in h.ingested for i in batch}
    assert 4 not in ingested and 5 in ingested
    assert h.store.rows[5]["isDeleted"] is False


async def test_graphql_errors_fall_back_to_rest_and_never_remove() -> None:
    h = stored_world(6)
    h.world.delete(3)
    h.world.faults["work_item_rows"] = [fail(None, "GraphQL errors: complexity")]
    await h.run()
    assert h.world.n_calls("list_issues") >= 2         # the count, then the REST iids list
    assert [iid for iid, _ in h.state()["confirm"]] == [3]   # REST answered: normal processing
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert h.store.removed == [3]
    h2 = stored_world(6)
    h2.world.delete(3)
    h2.world.faults["work_item_rows"] = [fail(None, "GraphQL errors: complexity")]
    h2.world.fault_when.append(lambda n, kw: fail(500) if n == "list_issues" and kw.get("iids") and "created_after" not in kw else None)
    await h2.run()
    assert h2.store.removed == [] and h2.state()["bad"] == [[1, 1]]
    h3 = stored_world(6)
    h3.world.faults["work_item_rows"] = [fail(404, "404 Project Not Found")]
    await h3.run()
    assert h3.store.removed == [] and h3.world.n_calls("get_issue") == 0 and h3.world.n_calls("list_issues") == 1


# --------------------------------------------------------------------------- the Created filter

async def test_created_filter_removal_needs_the_same_range_twice() -> None:
    h = Harness()
    for i in range(1, 11):
        h.world.add(i, created=OLD + i * DAY)
    h.sync_all()
    lo = dt(OLD + 4 * DAY)
    await h.run(created=(lo, None))
    assert h.store.removed == []                          # first sighting of the range
    await h.run(created=(lo, None))
    assert sorted(h.store.removed) == [1, 2, 3]
    assert h.world.n_calls("get_issue") == 0              # no GitLab call for what the filter excludes
    await h.run(created=(dt(OLD + 5 * DAY), None))        # a new range: no removal until it is seen twice
    assert sorted(h.store.removed) == [1, 2, 3]


async def test_a_second_precision_time_never_removes_an_item_inside_the_range() -> None:
    """GitLab and the connector keep whole seconds; the bound is finer. An item created 600 ms into the second
    after a bound that falls 200 ms into the previous reads as ``t`` < bound and is still in range."""
    h = Harness()
    lo_ms = OLD + 4 * DAY + 200
    h.world.add(1, created=OLD + 4 * DAY + 600)            # truly in range, stored as ...000
    h.world.add(2, created=OLD + 4 * DAY - 1500)           # truly out
    h.sync_all()
    assert h.store.rows[1]["sourceCreatedAtTimestamp"] < lo_ms
    for _ in range(2):
        await h.run(created=(dt(lo_ms), None))
    assert h.store.removed == [2]
    assert dix.can_be_in_range(OLD + 4 * DAY, lo_ms, -1) and not dix.can_be_in_range(OLD + 4 * DAY - 1000, lo_ms, -1)
    assert dix.can_be_in_range(dix.UNKNOWN_TIME, lo_ms, lo_ms + 5)


async def test_out_of_range_items_cost_no_fetch() -> None:
    h = Harness()
    for i in range(1, 11):
        h.world.add(i, created=OLD + i * DAY)
    for i in range(1, 5):
        h.store.put(i, created=OLD + i * DAY)          # the others are visible but not stored
    lo = dt(OLD + 8 * DAY)
    for _ in range(3):
        await h.run(created=(lo, None))
    fetched = {i for call in h.world.calls if call[0] == "list_issues" and call[1].get("iids") for i in call[1]["iids"]}
    assert fetched <= {8, 9, 10}                        # only what is in range is fetched
    assert {8, 9, 10} <= h.store.live()


async def test_ingest_follows_the_listing_filters_and_leaves_the_checkpoint() -> None:
    h = stored_world(5)
    h.world.hide(5)
    await h.run_confirmed()
    h.world.show(5)
    h.clock.advance(3600)
    lo, hi, ma, mb = dt(OLD - DAY), dt(T0), dt(OLD - DAY), dt(T0)
    await h.run(created=(lo, hi), modified=(ma, mb))
    ingest = [kw for n, kw in h.world.calls if n == "list_issues" and kw.get("iids") and "created_after" in kw]
    assert ingest and ingest[-1]["created_after"] == lo and ingest[-1]["updated_before"] == mb
    assert list(h.sp.docs) == [h.items._key(PROJECT)]    # nothing but the check's own state was written


async def test_a_modified_bound_turns_the_count_off_and_still_finds_deletions() -> None:
    h = stored_world(8)
    h.world.delete(6)
    await h.run_confirmed(modified=(None, dt(T0)))
    assert h.store.removed == [6]
    assert h.world.n_calls("count_work_items") == 0
    assert not any(kw.get("per_page") == 1 for n, kw in h.world.calls if n == "list_issues")   # no X-Total read either


# --------------------------------------------------------------------------- items that come back

async def test_issues_hidden_for_a_while_come_back() -> None:
    h = stored_world(10)
    h.world.hide(3, 4)
    await h.run_confirmed()
    assert sorted(h.store.removed) == [3, 4]               # two 404s 15 minutes apart trashed them
    h.world.show(3, 4)
    for _ in range(2):
        h.clock.advance(3600)
        await h.run()
    assert {3, 4} <= h.store.live()                         # back within two runs of reappearing
    assert not any(h.store.rows[i]["isDeleted"] for i in (3, 4))


async def test_r_keeps_a_third_of_the_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dwi, "DELETION_CALLS_RUN", 30)
    h = stored_world(20_000)
    h.world.x_total_cap = 0
    h.world.faults["count_work_items"] = [fail(503)] * 50
    await h.run()
    assert h.world.n_calls("work_item_rows") >= 15 and h.world.n_calls("work_item_page") >= 3


# --------------------------------------------------------------------------- the count and the boost

async def test_a_shared_iid_is_never_looked_up() -> None:
    h = stored_world(5)
    h.store.rows[50] = {**h.store.rows[5], "_key": "rec-5b", "externalRecordId": "ext-5b"}   # a second row, iid 5
    h.world.delete(5)
    for _ in range(2):
        await h.run()
    assert h.store.removed == [] and not any(c[1].get("iid") == 5 for c in h.world.calls if c[0] == "get_issue")
    index = dix.book_of(h.c).items[(PROJECT, "issue")]
    assert 5 in index.shared and index.pos(5) == -1
    # a later write of a record with an iid already held under another key shares it too
    index.add(3, "someone-else", 1, 1)
    assert 3 in index.shared and index.pos(3) == -1


async def test_a_record_that_no_longer_has_the_iid_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Between the index read and the removal the stored record under that key became another item's."""
    h = stored_world(5)
    h.world.delete(3)
    real = h.get_record_by_key

    async def moved(key: str, **kw):  # noqa: ANN202
        node = await real(key, **kw)
        return None if node is None else {**node, "webUrl": "https://gitlab.com/acme/web/-/issues/99"}

    monkeypatch.setattr(h, "get_record_by_key", moved)
    await h.run()
    assert h.store.removed == []


def test_the_parse_survives_issue_named_namespaces() -> None:
    assert parse_item_id_from_url("https://gitlab.com/acme/issues/2024/web/-/issues/7") == 7
    assert parse_item_id_from_url("https://gitlab.com/acme/issues/web/-/work_items/5") == 5
    assert parse_item_id_from_url("https://gitlab.com/acme/merge_requests/5/web/-/merge_requests/3") == 3


async def test_a_failed_stored_read_skips_the_check() -> None:
    h = stored_world(5)
    h.world.delete(2)
    h.store.fail_reads = 1
    await h.run()
    assert h.world.calls == [] and h.sp.writes == 0 and h.problems == [] and h.store.removed == []
    await h.run_confirmed()
    assert h.store.removed == [2]


async def test_a_state_left_by_an_older_build_is_fresh() -> None:
    for extra, s_changes in (({"sweep_pending": True}, {}), ({}, {"v2_at": T0 - 8 * DAY})):
        h = stored_world(5)
        s = {**default_state(), "dcur": 3, "v2_at": T0, **s_changes}
        h.sp.docs[h.items._key(PROJECT)] = {"v": 2, "rev": 4, "s": encode_state(s), **extra}
        await h.run()
        first = h.world.calls[next(i for i, c in enumerate(h.world.calls) if c[0] == "work_item_rows")][1]
        assert first["iids"][0] == 1                    # started a pass over: dcur 3 was not trusted


async def test_the_rows_hook_gets_both_directions() -> None:
    h = stored_world(4, notes=2, author_state="blocked")
    await h.run()
    assert h.rows_seen, "no rows given to the hook"
    for _kind, rows in h.rows_seen:
        assert all(r.notes_count == 2 and r.author_state == "blocked" and r.created_ms and r.updated_ms for r in rows)
    assert len(h.rows_seen) >= 2                        # a D batch and an R page


# --------------------------------------------------------------------------- state and races

@pytest.mark.parametrize("spacing_min", [1, 3, 6])
async def test_a_just_changed_row_is_not_looked_up_at_any_spacing(spacing_min: int) -> None:
    h = stored_world(5)
    h.store.rows[2]["sourceLastModifiedTimestamp"] = T0 - 5 * 60_000
    h.world.delete(2)
    for _ in range(2):
        await h.run()
        h.clock.advance(spacing_min * 60)
    assert h.world.n_calls("get_issue") == 0 and h.store.removed == [] and h.state()["retry"] == []
    h.clock.advance(30 * 60)
    await h.run_confirmed()
    assert h.store.removed == [2]


async def test_a_held_retry_entry_is_kept_without_a_lookup() -> None:
    h = stored_world(5)
    h.store.rows[2]["sourceLastModifiedTimestamp"] = T0 - 60_000
    h.world.delete(2)
    h.edit_state(retry=[3], confirm=[[2, T0 - DAY]])          # the first 404 is old: only the row's time holds it
    h.store.rows[3]["sourceLastModifiedTimestamp"] = T0 - 60_000
    await h.run()
    assert h.world.n_calls("get_issue") == 0 and h.state()["retry"] == [3] and h.state()["confirm"] == [[2, T0 - DAY]]


async def test_a_future_dated_row_is_looked_up() -> None:
    h = stored_world(2000)
    ahead = T0 + 365 * DAY
    for i in range(1, 2001):
        h.store.rows[i]["sourceLastModifiedTimestamp"] = ahead
    h.store.rows[7]["sourceLastModifiedTimestamp"] = T0 + 10 * 60_000     # within 15 min ahead: held
    deleted = [i for i in range(1, 2001) if i % 20 < 3 and i != 7]
    h.world.delete(*deleted, 7)
    for _ in range(30):
        await h.run()
        h.clock.advance(3600)
        if h.state()["passes"] >= 2:
            break
    assert set(deleted) <= set(h.store.removed)
    assert 7 not in h.store.removed or h.clock.now_ms() > T0 + 10 * 60_000   # the held one waits
    assert "defer" not in json.dumps(h.state())


# --------------------------------------------------------------------------- stops, deadlines and refusals

def _waits(h: Harness) -> list[float]:
    return [x for x in h.clock.slept if x > 1]   # not the pace


def _gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


async def test_the_check_is_paced_and_ignores_remaining() -> None:
    h = stored_world(250)
    await h.run()
    assert min(_gaps(h.world.times)) >= dwi.DELETION_PACE_OTHER_S - 1e-5
    g = stored_world(250)
    g.c._gitlab_base_url = "https://gitlab.com"
    await g.run()
    assert len(g.world.times) > 5 and min(_gaps(g.world.times)) >= 1.4 - 1e-5
    assert g.c.run_state.rate_limited is False          # nothing here reads RateLimit-Remaining or sets the flag


async def test_every_call_has_a_60_second_budget() -> None:
    h = stored_world(250)
    h.world.delete(5)
    await h.run()
    assert len(h.timeouts) > 3 and set(h.timeouts) <= {60.0, dwi.DELETION_COUNT_TIMEOUT_S}


async def test_every_attempt_of_a_check_call_stops_at_the_deadline() -> None:
    """The runtime may add attempts to a call (a retry after a token refresh, the credential check). Each call runs
    under the check's policy, which gives those attempts the same budget and refuses them past the deadline."""
    h = stored_world(250)
    h.world.delete(5)
    await h.run()
    assert len(h.policies) > 3 and all(p is not None and p.timeout == 60.0 for p in h.policies)
    assert h.policies[-1].stop() is None
    h.clock.advance(dwi.DELETION_KIND_SECONDS + 1)
    assert h.policies[-1].stop() == "deadline"


async def test_no_call_starts_when_its_pace_slot_is_past_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Other checks of the same account took the next slots: the wait for this one would end past the run deadline."""
    h = stored_world(250)
    h.c._gitlab_base_url = "https://gitlab.com"
    start = h.clock.monotonic()
    monkeypatch.setattr(dwi, "_run_deadline", lambda c: start + 700)        # the check's own deadline: start + 100 s
    pacer = dwi._PACERS.setdefault(("https://gitlab.com", "7"), dwi._Pacer())
    pacer.next_at = start + 99.5
    await h.run()
    assert all(t < start + 100 for t in h.world.times), [t - start for t in h.world.times]


async def test_two_connectors_with_one_token_share_a_pace() -> None:
    clock = FakeClock()
    a, b = Harness(clock=clock), Harness(clock=clock)
    c = Harness(clock=clock, account="99")
    for h in (a, b, c):
        h.c._gitlab_base_url = "https://gitlab.com"
        h.world.add(1, 2, 3)
        h.sync_all()
    await a.run()
    await b.run()
    merged = sorted(a.world.times + b.world.times)
    assert min(_gaps(merged)) >= 1.4 - 1e-5              # one account, one pace
    t_c = clock.monotonic()
    await c.run()
    assert c.world.times[0] - t_c < 1.4                  # another account is not delayed by the first two


async def test_a_429_waits_its_retry_after_or_ends_the_check() -> None:
    h = stored_world(5)
    h.world.faults["work_item_rows"] = [fail(429, "slow down", retry_after=20)]
    await h.run()
    assert any(20 <= s <= 22 for s in h.clock.slept)
    assert h.world.n_calls("work_item_rows") == 2 and h.state()["bad"] == [] and h.state()["rfail"] == 0
    assert h.c.run_state.rate_limited is False and h.problems == []
    for retry_after in (61, None):
        g = stored_world(5)
        g.world.faults["work_item_rows"] = [fail(429, "slow down", retry_after=retry_after)]
        await g.run()
        assert g.world.n_calls("work_item_rows") == 1 and _waits(g) == []
        assert g.state()["bad"] == [] and g.state()["dcur"] == 0 and g.problems == []
    f = stored_world(5)                                  # the 4th 429 on one call ends it
    f.world.faults["work_item_rows"] = [fail(429, "x", retry_after=1)] * 4
    await f.run()
    assert f.world.n_calls("work_item_rows") == 4 and len(_waits(f)) == 3 and f.state()["bad"] == []
    late = stored_world(5)                               # a wait that would pass the deadline
    late.world.latency["work_item_rows"] = 430
    late.world.faults["work_item_rows"] = [fail(429, "x", retry_after=30)]
    await late.run()
    assert late.world.n_calls("work_item_rows") == 1 and _waits(late) == []


@pytest.mark.parametrize("reason", ["rate_limit", "retry_later", "deadline", "a_value_added_later"])
@pytest.mark.parametrize("after_calls", [0, 1, 2, 3, 4, 5])
async def test_any_stop_reason_or_refusal_ends_the_check_and_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, reason: str, after_calls: int,
) -> None:
    h = stored_world(5)
    h.world.delete(2)
    h.world.hide(4)
    seen = {"n": 0}

    def stop(c, res):  # noqa: ANN202
        seen["n"] += 1
        return reason if seen["n"] > after_calls * 2 else None   # asked before and after each call

    with monkeypatch.context() as m:
        m.setattr(dwi, "_rate_stop", stop)
        await h.run()
        state = h.state()
        assert not state or (state["bad"] == [] and state["retry"] == [] and state["rfail"] == 0)
        assert not state or {i for i, _ in state["confirm"]} <= {2, 4}           # only GitLab's real 404s wait
        assert h.problems == [] and h.c.run_state.rate_limited is False
        assert h.world.n_calls("list_issues") <= 2 + 0 * after_calls            # no REST fallback after a stopped batch
    for _ in range(3):                                                       # the interrupted step runs again
        h.clock.advance(3600)
        await h.run()
    assert sorted(h.store.removed) == [2, 4]


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("reason", ["rate_limit", "retry_later", "a_value_added_later"])
@pytest.mark.parametrize("method", ["work_item_rows", "get_issue", "work_item_page", "ingest", "fallback"])
async def test_a_refused_answer_is_not_a_gitlab_failure(monkeypatch: pytest.MonkeyPatch, method: str, reason: str, status: int) -> None:
    h = stored_world(6)
    h.world.delete(2)
    h.world.hide(5)
    h.store.rows.pop(6)                                  # visible, not stored: R must ingest it
    refusal = fail(status, "refused")
    if method == "ingest":
        h.world.fault_when.append(lambda n, kw: refusal if n == "list_issues" and kw.get("iids") and "created_after" in kw else None)
    elif method == "fallback":
        h.world.faults["work_item_rows"] = [fail(500)]
        h.world.fault_when.append(lambda n, kw: refusal if n == "list_issues" and kw.get("iids") and "created_after" not in kw else None)
    else:
        h.world.faults[method] = [refusal]
    with monkeypatch.context() as m:
        m.setattr(dwi, "_rate_stop", lambda c, res: reason if res is refusal else None)
        await h.run()
        state = h.state()
        assert state["bad"] == [] and state["retry"] == [] and state["rfail"] == 0 and h.problems == []
        if method != "fallback":
            assert h.world.n_calls("list_issues") <= 3
    h.world.faults.clear()
    h.world.fault_when.clear()
    for _ in range(3):
        h.clock.advance(3600)
        await h.run()
    assert sorted(h.store.removed) == [2, 5] and 6 in h.store.live()


async def test_with_the_budget_wired_a_429_is_the_budgets_and_ends_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    h = stored_world(5)
    h.c.rate = SimpleNamespace(stopped=None, deadline=None)
    h.world.faults["work_item_rows"] = [fail(429, "slow", retry_after=20)]
    await h.run()
    assert _waits(h) == [] and h.world.n_calls("work_item_rows") == 1
    assert h.state()["bad"] == [] and h.problems == []
    assert max(h.world.times) == h.world.times[-1] and h.world.n_calls("work_item_page") == 0
    h.c.rate = SimpleNamespace(stopped="retry_later", deadline=None)         # any stop value ends it at once
    n = len(h.world.calls)
    await h.run()
    assert len(h.world.calls) == n


async def test_an_unwired_504_is_a_gitlab_answer() -> None:
    h = stored_world(5)
    h.world.faults["work_item_rows"] = [fail(504, "gateway timeout")]
    await h.run()
    assert h.world.n_calls("list_issues") >= 2            # REST fallback: not a stop


async def test_the_check_fits_inside_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    h = stored_world(2000)
    h.world.latency["work_item_rows"] = 300                # a call that takes 5 minutes
    await h.run()
    assert h.world.n_calls("work_item_rows") <= 2         # no new call after its own 450 s budget
    assert h.clock.monotonic() - T0 / 1000 < 450 + 300 + 5
    g = stored_world(2000)
    g.world.latency["work_item_rows"] = 300
    start = g.clock.monotonic()
    monkeypatch.setattr(dwi, "_run_deadline", lambda c: start + 1000)
    await g.run()
    assert g.clock.monotonic() <= start + 1000            # ends inside the run's deadline
    assert g.world.n_calls("work_item_rows") <= 2
    s = stored_world(10)
    monkeypatch.setattr(dwi, "_run_deadline", lambda c: s.clock.monotonic() + 659)
    await s.run()
    assert s.world.calls == [] and s.sp.writes == 0       # below 660 s left: skipped, no problem
    assert s.problems == []


# --------------------------------------------------------------------------- scale and merging

async def test_the_state_is_written_every_25_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MIN", (60, 60))
    h = stored_world(3000)
    seen: list[int] = []
    inner = h.sp.update_sync_point

    async def spy(key, data):  # noqa: ANN202
        seen.append(json.loads(data["s"])["dcur"])
        return await inner(key, data)

    h.sp.update_sync_point = spy
    await h.run()
    assert 2500 in seen                 # mid-run writes: a crash repeats at most 25 steps


@pytest.mark.timeout(240)
async def test_the_count_boosts_at_most_to_a_hard_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    h = stored_world(5000)
    h.world.x_total_cap = 0
    spent_per_day: list[int] = []
    for _day in range(2):                             # the second day starts a fresh budget
        before = len(h.world.calls)
        for hour in range(24):
            h.world.count_extra = hour + _day * 24          # a count that never settles: suspect every run
            await h.run()
            h.clock.advance(3600)
        spent_per_day.append(len(h.world.calls) - before)
        assert h.state()["bused"] <= 1500
    assert all(n <= 24 * dwi.DELETION_CALLS_RUN + 1500 for n in spent_per_day)
    assert h.store.removed == []


async def test_gap_settles_only_from_a_count_read_after_a_completed_r_pass() -> None:
    h = stored_world(10)
    h.world.count_extra = 5
    await h.run()
    assert h.state()["gap"] == 0                           # the R pass had not completed when the D pass did
    h.clock.advance(3600)
    h.world.faults["count_work_items"] = [fail(503)] * 3
    h.world.x_total_cap = 0
    await h.run()
    assert h.state()["gap"] == 0                           # no count read in this run
    h.world.x_total_cap = 10_000
    h.clock.advance(3600)
    await h.run()
    assert h.state()["gap"] == 5 and h.state()["susp"] == 0


async def test_a_fresh_state_is_not_a_stalled_pass() -> None:
    h = stored_world(5)
    await h.run()
    assert h.problems == [] and h.state()["d_start"] == T0 and h.state()["r_start"] == T0


async def test_a_stalled_pass_is_reported_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:
        m.setattr(dwi, "DELETION_CALLS_RUN", 1)     # a budget so small no pass can finish
        for spacing_h in (1.0, 1 / 60):
            h = stored_world(300)
            raised_at: list[float] = []
            runs = int(100 / spacing_h)
            for i in range(runs):
                before = len(h.problems)
                await h.run()
                if len(h.problems) > before:
                    raised_at.append(i * spacing_h)
                h.clock.advance(spacing_h * 3600)
            d_raises = list(raised_at)
            assert len(h.problems) == 4                         # both directions, twice in 100 h
            assert min(d_raises) > 72
            assert 96 <= max(d_raises) < 100                    # again after 24 h, not in between
    h = stored_world(5)
    await h.run()
    assert h.problems == []                                  # a pass that completes raises nothing after it


# --------------------------------------------------------------------------- REST mode and the poison page

async def test_the_rest_fallback_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MIN", (5, 200))
    h = stored_world(50)
    h.world.add(80)                                        # visible, not stored
    h.edit_state(rfb=1)
    await h.run()
    st = h.state()
    assert st["rfb"] == 0 and st["rpasses"] == 1           # the pass completed and REST mode reset
    windows = [c for c in h.world.calls if c[0] == "list_issues" and c[1].get("iids") and len(c[1]["iids"]) == 100]
    assert 90 <= len(windows) <= 102                       # up to the highest stored iid + 10,000
    assert 80 in h.store.live()


def _poison_world(n: int, poison: int, mode: str, ties: bool = False) -> Harness:
    h = Harness()
    for i in range(1, n + 1):
        h.world.add(i, created=OLD + (0 if ties else i * 1000))
    h.world.add(*range(n + 1, n + 12), created=OLD + (0 if ties else n * 1000 + 5000))   # items shown later
    h.sync_all()
    for i in range(n + 1, n + 12):
        h.store.rows.pop(i, None)
    h.world.poison[poison] = mode
    return h


async def test_a_poison_graphql_page_is_stepped_over() -> None:
    h = _poison_world(300, 150, "node")
    seen = []
    for _ in range(5):
        before = len(h.world.calls)
        await h.run()
        seen.append(h.world.calls[before:])
        h.clock.advance(3600)
    st = h.state()
    assert st["rskips"] >= 1 and st["rafter"] == 0 and st["rpasses"] >= 1
    assert set(range(301, 312)) <= h.store.live()           # the items behind the poison node came back
    assert len([p for p in h.problems if "could not be read" in p]) == 1
    ladders = [calls for calls in seen if any(c[0] == "work_item_page" and c[1]["minimal"] for c in calls)]
    assert ladders
    for calls in ladders:
        probes = [c for c in calls if (c[0] == "work_item_page" and (c[1]["first"] < 100 or c[1]["minimal"]))
                  or (c[0] == "list_issues" and c[1].get("order_by") == "created_at")]
        assert len(probes) <= 22                               # the ladder is bounded


async def test_a_poison_field_is_read_with_fewer_fields_and_nothing_is_skipped() -> None:
    h = _poison_world(300, 150, "field")
    for _ in range(4):
        await h.run()
        h.clock.advance(3600)
    st = h.state()
    assert st["rskips"] == 0 and st["rpasses"] >= 1 and h.problems == []
    assert set(range(301, 312)) <= h.store.live()


async def test_a_poison_page_in_a_tie_group_goes_to_rest_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MIN", (5, 200))
    """Everything created in one second: the REST stretch cannot reach past the poison millisecond, so after two
    ladders without a resume point the rest of the pass runs on REST windows and still covers the group."""
    h = _poison_world(300, 50, "node", ties=True)
    saw_rest_mode = False
    for _ in range(8):
        await h.run()
        saw_rest_mode = saw_rest_mode or h.state()["rfb"] > 0
        h.clock.advance(3600)
    assert saw_rest_mode and h.state()["rpasses"] >= 1
    assert set(range(301, 312)) <= h.store.live()


async def test_a_poison_node_as_the_first_of_the_pass_is_stepped_over() -> None:
    h = _poison_world(120, 1, "node")
    for _ in range(5):
        await h.run()
        h.clock.advance(3600)
    assert h.state()["rpasses"] >= 1 and set(range(121, 132)) <= h.store.live()


async def test_a_failing_rest_stretch_twice_switches_to_rest_mode() -> None:
    h = _poison_world(300, 150, "node")
    h.world.fault_when.append(lambda n, kw: fail(500) if n == "list_issues" and kw.get("order_by") == "created_at" else None)
    for _ in range(8):
        await h.run()
        h.clock.advance(3600)
    assert h.state()["rpasses"] >= 1 and set(range(301, 312)) <= h.store.live()


async def test_graphql_that_never_answers_is_replaced_by_rest_after_two_runs() -> None:
    h = stored_world(30)
    h.world.delete(9)
    h.world.fault_when.append(lambda n, kw: fail(None, "GraphQL errors: off") if n in ("work_item_rows", "work_item_page") else None)
    for _ in range(4):
        await h.run()
        h.clock.advance(3600)
    assert h.state()["gqf"] >= 2 and h.store.removed == [9]
    before = h.world.n_calls("work_item_rows")
    await h.run()
    assert h.world.n_calls("work_item_rows") == before       # GraphQL no longer tried in this pass
    h.world.fault_when.clear()                               # GitLab's GraphQL is back: a later pass uses it again
    for _ in range(2):
        h.clock.advance(3600)
        await h.run()
    assert h.world.n_calls("work_item_rows") > before and h.state()["gqf"] == 0


# --------------------------------------------------------------------------- the stored index

def test_the_stored_index_is_compact() -> None:
    n = 200_000
    rows = ((i, f"0b9c1c8e-0000-4000-8000-{i:012d}", 1_700_000_000_000 + i, 1_700_000_000_000 + i, 0) for i in range(n))
    tracemalloc.start()
    index = dix.StoredIndex.build(rows, 1, 0)
    current, _peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(index) == n and current < 40 * 1024 * 1024


async def test_the_stored_index_lives_on_the_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    h = stored_world(2400)
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MIN", (1, 1))
    monkeypatch.setattr(dwi, "DELETION_WINDOWS_MAX", 1)
    reads = []
    for run in range(60):
        dcur_before = h.state().get("dcur", 0) if h.sp.docs else 0
        age = h.clock.now_ms() - (dix.book_of(h.c).items[(PROJECT, "issue")].built_at if dix.book_of(h.c).items else T0)
        before = h.store.reads
        await h.run()
        read = h.store.reads - before
        reads.append(read)
        assert read == (1 if (run == 0 or dcur_before == 0 or age > 36 * 3600 * 1000) else 0), (run, dcur_before, age)
        h.clock.advance(3600)
    assert sum(reads) >= 3                                   # at the start, at 36 h, at the start of the next pass
    h.sp.docs.clear()                                        # a fresh state reads again
    before = h.store.reads
    await h.run()
    assert h.store.reads == before + 1


async def test_a_read_error_at_a_pass_start_is_read_again() -> None:
    h = stored_world(5)
    await h.run()
    h.store.fail_reads = 1
    h.clock.advance(3600)
    await h.run()                                            # the refresh at the pass start failed: run skipped
    before = h.store.reads
    h.clock.advance(3600)
    await h.run()
    assert h.store.reads == before + 1


async def test_eight_concurrent_checks_read_the_index_once() -> None:
    h = stored_world(50)
    await asyncio.gather(*(h.run() for _ in range(8)))
    assert h.store.reads == 1


def test_the_row_cap_evicts_the_least_recently_used_index() -> None:
    book = dix._Book()
    first = dix.StoredIndex.build([(i, f"a{i}", 1, 1, 0) for i in range(80)], 1, 0)
    second = dix.StoredIndex.build([(i, f"b{i}", 1, 1, 0) for i in range(80)], 1, 0)
    third = dix.StoredIndex.build([(i, f"c{i}", 1, 1, 0) for i in range(80)], 1, 0)
    dix.remember(book, (1, "issue"), first, 200)
    dix.remember(book, (2, "issue"), second, 200)
    dix.touch(first)
    dix.remember(book, (3, "issue"), third, 200)
    assert set(book.items) == {(1, "issue"), (3, "issue")}


def test_the_registry_forgets_the_indexes_of_connectors_that_are_gone() -> None:
    for n in range(50):
        book = dix._Book()                                   # a connector built and dropped, as a reconnect does
        dix.remember(book, (n, "issue"), dix.StoredIndex.build([(1, "k", 1, 1, 0)], 1, 0), 200)
        del book
    assert len(dix._LRU) <= 1


async def test_a_stale_index_adds_calls_and_removes_no_visible_item() -> None:
    h = stored_world(10)
    await h.run()
    h.store.rows[3].update(isDeleted=True, deleteSource="USER")   # trashed elsewhere: the index still says live
    h.clock.advance(3600)
    await h.run()
    assert 3 not in h.store.removed and h.store.live() >= {1, 2, 4, 5}


async def test_a_state_that_is_too_large_does_not_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.gitlab.deletion_state import (
        DeletionStateStore,
        StateTooLarge,
    )

    async def too_large(self, loaded, s):  # noqa: ANN202
        raise StateTooLarge("big")

    monkeypatch.setattr(DeletionStateStore, "save", too_large)
    h = stored_world(5)
    h.world.delete(2)
    await h.run_confirmed()
    assert h.store.removed == []              # a first 404 that could not be stored never removes


async def test_a_check_that_raises_is_a_sync_problem_and_does_not_stop_the_others() -> None:
    h = stored_world(3)
    boom = SimpleNamespace(kind=dwi.ISSUES, reconcile=None)

    async def bad(project_id, **kw):  # noqa: ANN202
        raise RuntimeError("bug")

    boom.reconcile = bad
    checks = dwi.DeletionChecks(h.c)
    ran = []

    async def good(project_id, **kw):  # noqa: ANN202
        ran.append(project_id)

    checks.schedule(boom, 42)
    checks.schedule(SimpleNamespace(kind=dwi.MERGE_REQUESTS, reconcile=good), 42)
    await checks.run(42)
    assert ran == [42] and any("deletion check failed" in p for p in h.problems)
    from app.connectors.core.base.connector.failure_notices import (
        ReconnectRequiredError,
    )

    async def reconnect(project_id, **kw):  # noqa: ANN202
        raise ReconnectRequiredError("x")

    checks.schedule(SimpleNamespace(kind=dwi.ISSUES, reconcile=reconnect), 7)
    with pytest.raises(ReconnectRequiredError):
        await checks.run(7)


def test_a_state_value_is_the_default_when_its_type_is_wrong() -> None:
    from app.connectors.sources.gitlab.deletion_state import decode_state

    doc = {"v": 2, "rev": 1, "s": json.dumps({"v2_at": T0, "dcur": "x", "retry": "ab", "bad": [["a"]], "rss": 1})}
    loaded = decode_state(doc, T0)
    assert loaded.s["dcur"] == 0 and loaded.s["retry"] == [] and loaded.s["bad"] == [] and loaded.s["rss"] is False


# --------------------------------------------------------------------------- deadlines, stops and the boost against a calm world

@pytest.mark.parametrize(("latency", "budget"), [(250, 1000), (100, 800)])
@pytest.mark.parametrize("boosted", [False, True], ids=["plain", "boosted"])
async def test_no_call_starts_inside_the_600s_reserve(monkeypatch: pytest.MonkeyPatch, boosted: bool, latency: int, budget: int) -> None:
    """With a run deadline no call starts after the deadline minus 600 s, so a 5-minute call still ends
    300 s before it; a boosted kind's extra 150 s never eats into the reserve."""
    h = stored_world(2000)
    if boosted:
        h.edit_state(susp=2, gap=0)
        h.world.count_extra = 5            # the count differs again: the third suspect run boosts
    h.world.latency["work_item_rows"] = latency
    start = h.clock.monotonic()
    monkeypatch.setattr(dwi, "_run_deadline", lambda c: start + budget)
    await h.run()
    late = [t - start for t in h.world.times if t > start + budget - 600]
    assert late == [], f"calls started inside the reserve, at +{late} s (run deadline at +{budget} s)"


async def test_a_boosted_kind_gets_150_more_seconds() -> None:
    """Without a run deadline a boosted kind runs 450 + 150 s, an unboosted one 450 s."""
    ends = {}
    for boosted in (False, True):
        h = stored_world(5000)
        if boosted:
            h.edit_state(susp=2, gap=0)
            h.world.count_extra = 5
        h.world.latency["work_item_rows"] = 20
        start = h.clock.monotonic()
        await h.run()
        ends[boosted] = max(h.world.times) - start
    assert 430 <= ends[False] < 450 and 580 <= ends[True] < 600


@pytest.mark.parametrize("cause", ["rate_limit", "retry_later", "deadline", "something_new"])
@pytest.mark.parametrize("seed", range(7000, 7010))
async def test_a_stop_at_any_call_counts_nothing_and_removes_nothing_live(seed: int, cause: str) -> None:
    """Random worlds: a stop at any call (1-40) makes no later call, removes nothing live, counts no failure,
    and every deletion is still found afterwards. Only GitLab's own 404s wait in ``confirm``."""
    rnd = random.Random(seed * 31 + len(cause))
    h = Harness()
    n = rnd.randrange(60, 450)
    h.world.add(*range(1, n + 1))
    h.sync_all()
    for iid in rnd.sample(range(n + 1, n + 30), rnd.randrange(0, 10)):    # visible, not stored: R brings them in
        h.world.add(iid)
    gone = rnd.sample(range(1, n + 1), rnd.randrange(1, 8))
    h.world.delete(*gone)
    h.c.rate = SimpleNamespace(stopped=None, deadline=None)
    k = rnd.randrange(1, 40)
    seen = {"n": 0, "after": 0}

    def refuse(name: str, kw: dict) -> object:
        seen["n"] += 1
        if h.c.rate.stopped:
            seen["after"] += 1
        if seen["n"] == k:
            h.c.rate.stopped = cause
            return fail(429, "refused: no request was made")
        return None

    h.world.fault_when.append(refuse)
    await h.run()
    s = h.state()
    assert seen["after"] == 0, "a call was made after the stop"
    assert h.store.removed == [] and {i for i, _ in s["confirm"]} <= set(gone)
    assert s["retry"] == [] and s["bad"] == [] and s["rfail"] == 0, s
    assert h.problems == [] and h.c.run_state.rate_limited is False
    h.world.fault_when.clear()
    h.c.rate.stopped = None
    for _ in range(6):
        await h.run()
        h.clock.advance(3600)
    assert set(h.store.removed) == set(gone)
    assert {i for i, it in h.world.items.items() if it.visible} <= h.store.live()


async def test_unreached_entries_stay_queued_after_a_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop during step 4 keeps every entry it did not reach, with its first-404 time."""
    h = stored_world(20)
    h.world.delete(*range(1, 11))
    h.edit_state(confirm=[[i, T0 - DAY] for i in range(1, 6)], retry=list(range(6, 11)))
    calls = {"n": 0}

    def stop(c, res):  # noqa: ANN202
        if res is not None:
            calls["n"] += 1
        return "rate_limit" if calls["n"] >= 3 else None

    monkeypatch.setattr(dwi, "_rate_stop", stop)
    await h.run()
    s = h.state()
    assert h.store.removed == [1]                  # the count call, the lookup that removes 1, then the stop after 2's
    assert s["confirm"] == [[i, T0 - DAY] for i in range(2, 6)] and s["retry"] == list(range(6, 11))


@pytest.mark.parametrize("offset_ms", [1, 300, 999])
async def test_subsecond_created_bounds_never_remove_an_item_in_range(offset_ms: int) -> None:
    h = Harness()
    sec = OLD + 5 * DAY
    h.world.add(1, created=sec + offset_ms)            # truly at the bound's second, after the bound
    h.world.add(2, created=sec + 999)                   # truly in range for every bound below
    h.world.add(3, created=sec - 1)                     # truly before every lower bound: out
    h.world.add(4, created=sec + 2000 + offset_ms)      # truly at the upper bound's second, on it
    h.sync_all()
    lo, hi = sec + offset_ms - 1 if offset_ms > 1 else sec + 1, sec + 2000 + offset_ms
    for _ in range(3):
        await h.run(created=(dt(lo), dt(hi)))
        h.clock.advance(3600)
    assert h.store.removed == [3]


@pytest.mark.parametrize(("true_ms", "lo", "hi", "inside"), [
    (999, 999, -1, True),          # the last millisecond of the second, bound on it: inclusive
    (0, -1, 0, True),              # created exactly on the upper bound: inclusive (GitLab's created_before is <=)
    (999, -1, 0, False),           # stored as ...000 but truly after the upper bound: may stay (never removes a live one)
    (0, 1000, -1, False),          # truly before the next second's bound: out
    (500, 400, 600, True),
])
async def test_created_bounds_at_the_edges_of_a_second(true_ms: int, lo: int, hi: int, inside: bool) -> None:
    sec = OLD + 7 * DAY
    h = Harness()
    h.world.add(1, created=sec + true_ms)
    h.sync_all()
    for _ in range(3):
        await h.run(created=(dt(sec + lo) if lo >= 0 else None, dt(sec + hi) if hi >= 0 else None))
        h.clock.advance(3600)
    if inside:
        assert h.store.removed == [], "an item inside the range was removed"
    elif lo >= 1000:
        assert h.store.removed == [1]


@pytest.mark.parametrize("change", ["other_iid", "no_url", "bad_url", "trashed_by_user", "gone"])
async def test_removal_rereads_the_row_and_leaves_it_when_it_changed(change: str) -> None:
    h = stored_world(10)
    h.world.delete(4)
    await h.run_confirmed()                             # builds the index and removes 4
    assert h.store.removed == [4]
    h.clock.advance(3600)
    h.world.delete(6)
    await h.run()                                       # 6's first 404
    row = h.store.rows[6]
    if change == "other_iid":
        row["webUrl"] = "https://gitlab.com/acme/web/-/issues/7"
    elif change == "no_url":
        row["webUrl"] = None
    elif change == "bad_url":
        row["webUrl"] = "https://gitlab.com/acme/web/-/wikis/home"
    elif change == "trashed_by_user":
        row.update(isDeleted=True, deleteSource="USER")
    else:
        del h.store.rows[6]
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert h.store.removed == [4] and h.problems == []


@pytest.mark.parametrize("source", ["USER", "CONNECTOR"])
async def test_a_row_trashed_while_its_lookup_is_in_flight_is_left(source: str) -> None:
    """The index says live; during the lookup someone (a person, or another sync) trashes the row. The removal re-reads
    it, leaves it and does not count it."""
    h = stored_world(10)
    h.world.delete(6)

    def trash_on_lookup(name: str, kw: dict) -> object:
        if name == "get_issue" and kw.get("iid") == 6 and h.state().get("confirm"):
            h.store.rows[6].update(isDeleted=True, deleteSource=source)
        return None

    h.world.fault_when.append(trash_on_lookup)
    await h.run_confirmed()
    assert h.store.removed == [] and h.store.rows[6]["deleteSource"] == source
    # The cached index takes the trash's source: an item a sync trashed comes back when GitLab shows it again, a person's
    # stays, also before the index is next read in full.
    flag = dix.book_of(h.c).items[(PROJECT, "issue")].row(6)[3]
    assert flag == (dix.TRASHED_BY_USER if source == "USER" else dix.TRASHED_BY_CONNECTOR)


async def test_a_failed_row_read_at_removal_removes_nothing_and_is_reported() -> None:
    h = stored_world(10)
    h.world.delete(6)
    await h.run()                                       # the first 404

    async def boom(key, *, raise_on_error=False):  # noqa: ANN202
        raise RuntimeError("graph unavailable")

    h.get_record_by_key = boom
    h.clock.advance(dwi.DELETION_LAG_S)
    checks = dwi.DeletionChecks(h.c)
    checks.schedule(h.items, PROJECT, created_after=None, created_before=None, ingest=h.ingest)
    await checks.run(PROJECT)
    assert h.store.removed == [] and any("deletion check failed" in p for p in h.problems)


async def test_the_watchdog_is_quiet_after_deploy_and_raises_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    h = stored_world(300)
    h.edit_state(d_start=0, r_start=0)                  # a state an older build of this format left
    monkeypatch.setattr(dwi, "DELETION_CALLS_RUN", 1)
    raised: list[int] = []
    for i in range(24 * 6):
        before = len(h.problems)
        await h.run()
        if len(h.problems) > before:
            raised.append(i)
        h.clock.advance(3600)
    assert raised and min(raised) > 72
    assert all(b - a >= 24 for a, b in zip(raised, raised[1:], strict=False) if b != a), raised


@pytest.mark.timeout(240)
async def test_the_boost_spends_at_most_its_daily_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Against the same world without a boost, a count that never settles costs at most the day's
    allowance more per day, and the counted extra calls never pass it (the run that reaches it stops there)."""
    monkeypatch.setattr(dwi, "DELETION_BOOST_DAY", 300)
    monkeypatch.setattr(dwi, "DELETION_BOOST_RUN", 120)

    def world(account: str) -> Harness:
        h = Harness(account=account)                    # own pace: two fake clocks must not share a pacer
        h.world.add(*range(1, 5001))
        h.sync_all()
        h.world.x_total_cap = 0
        return h

    calm, flapping = world("calm"), world("flap")
    extra = []
    for day in range(3):
        spent = []
        for h, flap in ((calm, False), (flapping, True)):
            before = len(h.world.calls)
            for hour in range(24):
                h.world.count_extra = (hour + day * 24) if flap else 0
                await h.run()
                assert h.state()["bused"] <= 300
                h.clock.advance(3600)
            spent.append(len(h.world.calls) - before)
        extra.append(spent[1] - spent[0])
    assert all(e <= 300 + 20 for e in extra), extra     # 20: one run's calls, as the two worlds end passes at other hours
    assert flapping.state()["bused"] > 0 and flapping.store.removed == []


async def test_a_boosted_run_stops_where_the_days_allowance_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count is suspect and only 5 calls of the day's allowance are left, while 300 deletions wait for lookups:
    the run stops at the allowance, so the counted extra never passes it."""
    monkeypatch.setattr(dwi, "DELETION_BOOST_DAY", 40)
    h = stored_world(3000)
    h.world.x_total_cap = 0
    for hour in range(3):
        h.world.count_extra = hour + 1                  # a count that never settles: suspect
        await h.run()
        h.clock.advance(3600)
    h.edit_state(bused=35, bday=h.clock.now_ms())
    h.world.delete(*range(1, 3001, 10))
    h.world.count_extra = 50
    await h.run()
    assert 35 < h.state()["bused"] <= 40


# --------------------------------------------------------------------------- rules no other test pins

async def test_an_item_seen_again_starts_a_new_wait_for_its_next_404() -> None:
    """A first 404, then a read shows the item, then a lagging read misses it again more than 15 minutes after the
    first 404: that miss is a new first one, so the item stays until 15 minutes after it."""
    h = stored_world(5)
    h.world.hide(2)
    await h.run()
    assert [i for i, _ in h.state()["confirm"]] == [2]
    h.clock.advance(300)
    h.world.show(2)
    await h.run()
    assert h.state()["confirm"] == []
    h.clock.advance(dwi.DELETION_LAG_S)
    h.world.hide(2)
    await h.run()
    assert h.store.removed == [] and [i for i, _ in h.state()["confirm"]] == [2]
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert h.store.removed == [2]


async def test_a_second_lookup_that_finds_the_item_drops_its_first_404() -> None:
    """The second lookup finds the item while the run's other reads fail: the first 404 is dropped, so a later miss
    starts a new wait instead of removing at once."""
    h = stored_world(5)
    h.world.hide(2)
    await h.run()
    assert [i for i, _ in h.state()["confirm"]] == [2]
    h.clock.advance(dwi.DELETION_LAG_S)
    h.world.show(2)
    h.world.fault_when.append(lambda name, kw: fail(503) if name in ("work_item_rows", "work_item_page", "list_issues")
                              else None)        # only step 4's lookup reads the item in this run
    await h.run()
    assert h.world.n_calls("get_issue") == 2 and h.state()["confirm"] == []
    h.world.fault_when.clear()
    h.clock.advance(3600)
    h.world.hide(2)
    await h.run()
    assert h.store.removed == [] and [i for i, _ in h.state()["confirm"]] == [2]


async def test_a_retry_entry_beside_a_waiting_first_404_is_not_looked_up_again() -> None:
    """A merge of two runs left the item in both lists: a first 404 and a failed lookup. The retry entry is not
    looked up again, so the first 404 keeps its time and the item goes 15 minutes after it."""
    h = stored_world(5)
    h.world.delete(2)
    await h.run()                                       # the D batch's lookup gets the first 404
    h.edit_state(retry=[2])
    s = h.state()
    assert s["retry"] == [2] and [i for i, _ in s["confirm"]] == [2]
    gets = h.world.n_calls("get_issue")
    h.clock.advance(300)
    await h.run()
    assert h.world.n_calls("get_issue") == gets and h.store.removed == []
    h.clock.advance(dwi.DELETION_LAG_S - 300)
    await h.run()
    assert h.store.removed == [2]


async def test_a_project_gone_before_the_second_lookup_removes_nothing() -> None:
    """An item waits for its second 404 when the whole project becomes unreadable: GitLab's "404 Project Not Found"
    is not the item's 404, so nothing is removed."""
    h = stored_world(5)
    h.world.delete(2)
    await h.run()
    assert [i for i, _ in h.state()["confirm"]] == [2]
    h.clock.advance(dwi.DELETION_LAG_S)
    h.world.project_gone = True
    await h.run()
    assert h.store.removed == [] and [i for i, _ in h.state()["confirm"]] == [2]


# --------------------------------------------------------------------------- the poison node and its stretch

async def test_a_short_stretch_ending_on_the_poison_millisecond_still_resumes_after_it() -> None:
    """The poison node is among the last items, all created in one millisecond: the REST stretch is short and reaches
    the end, so the scan resumes after the node and never needs REST mode."""
    h = _poison_world(120, 131, "node")                  # 121-131 share one millisecond, unstored; 131 can't be read
    for _ in range(5):
        await h.run()
        assert h.state()["rfb"] == 0
        h.clock.advance(3600)
    assert h.state()["rskips"] >= 1 and set(range(121, 132)) <= h.store.live()


async def test_after_a_skip_the_rest_of_the_poison_second_is_taken() -> None:
    """GraphQL times are whole seconds and REST times are not: the resume point is kept in whole seconds, so items
    created later in the poison node's second, past the REST stretch, are not mistaken for ones already taken."""
    h = Harness()
    sec = OLD + 9 * DAY
    for i in range(1, 51):
        h.world.add(i, created=OLD + i * 1000)
    h.world.add(51, created=sec + 100)                  # the poison node
    later = range(52, 202)                              # same second, later milliseconds, unstored: more than a stretch
    for i in later:
        h.world.add(i, created=sec + 100 + (i - 51) * 5)
    h.sync_all()
    for i in later:
        h.store.rows.pop(i)
    h.world.poison[51] = "node"
    for _ in range(6):
        await h.run()
        h.clock.advance(3600)
    assert set(later) <= h.store.live() and h.state()["rfb"] == 0


async def test_rest_window_rows_are_whole_seconds_like_graphql_rows() -> None:
    """The rows hook gets REST rows in whole seconds, as GraphQL gives them."""
    h = Harness()
    for i in range(1, 6):
        h.world.add(i, created=OLD + i * 1000 + 437, updated=OLD + i * 1000 + 811)
    h.sync_all()
    h.edit_state(rfb=1)
    await h.run()
    rest = [r for _kind, rows in h.rows_seen for r in rows]
    assert rest and all(r.created_ms % 1000 == 0 and r.updated_ms % 1000 == 0 for r in rest)


# --------------------------------------------------------------------------- lookup times, the pending cap, sightings and the reports

async def test_a_first_404_is_stamped_at_its_lookup_not_at_the_run_start() -> None:
    """An item reached 7 minutes into the run carries the time of its own GET, so the second lookup is at least
    15 minutes after the first one, not after the run's start."""
    h = stored_world(2000)
    h.world.latency["work_item_rows"] = 25.0
    h.world.delete(1650)
    start = h.clock.now_ms()
    await h.run()
    [[iid, at]] = h.state()["confirm"]
    assert iid == 1650 and at - start >= 400_000
    h.clock.t = (start + 15 * 60_000) / 1000             # 15 minutes after the run's start, < 15 after the GET
    await h.run()
    assert h.store.removed == [] and [e[0] for e in h.state()["confirm"]] == [1650]
    h.clock.t = (at + 15 * 60_000) / 1000
    await h.run()
    assert h.store.removed == [1650]


def _not_found_one_by_one(n: int, count: str) -> Harness:
    """Every item of a readable project answers 404 one by one and no batch or page shows it; ``count`` is what
    GitLab's count says: ``"absent"`` (no X-Total, the GraphQL count fails) or ``"nonzero"``."""
    h = stored_world(n)
    for item in h.world.items.values():
        item.hidden = True
    if count == "absent":
        h.world.x_total_cap = -1
        h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    else:
        h.world.count_override = n
    return h


def _reported(h: Harness) -> list[str]:
    return [p for p in h.problems if "answer 'not found' one by one" in p and f"project {PROJECT}" in p]


@pytest.mark.parametrize("count", ["absent", "nonzero"])
async def test_a_run_that_fills_the_pending_list_finding_nothing_is_reported(count: str) -> None:
    """A run whose lookups all 404 and fill the pending list raises one sync problem naming the project."""
    h = _not_found_one_by_one(300, count)
    await h.run()
    assert len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX
    assert len(_reported(h)) == 1


async def test_a_pending_list_filled_while_a_lookup_found_its_item_is_not_reported() -> None:
    """A lookup GitLab answered means the per-item answers are not all 'not found': no problem (a full list alone is a
    big deletion)."""
    h = stored_world(300)
    h.world.delete(*range(1, 152))                        # no batch shows 1-151 ...
    h.world.fault_when.append(lambda name, kw: ok(SimpleNamespace(iid=1)) if name == "get_issue" and kw["iid"] == 1 else None)
    await h.run()                                         # ... but the lookup of 1 answers
    assert len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX and _reported(h) == []
    h2 = stored_world(300)
    h2.world.delete(*range(1, 51))                        # 50 first 404s: the list is not full
    await h2.run()
    assert _reported(h2) == []
    h3 = stored_world(300)                                # the answered lookup is a retried one
    h3.world.items[1].hidden = True
    fault = lambda name, kw: fail(500) if name == "get_issue" and kw["iid"] == 1 else None  # noqa: E731
    h3.world.fault_when.append(fault)
    await h3.run()
    assert h3.state()["retry"] == [1]
    h3.world.items[1].hidden = False
    h3.world.fault_when.remove(fault)
    h3.world.delete(*range(2, 152))
    h3.clock.advance(3600)
    await h3.run()
    assert len(h3.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX and h3.state()["retry"] == [] and _reported(h3) == []


@pytest.mark.parametrize("fault", ["one_hour", "permanent"])
@pytest.mark.parametrize("count", ["absent", "nonzero"])
async def test_a_per_item_404_fault_still_removes_at_most_100_a_run_but_is_reported(count: str, fault: str) -> None:
    """A per-item fault, for an hour or for good: removals still happen, at most 100 a run and never sooner than 15
    minutes after an item's first 404, and every run that filled the list told the admin."""
    h = _not_found_one_by_one(1000, count)
    fault_end = h.clock.t + 3600 if fault == "one_hour" else float("inf")
    per_run: list[int] = []
    filled = 0
    for _ in range(12):                                   # every 15 minutes for 3 hours
        if h.clock.t >= fault_end:
            for item in h.world.items.values():
                item.hidden = False
        start, before, pending = h.clock.t, len(h.store.removed), {e[0] for e in h.state().get("confirm", [])}
        await h.run()
        per_run.append(len(h.store.removed) - before)
        new = {e[0] for e in h.state()["confirm"]} - pending
        filled += len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX and bool(new)
        h.clock.t = start + 15 * 60
    assert max(per_run) <= dwi.DELETION_CONFIRM_MAX and per_run[0] == per_run[1] == 0
    assert sum(per_run) > 0 and len(_reported(h)) == filled >= 1
    if fault == "one_hour":
        assert sum(per_run) <= dwi.DELETION_CONFIRM_MAX and all(n == 0 for n in per_run[5:])


async def test_an_explicit_count_of_0_for_stored_items_removes_nothing_and_is_reported() -> None:
    """GitLab's count reads 0 while PipesHub holds live items: the run removes nothing (old first 404s and the
    Created filter included), makes no lookup, keeps its pending list, and raises a problem."""
    h = _not_found_one_by_one(300, "nonzero")
    await h.run()
    pending = h.state()["confirm"]
    assert len(pending) == dwi.DELETION_CONFIRM_MAX
    h.world.count_override = 0
    h.clock.advance(3600)
    gets = h.world.n_calls("get_issue")
    await h.run()
    assert h.store.removed == [] and h.world.n_calls("get_issue") == gets and h.state()["confirm"] == pending
    assert [p for p in h.problems if "lists no issues" in p and f"project {PROJECT}" in p]
    h.world.count_override = None                         # X-Total itself reads 0 (nothing visible)
    await h.run()
    assert h.store.removed == [] and len([p for p in h.problems if "lists no issues" in p]) == 2
    h.world.x_total_cap = -1                              # an absent count inside the hold keeps it
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    await h.run()
    assert h.store.removed == [] and h.world.n_calls("get_issue") == gets and h.state()["confirm"] == pending
    assert len([p for p in h.problems if "lists no issues" in p]) == 3


async def test_an_absent_count_with_no_hold_running_removes_at_once() -> None:
    """With no zero-count clock running, an absent count is not 0: the pending first 404s are removed by their second."""
    h = _not_found_one_by_one(300, "nonzero")
    await h.run()
    h.world.count_override = None
    h.world.x_total_cap = -1
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    h.clock.advance(3600)
    await h.run()
    assert h.state()["z0"] == 0 and len(h.store.removed) == dwi.DELETION_CONFIRM_MAX


async def test_an_explicit_count_of_0_holds_the_created_filter_too() -> None:
    h = Harness()
    for i in range(1, 11):
        h.world.add(i, created=OLD + i * DAY, hidden=True)
    h.sync_all()
    for item in h.world.items.values():                 # stored while visible, now listed by nobody
        item.hidden = True
    h.store.rows.clear()
    for i in range(1, 11):
        h.store.put(i, OLD + i * DAY, OLD)
    lo = dt(OLD + 4 * DAY)
    await h.run(created=(lo, None))
    await h.run(created=(lo, None))
    assert h.store.removed == [] and [p for p in h.problems if "lists no issues" in p]


async def test_the_release_is_reported_when_the_first_run_past_24_hours_is_cut_short() -> None:
    """The first run past 24 hours stops at its count call (a 429 with no Retry-After): the next run still says once
    that the items are now removed."""
    h = _zero_world(30)
    zero_at = h.clock.now_ms()
    await h.run()
    h.clock.t = (zero_at + DAY + 60_000) / 1000
    h.world.faults["list_issues"] = [fail(429, "slow down")]
    await h.run()
    assert _released(h) == []
    for _ in range(2):
        h.clock.advance(3600)
        await h.run()
    assert len(_released(h)) == 1


async def test_slow_failing_lookups_do_not_hold_the_sweep_inside_one_batch() -> None:
    """100 items GitLab does not show answer each lookup with a 500 after 10 s, so the deadline cuts every run inside
    their batch. Each run goes on where the last one stopped, and a deleted item past them gets its first 404."""
    h = stored_world(300)
    h.world.delete(*range(1, 101), 250)

    def slow_500(name: str, kw: dict) -> object:
        if name == "get_issue" and kw["iid"] <= 100:
            h.clock.t += 10
            return fail(500)
        return None

    h.world.fault_when.append(slow_500)
    for _ in range(8):
        await h.run()
        h.clock.advance(3600)
        if 250 in [i for i, _ in h.state()["confirm"]] or 250 in h.store.removed:
            break
    assert 250 in [i for i, _ in h.state()["confirm"]] or h.store.removed == [250]
    assert not set(h.store.removed) & set(range(1, 101))


async def test_the_retry_queue_never_grows_past_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A batch holds 100 items whose lookups fail and the queue's bound is 50: the queue stops at its bound, the
    cursor stays after the last item looked up, and a merge of two runs' queues keeps the bound too."""
    h = stored_world(400)
    h.world.delete(*range(1, 101))
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "get_issue" else None)
    with monkeypatch.context() as m:
        m.setattr(dwi, "DELETION_RETRY_MAX", 50)
        await h.run()
    assert len(h.state()["retry"]) == 50 and h.state()["dcur"] == 50
    s = default_state()
    merged = merge_states({**s, "retry": list(range(200))}, {**s, "retry": list(range(200, 400))}, s)
    assert len(merged["retry"]) == dwi.DELETION_RETRY_MAX


def _held(h: Harness) -> list[str]:
    return [p for p in h.problems if "lists no issues" in p and f"project {PROJECT}" in p]


def _released(h: Harness) -> list[str]:
    return [p for p in h.problems if "has listed no issues" in p and "for 24 hours" in p and f"project {PROJECT}" in p]


def _zero_world(n: int = 300) -> Harness:
    """Every stored item is deleted on GitLab: its count (X-Total and GraphQL) reads 0 and every lookup 404s."""
    h = stored_world(n)
    for item in h.world.items.values():
        item.hidden = True
    return h


async def test_a_count_of_0_holds_until_23h59_then_the_per_item_rule_removes() -> None:
    """The count reads 0 for stored items: hourly runs remove nothing and make no lookup up to 23h59 after the
    first zero, each raising the problem. The first run past 24 hours looks the items up (no removal yet: one 404 each)
    and says once that they are now removed; the run 15 minutes later removes them by the second 404."""
    h = _zero_world()
    zero_at = h.clock.now_ms()
    await h.run()
    assert h.state()["z0"] == zero_at
    for _ in range(23):
        h.clock.advance(3600)
        await h.run()
    h.clock.t = (zero_at + DAY - 60_000) / 1000           # 23h59
    await h.run()
    assert h.store.removed == [] and h.world.n_calls("get_issue") == 0
    assert len(_held(h)) == 25 and _released(h) == [] and h.state()["z0"] == zero_at
    h.clock.t = (zero_at + DAY) / 1000                    # 24h: the per-item rule runs again
    await h.run()
    assert h.store.removed == [] and len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX
    assert len(_held(h)) == 25 and len(_released(h)) == 1
    h.clock.advance(dwi.DELETION_LAG_S)
    await h.run()
    assert len(h.store.removed) == dwi.DELETION_CONFIRM_MAX and len(_released(h)) == 1   # reported once
    for _ in range(4):
        h.clock.advance(dwi.DELETION_LAG_S)
        await h.run()
    assert len(h.store.removed) == 300 and len(_released(h)) == 1 and len(_held(h)) == 25


async def test_a_non_zero_count_resets_the_24_hour_clock() -> None:
    h = _zero_world()
    await h.run()
    h.clock.advance(23 * 3600)
    h.world.count_override = 300                          # one run where GitLab counts them again
    await h.run()
    assert h.state()["z0"] == 0
    h.world.count_override = None                         # back to 0: a new 24 hours from here
    h.clock.advance(3600)
    rezero = h.clock.now_ms()
    await h.run()
    removed_by_now = list(h.store.removed)
    h.clock.t = (rezero + DAY - 60_000) / 1000            # 25h59 after the first zero, 23h59 after the second
    await h.run()
    assert h.store.removed == removed_by_now and h.state()["z0"] == rezero and _released(h) == []
    h.clock.t = (rezero + DAY) / 1000
    await h.run()
    assert len(_released(h)) == 1


async def test_a_missing_count_neither_starts_nor_resets_the_clock() -> None:
    """No X-Total and the GraphQL count fails: never read as 0. It starts no clock (30 hours of it, then a 0 still
    holds) and, inside a hold, does not reset the clock."""
    h = _zero_world()
    h.world.x_total_cap = -1
    absent = lambda name, kw: fail(500) if name == "count_work_items" else None  # noqa: E731
    h.world.fault_when.append(absent)
    for hours in (0.25, 30):
        await h.run()
        assert h.state()["z0"] == 0
        h.clock.advance(hours * 3600)
    removed = len(h.store.removed)
    assert removed > 0 and _held(h) == []                 # the per-item rule ran: an absent count is not 0
    h.world.x_total_cap = 10_000
    h.world.fault_when.remove(absent)
    zero_at = h.clock.now_ms()
    await h.run()
    assert len(h.store.removed) == removed and len(_held(h)) == 1 and h.state()["z0"] == zero_at
    h.world.x_total_cap = -1                              # absent again mid-hold: the clock and the hold stay
    h.world.fault_when.append(absent)
    h.clock.advance(3600)
    gets = h.world.n_calls("get_issue")
    await h.run()
    assert h.state()["z0"] == zero_at and len(h.store.removed) == removed and len(_held(h)) == 2
    assert h.world.n_calls("get_issue") == gets


async def test_an_absent_count_past_24_hours_releases_and_reports_once() -> None:
    """The count read 0, then is absent from 24 hours on: the absent run is the release and says so, once."""
    h = _zero_world()
    zero_at = h.clock.now_ms()
    await h.run()
    h.world.x_total_cap = -1
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    h.clock.t = (zero_at + DAY + 300_000) / 1000
    await h.run()
    assert h.store.removed == [] and len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX and len(_released(h)) == 1
    h.world.x_total_cap = 10_000
    h.world.fault_when.clear()
    for _ in range(4):
        h.clock.advance(dwi.DELETION_LAG_S)
        await h.run()
    assert len(h.store.removed) == 300 and len(_released(h)) == 1 and len(_held(h)) == 1


async def test_a_run_with_a_modified_bound_keeps_the_hold() -> None:
    """A Modified bound turns the count off, so the run is decided by the running clock: inside 24 hours it holds."""
    h = _zero_world()
    await h.run()
    h.clock.advance(3600)
    await h.run(modified=(dt(OLD - DAY), None))
    assert h.store.removed == [] and h.world.n_calls("get_issue") == 0 and len(_held(h)) == 2


async def test_a_modified_bound_run_past_24_hours_releases_and_reports_once() -> None:
    """Only runs with a Modified bound after the count read 0: the first one past 24 hours is the release and says so,
    once, and the per-item rule then removes every item by its second 404."""
    h = _zero_world()
    zero_at = h.clock.now_ms()
    await h.run()
    modified = (dt(OLD - DAY), None)
    h.clock.t = (zero_at + DAY + 300_000) / 1000
    await h.run(modified=modified)
    assert h.store.removed == [] and len(h.state()["confirm"]) == dwi.DELETION_CONFIRM_MAX and len(_released(h)) == 1
    for _ in range(4):
        h.clock.advance(dwi.DELETION_LAG_S)
        await h.run(modified=modified)
    assert len(h.store.removed) == 300 and len(_released(h)) == 1 and len(_held(h)) == 1


@pytest.mark.parametrize("case", ["modified bound", "count reads again", "count still 0", "count missing"])
async def test_a_listing_that_shows_stored_items_ends_the_hold(case: str) -> None:
    """The count read 0 once (a short access loss, say), then the sync's listing shows the stored items again. That
    run ends the hold, with or without a Modified bound and whatever the count reads (or if it cannot be read): no
    later run says GitLab lists no issues, and hour 24 does not say they are now removed."""
    h = _zero_world(30)
    await h.run()
    if case != "count still 0":
        for item in h.world.items.values():
            item.hidden = False
    if case == "count missing":
        h.world.x_total_cap = -1
        h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    modified = (dt(OLD - DAY), None) if case == "modified bound" else (None, None)
    h.clock.advance(3600)
    await h.run(modified=modified, listed=list(h.world.items))
    assert h.state()["z0"] == 0 and len(_held(h)) == 1
    for _ in range(30):
        h.clock.advance(3600)
        await h.run(modified=modified, listed=list(h.world.items))
    assert h.state()["z0"] == 0 and len(_held(h)) == 1 and _released(h) == [] and h.store.removed == []


async def test_a_missing_count_holds_nothing_when_nothing_is_stored_in_range() -> None:
    """The clock runs, but the run's Created range holds no stored item: a missing count does not hold or report."""
    h = _zero_world()
    await h.run()
    h.world.x_total_cap = -1
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "count_work_items" else None)
    h.clock.advance(3600)
    await h.run(created=(dt(h.clock.now_ms() + DAY), None))
    assert len(_held(h)) == 1 and h.state()["z0"] > 0


async def test_a_project_emptied_by_removals_clears_the_clock() -> None:
    """Once every held item is removed a count of 0 holds nothing, so the clock goes; items stored later and then
    deleted wait a full 24 hours again."""
    h = _zero_world(50)
    zero_at = h.clock.now_ms()
    await h.run()
    h.clock.t = (zero_at + DAY) / 1000
    for _ in range(3):
        await h.run()
        h.clock.advance(dwi.DELETION_LAG_S)
    assert len(h.store.live()) == 0 and h.state()["z0"] == 0
    h.world.add(*range(51, 61))
    h.sync_all()
    for iid in range(51, 61):
        h.world.items[iid].hidden = True
    h.clock.advance(3600)
    again = h.clock.now_ms()
    await h.run()
    h.clock.t = (again + DAY - 60_000) / 1000
    await h.run()
    assert h.state()["z0"] == again and len(h.store.removed) == 50 and h.world.n_calls("get_issue") == 100


async def test_state_saved_before_the_zero_clock_loads_and_holds() -> None:
    """A state saved before the zero-count clock has no ``z0``: it loads as it is (not fresh: its pending first 404s stay) and a count
    of 0 starts the clock at this run."""
    h = _not_found_one_by_one(300, "nonzero")
    await h.run()
    pending = h.state()["confirm"]
    old = {k: v for k, v in h.state().items() if k != "z0"}
    key = h.items._key(PROJECT)
    h.sp.docs[key] = {**h.sp.docs[key], "s": json.dumps(old, separators=(",", ":"))}
    h.world.count_override = 0
    h.clock.advance(3600)
    at = h.clock.now_ms()
    await h.run()
    assert h.store.removed == [] and h.state()["confirm"] == pending and h.state()["z0"] == at and len(_held(h)) == 1


async def test_a_listing_sighting_voids_a_first_404() -> None:
    """The sync's listing showed the item after its first 404 (a full sync re-lists every item): the second 404,
    from a lagging replica, does not remove it."""
    h = stored_world(100)
    h.world.delete(5)
    await h.run()
    [[_, first]] = h.state()["confirm"]
    h.clock.advance(dwi.DELETION_LAG_S)
    start = h.clock.now_ms()
    await h.run(listed={5, 6, 7})
    [[iid, again]] = h.state()["confirm"]               # voided, then this run's own lookup is a new first 404
    assert h.store.removed == [] and iid == 5 and again >= start > first
    h.clock.t = (again + 15 * 60_000) / 1000
    await h.run()
    assert h.store.removed == [5]


async def test_the_rest_stretch_rows_void_a_first_404() -> None:
    """The skip-recovery stretch read through REST shows the poison node: its pending first 404 is void."""
    h = _poison_world(300, 150, "node")
    # D sees nothing (its batch reads fail), so only R can void the entry
    h.world.fault_when.append(lambda name, kw: fail(500) if name == "work_item_rows" else None)
    h.world.fault_when.append(
        lambda name, kw: fail(500) if name == "list_issues" and kw.get("iids") and "created_after" not in kw else None)
    h.edit_state(confirm=[[150, h.clock.now_ms()]])
    for _ in range(3):
        await h.run()
        h.clock.advance(60)
    assert h.state()["rskips"] >= 1
    assert h.state()["confirm"] == []


async def test_a_first_404_from_a_retried_lookup_is_stamped_at_that_lookup() -> None:
    """Step 4: an item whose earlier lookup failed is looked up again; when that lookup is reached minutes into
    the run and answers 404, the entry carries that time, so a run 15 minutes after the run's start does not remove."""
    h = stored_world(200)
    h.world.latency["get_issue"] = 6.0
    h.world.delete(150)
    h.edit_state(retry=list(range(101, 151)))            # 49 live items, then 150, waiting after failed lookups
    start = h.clock.now_ms()
    await h.run()
    at = dict(h.state()["confirm"])[150]
    assert at - start >= 290_000
    h.clock.t = (start + 15 * 60_000) / 1000
    await h.run()
    assert h.store.removed == []
    h.clock.t = (at + 15 * 60_000) / 1000
    await h.run()
    assert h.store.removed == [150]


async def test_only_the_gitlab_com_host_gets_the_gitlab_com_pace() -> None:
    assert dwi._is_gitlab_com("https://gitlab.com") and dwi._is_gitlab_com("https://GitLab.com:443/")
    assert dwi._is_gitlab_com("https://gitlab.com./")
    assert not dwi._is_gitlab_com("https://gitlab.company.com")
    assert not dwi._is_gitlab_com("https://example.com/?next=https://gitlab.com")
    assert not dwi._is_gitlab_com("http://[bad") and not dwi._is_gitlab_com("")
    h = stored_world(250)
    h.c._gitlab_base_url = "https://gitlab.company.com"
    await h.run()
    assert dwi.DELETION_PACE_OTHER_S - 1e-5 <= min(_gaps(h.world.times)) < dwi.DELETION_PACE_GITLAB_COM_S
