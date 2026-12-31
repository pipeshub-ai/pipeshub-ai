"""Who may set and clear ``pendingResync``: the run's start write, a stop, a peer's catch-up, the finish and the drain, in the orders that used
to lose a request or undo a stop. The graph is one row with a real compare-and-set, so the product's conditions are what decide; ``before``
runs a rival writer between a caller's read and its write, and ``lose_reply`` / ``refuse`` make chosen start writes commit without an answer or fail.
"""
# ruff: noqa: ANN201, ANN202, ANN204
from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_dispatcher import (
    SubmitResult,
    SyncEventDispatcher,
    SyncSpec,
    submit_or_owe,
)

LOG = logging.getLogger("pending_resync_ownership")
CID = "c1"
SPEC = SyncSpec(connector_id=CID, connector_name="s3", org_id="o")


class Row:
    """One app row. Start writes (the ones that write a new start time) are counted: ``lose_reply`` of them commit and then raise,
    ``refuse`` of them raise without committing."""

    def __init__(self, *, lose_reply=(), refuse=(), **row) -> None:
        self.row = {"id": CID, "status": "IDLE", "lastSyncStartedAtTimestamp": 1, "updatedAtTimestamp": 1, "pendingResync": True, **row}
        self.lose_reply, self.refuse, self.starts = set(lose_reply), set(refuse), 0
        self.after_start = {}  # n-th start write -> a rival that runs right after it committed
        self.before_write = []  # rivals that run once each, before the next conditional write
        self.unreadable = lambda: False

    async def get_document(self, document_key=None, collection=None, raise_on_error=False, **_k):
        if self.unreadable():
            if raise_on_error:
                raise ConnectionError("graph down")
            return None
        return dict(self.row)

    async def _start(self, fields, commit):
        self.starts += 1
        n = self.starts
        if n in self.refuse:
            raise ConnectionError("refused")
        landed = commit(fields)
        if n in self.after_start:
            await self.after_start[n]()
        if n in self.lose_reply:
            raise ConnectionError("reply lost after commit")
        return landed

    def _merge(self, fields):
        self.row.update({k: v for k, v in fields.items() if k != "id"})
        return True

    async def batch_upsert_nodes(self, nodes, collection=None, **_k):
        return await self._start(nodes[0], self._merge)

    async def update_node(self, key, collection, fields=None, **_k):
        return self._merge(fields)

    async def update_node_fields_if_match(self, key, collection, fields, expected, **_k):
        if self.before_write:
            await self.before_write.pop(0)()

        def commit(f):
            return self._merge(f) if all(self.row.get(k) == v for k, v in expected.items()) else False

        if "lastSyncStartedAtTimestamp" in fields:
            return await self._start(fields, commit)
        return commit(fields)

    def __getattr__(self, name):
        return AsyncMock(return_value=None)

    # the rivals
    async def peer_owes(self):
        return await rc.owe_catch_up_on_live_run(self, CID, dict(self.row))

    async def stop(self):
        await sr.record_stop(self, CID)

    async def asks_full(self):
        self.row.update(pendingFullSync=True, pendingResync=True)


_REAL_SLEEP = asyncio.sleep


async def _yielding_sleep(_delay: float = 0, *_args: object, **_kwargs: object) -> None:
    """Skip the wait but still hand control back to the loop.

    ``sr.asyncio`` is the process-wide module, so patching ``sleep`` reaches every caller, the progress writer's
    ``while True: ... await asyncio.sleep(interval)`` included. A sleep that never yields would let that task
    spin forever and starve the run it sits beside.
    """
    await _REAL_SLEEP(0)


async def _run(g, *, lease=None, body=None, status="SYNCING"):
    submitted = []

    class D:
        async def submit(self, spec):
            submitted.append(spec)
            return SubmitResult.ACCEPTED

    connector = MagicMock()
    connector.run_sync = AsyncMock(side_effect=body)
    sr._START_FAILED_REISSUED_AT.clear()
    with patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", lambda: D()), \
         patch.object(sr, "drain_queued_syncs", AsyncMock(return_value=[])), \
         patch.object(sr.asyncio, "sleep", _yielding_sleep):
        with contextlib.suppress(Exception):
            await sr.run_sync_task(connector, CID, g, LOG, start_status=status, lease=lease, coordinator=AsyncMock(shutting_down=False), resync_spec=SPEC)
        await sr.join_cleanup_tasks(5)
    return submitted, connector.run_sync


# --- the start write clears only the request it read ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_catch_up_recorded_after_a_start_whose_reply_was_lost_is_not_cleared_by_the_retry() -> None:
    g = Row(lose_reply=[1])
    g.after_start[1] = g.peer_owes
    submitted, ran = await _run(g)
    ran.assert_awaited_once()
    assert g.starts == 1, "the start had landed: it is not written again"
    assert len(submitted) == 1, "the peer's catch-up runs once after this run"


@pytest.mark.asyncio
async def test_a_catch_up_survives_when_the_row_cannot_be_read_before_the_retry() -> None:
    g = Row(lose_reply=[1])
    g.after_start[1] = g.peer_owes
    g.unreadable = lambda: g.starts == 1
    submitted, ran = await _run(g)
    ran.assert_awaited_once()
    assert g.starts == 2 and len(submitted) == 1


@pytest.mark.asyncio
async def test_a_full_sync_asked_for_between_the_read_and_the_start_write_keeps_its_flag() -> None:
    g = Row()
    g.before_write.append(g.asks_full)
    submitted, ran = await _run(g)
    ran.assert_awaited_once()
    assert g.row["pendingFullSync"] is True and len(submitted) == 1


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.asyncio
async def test_a_full_sync_asked_for_after_an_unanswered_full_start_stays_a_full_sync(unreadable) -> None:
    g = Row(lose_reply=[1], pendingFullSync=True)
    g.after_start[1] = g.asks_full
    g.unreadable = lambda: unreadable and g.starts == 1
    submitted, ran = await _run(g, status="FULL_SYNCING")
    ran.assert_awaited_once()
    assert len(submitted) == 1 and g.row["pendingFullSync"] is True


@pytest.mark.asyncio
async def test_a_request_the_run_serves_is_not_run_twice() -> None:
    g = Row()
    submitted, ran = await _run(g)
    ran.assert_awaited_once()
    assert submitted == [] and g.row["pendingResync"] is False


@pytest.mark.asyncio
async def test_a_request_made_after_the_stop_of_a_starting_run_is_kept() -> None:
    lease = SyncLease(connector_id=CID, token="t", acquired_at_ms=0)
    lease.stop_requested.set()
    submitted, _ = await _run(Row(), lease=lease)
    assert len(submitted) == 1


# --- a start nobody answered -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("asked_again", [False, True])
@pytest.mark.asyncio
async def test_a_stop_answered_while_the_start_is_being_written_marks_that_start(asked_again) -> None:
    """The stop looked at the row before the start was on it, so the run marks itself; a request made after the stop is kept."""
    g = Row(pendingResync=False)
    lease = SyncLease(CID, "t", 1)
    settled = []

    async def stopped_meanwhile():
        lease.stop_requested.set()
        g.row["pendingResync"] = asked_again

    async def boot_of_a_peer(*_a, **_k):
        settled.append(await g.peer_owes())

    g.after_start[1] = stopped_meanwhile
    with patch.object(sr, "publish_connector_declaration", boot_of_a_peer):
        submitted, _ran = await _run(g, lease=lease)
    assert settled == [True] and sr.stop_was_requested(g.row)
    assert len(submitted) == int(asked_again)


def _unanswered_start(**kw):
    """The start landed, its reply was lost, and neither the row nor a further write answers until the retries are over."""
    g = Row(lose_reply=[1], refuse=[2, 3], **kw)
    g.unreadable = lambda: 1 <= g.starts < 3
    return g


@pytest.mark.asyncio
async def test_a_request_cleared_by_an_unanswered_start_goes_back_with_the_idle_write() -> None:
    g = _unanswered_start()
    submitted, ran = await _run(g)
    ran.assert_not_awaited()
    assert g.row["status"] == "IDLE" and len(submitted) == 1


@pytest.mark.asyncio
async def test_the_give_back_is_retried_until_it_is_stored() -> None:
    g = _unanswered_start()
    failures = [ConnectionError("blip"), ConnectionError("blip")]

    async def blip():
        raise failures.pop()

    g.before_write += [_noop, blip, blip]
    submitted, _ = await _run(g)
    assert failures == [] and len(submitted) == 1


async def _noop():
    return None


@pytest.mark.parametrize("when", ["during_the_retries", "before_the_idle_write"])
@pytest.mark.asyncio
async def test_a_stop_during_an_unanswered_start_is_not_undone(when) -> None:
    g = _unanswered_start()
    if when == "during_the_retries":
        async def stop():
            readable, g.unreadable = g.unreadable, lambda: False
            await g.stop()
            g.unreadable = readable
        g.after_start[1] = stop
    else:
        g.before_write += [_noop, g.stop]  # between the finish's read and its write
    submitted, _ = await _run(g)
    assert submitted == [] and g.row["pendingResync"] is False and g.row["status"] == "IDLE"


@pytest.mark.asyncio
async def test_a_start_that_never_landed_gives_nothing_back_after_a_stop() -> None:
    g = Row(refuse=[1, 2, 3])
    g.before_write += [_noop, g.stop]
    submitted, _ = await _run(g)
    assert submitted == [] and g.row["pendingResync"] is False


# --- a stop against the writers of a debt nobody asked for ---------------------------------------------------------------------
def _live(**kw):
    now = rc.coordination_now_ms()
    return Row(**{"status": "SYNCING", "lastSyncStartedAtTimestamp": now - 60_000, "updatedAtTimestamp": now - 5_000, "pendingResync": False, **kw})


@pytest.mark.asyncio
async def test_a_catch_up_is_not_recorded_on_a_run_a_person_stopped() -> None:
    g = _live()
    await g.stop()
    assert await g.peer_owes() is True, "settled: the stopped run owes nothing"
    assert g.row["pendingResync"] is False


@pytest.mark.asyncio
async def test_a_catch_up_racing_the_stop_is_refused_then_settled() -> None:
    g = _live()
    g.before_write.append(g.stop)
    assert await g.peer_owes() is False, "the row moved: the caller reads it again"
    assert await g.peer_owes() is True
    assert g.row["pendingResync"] is False


@pytest.mark.asyncio
async def test_a_stop_racing_a_catch_up_clears_it() -> None:
    g = _live()
    g.before_write.append(g.peer_owes)
    await g.stop()
    assert g.row["pendingResync"] is False and sr.stop_was_requested(g.row)


@pytest.mark.asyncio
async def test_a_stop_racing_a_start_marks_the_run_that_started() -> None:
    g = Row(pendingResync=True)

    async def starts():
        g.row.update(status="SYNCING", lastSyncStartedAtTimestamp=99, pendingResync=False)

    g.before_write.append(starts)
    await g.stop()
    assert g.row["pendingResync"] is False and sr.stop_was_requested(g.row)


@pytest.mark.asyncio
async def test_a_stop_of_an_idle_connector_with_nothing_asked_writes_nothing() -> None:
    g = Row(pendingResync=False)
    before = dict(g.row)
    await g.stop()
    assert g.row == before


# --- the follow-up never starts beside a run its consumer cannot see -----------------------------------------------------------
async def _reissue(g, own_start, dispatcher):
    with patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", lambda: dispatcher):
        await sr._reissue_pending_resync(g, LOG, CID, SPEC, own_start)


@pytest.mark.asyncio
async def test_a_finish_leaves_the_flag_to_a_successor_that_is_already_running() -> None:
    g, dispatcher = _live(pendingResync=True), AsyncMock()
    await _reissue(g, 1, dispatcher)
    dispatcher.submit.assert_not_awaited()
    assert g.row["pendingResync"] is True


@pytest.mark.asyncio
async def test_a_request_that_names_no_trigger_is_not_called_a_follow_up() -> None:
    producer = MagicMock(send_message=AsyncMock())
    with patch("app.connectors.core.sync.sync_dispatcher.get_coordinator", return_value=None):
        await SyncEventDispatcher(LOG, producer).submit(SyncSpec(connector_id=CID, connector_name="jira", org_id="o"))
    assert producer.send_message.await_args.kwargs["message"]["payload"]["trigger"] == "unknown"


@pytest.mark.asyncio
async def test_a_request_declined_by_a_run_that_just_ended_is_asked_again_as_a_follow_up() -> None:
    dispatcher = MagicMock(
        submit=AsyncMock(side_effect=[SubmitResult.DECLINED_RUNNING, SubmitResult.ACCEPTED]), is_running=AsyncMock(return_value=False)
    )
    assert await submit_or_owe(dispatcher, MagicMock(update_node=AsyncMock()), SPEC) is SubmitResult.ACCEPTED
    assert [c.args[0].trigger for c in dispatcher.submit.await_args_list] == [None, "follow_up"]


@pytest.mark.parametrize("successor", [False, True])
@pytest.mark.asyncio
async def test_the_follow_up_event_is_fenced_by_the_row(successor) -> None:
    """Through the real dispatcher and the consumer's fence: begun on an idle row; beside a run that started since, only recorded."""
    g = Row(lastSyncStartedAtTimestamp=5)
    producer = MagicMock(send_message=AsyncMock())
    with patch("app.connectors.core.sync.sync_dispatcher.get_coordinator", return_value=None):
        await _reissue(g, 5, SyncEventDispatcher(LOG, producer))
    assert g.row["pendingResync"] is False
    payload = producer.send_message.await_args.kwargs["message"]["payload"]
    assert payload["rowFence"] and "resumeLicence" not in payload
    assert payload["trigger"] == "follow_up"
    if successor:
        g.row.update(_live().row)
    began = await rc.begin_licence(g, CID, payload["rowFence"], "SYNCING")
    assert began == (rc.LIVE_RUN if successor else True)
    assert g.row["pendingResync"] is successor


@pytest.mark.asyncio
async def test_a_follow_up_begins_over_its_own_runs_row_when_the_idle_write_failed() -> None:
    g = _live(pendingResync=True)
    dispatcher = AsyncMock()
    dispatcher.submit = AsyncMock(return_value=SubmitResult.ACCEPTED)
    await _reissue(g, g.row["lastSyncStartedAtTimestamp"], dispatcher)
    [spec] = dispatcher.submit.await_args.args
    assert await rc.begin_licence(g, CID, spec.row_fence, "SYNCING", spec.resume_over_run) is True


@pytest.mark.asyncio
async def test_the_finish_does_not_clear_a_flag_set_on_a_run_that_started_while_it_published() -> None:
    g = Row(lastSyncStartedAtTimestamp=5)

    async def submit(spec):
        g.row.update(_live(pendingResync=True).row)
        return SubmitResult.ACCEPTED

    await _reissue(g, 5, MagicMock(submit=submit))
    assert g.row["pendingResync"] is True


@pytest.mark.asyncio
async def test_the_finish_does_not_clear_what_the_consumer_left_on_a_run_that_beat_again() -> None:
    now = rc.coordination_now_ms()
    g = _live(pendingResync=True, lastSyncStartedAtTimestamp=now - 86_400_000, updatedAtTimestamp=now - 7_200_000)

    async def submit(spec):
        g.row["updatedAtTimestamp"] = rc.coordination_now_ms()
        assert await rc.begin_licence(g, CID, spec.row_fence, "SYNCING", spec.resume_over_run) == rc.LIVE_RUN
        return SubmitResult.ACCEPTED

    await _reissue(g, 5, MagicMock(submit=submit))
    assert g.row["pendingResync"] is True


@contextlib.contextmanager
def _no_store_clock():
    proc = rc._Process()
    proc.own_clock = True
    token = rc._PROCESS_VAR.set(proc)
    try:
        yield
    finally:
        rc._PROCESS_VAR.reset(token)


@pytest.mark.asyncio
async def test_a_store_clock_heartbeat_is_not_judged_by_a_process_that_does_not_know_that_clock() -> None:
    """This pod's clock may be hours ahead: the run is taken for alive, by the fence and by a finish, and only the run judged dead is begun over."""
    now = rc.coordination_now_ms()
    old = {"lastSyncStartedAtTimestamp": now - 86_400_000, "updatedAtTimestamp": now - 7_200_000, rc.HB_CLOCK: "store"}
    with _no_store_clock():
        g = _live(**old)
        assert await rc.begin_licence(g, CID, "t", "SYNCING") == rc.LIVE_RUN and g.row["pendingResync"] is True
        dispatcher = AsyncMock()
        await _reissue(g, 5, dispatcher)
        dispatcher.submit.assert_not_awaited()
        assert await rc.begin_licence(g, CID, "t", "SYNCING", (old["lastSyncStartedAtTimestamp"], old["updatedAtTimestamp"])) is True
    assert await rc.begin_licence(_live(**old), CID, "t", "SYNCING") is True, "on the store's clock it is dead"


# --- the row fence without a claim store ---------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_fence_marks_a_pod_clock_when_the_store_clock_is_not_known() -> None:
    g = Row()
    with _no_store_clock():
        assert await rc.begin_licence(g, CID, "t", "SYNCING") is True
    assert (g.row[rc.START_CLOCK], g.row[rc.HB_CLOCK]) == ("pod", "pod")
