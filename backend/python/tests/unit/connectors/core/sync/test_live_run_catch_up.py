"""A catch-up owed to a connector whose run is alive is never published behind that run, and a licence is never begun on a live row.

Two layers, both tested here: the boot resume's decision (``ResumeClaim._hold``) records the debt on the row with a compare-and-set
(``pendingResync``) instead of publishing, and the start handler's fence (``begin_licence``) refuses a licence over a running row whose
heartbeat is alive, whatever the process-local coordinator admitted. The run's own finish hands the flag back."""
# ruff: noqa: ANN201, ANN202, ANN204
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.resume_claim import (
    JUDGED_RUN,
    LIVE_RUN,
    OWED_ALWAYS,
    PgResumeClaimStore,
    ResumeClaim,
    ResumeJob,
    StartOutcome,
    begin_licence,
    owe_catch_up_on_live_run,
)
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import run_virtual

LOG = logging.getLogger("live_run_catch_up")
NOW = 1_800_000_000_000


@pytest.fixture(autouse=True)
def _clean():
    rc.reset_pod_clock_state()
    rc.set_active_store(None)
    yield
    rc.reset_pod_clock_state()
    rc.set_active_store(None)


class Graph:
    """A graph with the one conditional write the fence uses (a row of fields, a compare-and-set on some of them)."""

    def __init__(self, row, *, move_on_read: dict | None = None, fail_read: bool = False):
        self.row = dict(row)
        self.move_on_read = move_on_read
        self.fail_read = fail_read
        self.writes: list[tuple[dict, dict, bool]] = []

    async def get_document(self, cid=None, collection=None, raise_on_error=False, *, document_key=None):
        if self.fail_read:
            raise ConnectionError("down")
        doc = dict(self.row)
        if self.move_on_read:
            self.row.update(self.move_on_read)  # the row moves right after this read
            self.move_on_read = None
        return doc

    async def update_node_fields_if_match(self, cid, collection, updates, expected):
        ok = all(self.row.get(k) == v for k, v in expected.items())
        self.writes.append((dict(updates), dict(expected), ok))
        if ok:
            self.row.update(updates)
        return ok


def _row(**kw):
    base = {"status": "SYNCING", "lastSyncStartedAtTimestamp": NOW - 600_000, "updatedAtTimestamp": NOW - 20_000, rc.HB_CLOCK: "store"}
    base.update(kw)
    return base


def _begin(graph, token="t1", over=None):
    with patch.object(rc, "coordination_now_ms", lambda: NOW):
        return asyncio.run(begin_licence(graph, "c1", token, "SYNCING", over_run=over))


# --- the row fence --------------------------------------------------------------------------------------------------------------
def test_a_licence_is_not_begun_on_a_running_row_with_a_live_heartbeat_and_the_catch_up_goes_on_the_row() -> None:
    g = Graph(_row())
    assert _begin(g) == LIVE_RUN
    assert g.row["pendingResync"] is True and g.row.get(rc.BOOT_RESUME_TOKEN) is None
    assert g.row["lastSyncStartedAtTimestamp"] == NOW - 600_000 and g.row["updatedAtTimestamp"] == NOW - 20_000


@pytest.mark.parametrize("status", ["SYNCING", "FULL_SYNCING"])
def test_either_running_status_is_a_live_run(status) -> None:
    assert _begin(Graph(_row(status=status))) == LIVE_RUN


@pytest.mark.parametrize("status", ["IDLE", "QUEUED"])
def test_a_licence_is_begun_on_a_row_that_is_not_running(status) -> None:
    g = Graph(_row(status=status))
    assert _begin(g) is True and g.row[rc.BOOT_RESUME_TOKEN] == "t1" and g.row["status"] == "SYNCING"


def test_a_licence_is_begun_on_a_run_whose_heartbeat_is_a_whole_stale_window_old() -> None:
    g = Graph(_row(updatedAtTimestamp=NOW - sr.stale_sync_after_ms() - 1000))
    assert _begin(g) is True and g.row[rc.BOOT_RESUME_TOKEN] == "t1"


def test_a_pod_clock_heartbeat_is_alive_until_a_reader_noted_it_a_stale_window_ago() -> None:
    beat = NOW - 10_000_000
    assert _begin(Graph(_row(updatedAtTimestamp=beat, **{rc.HB_CLOCK: "pod"}))) == LIVE_RUN  # never judged by its timestamp
    noted = Graph(_row(updatedAtTimestamp=beat, **{rc.HB_CLOCK: "pod", rc.HB_SEEN_VALUE: beat, rc.HB_SEEN_AT: NOW - sr.stale_sync_after_ms() - 1000}))
    assert _begin(noted) is True


def test_a_licence_over_the_run_its_publisher_judged_dead_is_begun_and_over_no_other_run() -> None:
    row = _row()  # a lapsed lease with a recent heartbeat: dead to the publisher, alive to the row
    judged = (row["lastSyncStartedAtTimestamp"], row["updatedAtTimestamp"])
    assert _begin(Graph(row), over=judged) is True
    assert _begin(Graph(row), over=(judged[0], judged[1] - 1)) == LIVE_RUN  # the run has beaten since: alive
    assert _begin(Graph(row), over=(judged[0] + 1, judged[1])) == LIVE_RUN  # another run


def test_the_licence_that_began_is_dropped_on_redelivery() -> None:
    g = Graph(_row(status="IDLE"))
    assert _begin(g) is True
    assert _begin(g) is False


def test_another_licences_race_loses_even_when_the_row_moved() -> None:
    g = Graph(_row(status="IDLE"), move_on_read={rc.BOOT_RESUME_TOKEN: "other"})
    assert _begin(g) is False


def test_a_run_that_starts_between_the_read_and_the_write_is_not_licensed_over() -> None:
    g = Graph(_row(status="IDLE"), move_on_read={"status": "SYNCING", "lastSyncStartedAtTimestamp": NOW - 1000, "updatedAtTimestamp": NOW - 1000})
    assert _begin(g) == LIVE_RUN and g.row.get(rc.BOOT_RESUME_TOKEN) is None and g.row["pendingResync"] is True


def test_a_gone_row_is_dropped_and_an_unreadable_one_redelivered() -> None:
    class Gone(Graph):
        async def get_document(self, *a, **k):
            return None

    assert _begin(Gone(_row())) is False
    assert _begin(Graph(_row(), fail_read=True)) is None


def test_the_catch_up_is_not_written_on_a_row_whose_run_ended_in_the_meantime() -> None:
    g = Graph(_row(status="IDLE"))
    assert asyncio.run(owe_catch_up_on_live_run(g, "c1", _row())) is False
    assert "pendingResync" not in g.row


def test_the_catch_up_is_not_written_on_another_run_of_the_same_connector() -> None:
    """The flag is a compare-and-set on the run the row showed: a different run (another start) of the same running status is not it."""
    g = Graph(_row(lastSyncStartedAtTimestamp=NOW - 1000))
    assert asyncio.run(owe_catch_up_on_live_run(g, "c1", _row())) is False
    assert "pendingResync" not in g.row


# --- the finish hands the flag back --------------------------------------------------------------------------------------------
def test_the_runs_finish_re_issues_the_catch_up_recorded_on_its_row_and_clears_it() -> None:
    from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

    row = _row(pendingResync=True, status="IDLE")
    submitted = []

    class G(Graph):
        async def update_node(self, cid, collection, fields):
            self.row.update(fields)
            return True

    class Disp:
        async def submit(self, spec):
            submitted.append(spec)
            return SubmitResult.ACCEPTED

    g = G(row)
    with patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", lambda: Disp()):
        asyncio.run(sr._reissue_pending_resync(g, LOG, "c1", SyncSpec(connector_id="c1", connector_name="s3", org_id="o")))
    assert len(submitted) == 1 and g.row["pendingResync"] is False


# --- the boot resume's decision -----------------------------------------------------------------------------------------------
def _decide(row, *, owed=OWED_ALWAYS, leased=None, owe=True, wait_s=300.0):
    """Phase B on one connector whose row is ``row``; what was published and what was recorded."""
    from app.connectors_main import _row_view

    seen = SimpleNamespace(published=[], owed_calls=0, judged=[], finished=[], waits=None)

    async def go():
        pg = FakePg(0.05)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        with patch.object(rc, "time", SimpleNamespace(time=lambda: pg.now_ms() / 1000, monotonic=lambda: asyncio.get_running_loop().time())):
            store.boot_ms = await store.open_check()
            await asyncio.sleep(wait_s)
            now = pg.now_ms()
            r = {"lastSyncStartedAtTimestamp": store.boot_ms - 600_000, "updatedAtTimestamp": now - 20_000, rc.START_CLOCK: "store", rc.HB_CLOCK: "store", **row}

            async def read_row():
                view = _row_view(r)
                from dataclasses import replace
                return view if leased is None else replace(view, leased=leased)

            async def publish(token):
                seen.published.append(token)
                seen.judged.append(JUDGED_RUN.get())
                return StartOutcome.STARTED

            async def owe_catch_up():
                seen.owed_calls += 1
                if isinstance(owe, BaseException):
                    raise owe
                return owe

            async def never(*a):
                raise AssertionError

            claim = ResumeClaim(LOG, store)
            seen.waits = await claim.resume_one(ResumeJob("c1", owed, read_row, publish, never, owe_catch_up))
            await asyncio.sleep(5)
            await claim.close()
            seen.row = r

    run_virtual(go)
    return seen


@pytest.mark.parametrize("leased", [True, None])
def test_an_always_owed_connector_whose_run_is_alive_publishes_nothing_and_records_the_catch_up(leased) -> None:
    seen = _decide({"status": "SYNCING"}, leased=leased)
    assert seen.published == [] and seen.owed_calls == 1 and seen.waits is False  # served: the claim is finished as started


def test_an_always_owed_connector_whose_run_is_dead_is_resumed_over_exactly_that_run() -> None:
    seen = _decide({"status": "SYNCING", "updatedAtTimestamp": 1_000}, leased=False)
    assert len(seen.published) == 1 and seen.owed_calls == 0
    assert seen.judged[0] == (seen.row["lastSyncStartedAtTimestamp"], seen.row["updatedAtTimestamp"])


def test_a_connector_that_is_not_running_is_published_with_no_judged_run() -> None:
    seen = _decide({"status": "IDLE"})
    assert len(seen.published) == 1 and seen.judged == [None] and seen.owed_calls == 0


def test_when_the_row_moved_before_the_catch_up_was_recorded_the_claim_is_given_back_and_decided_again() -> None:
    seen = _decide({"status": "SYNCING"}, leased=True, owe=False)
    assert seen.published == [] and seen.owed_calls >= 1 and seen.waits is True  # the claim is given back unstarted and the connector waits for a new decision


def test_a_job_with_no_way_to_record_the_catch_up_publishes_nothing_behind_a_live_run() -> None:
    from app.connectors_main import _row_view

    published = []

    async def go():
        pg = FakePg(0.05)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        with patch.object(rc, "time", SimpleNamespace(time=lambda: pg.now_ms() / 1000, monotonic=lambda: asyncio.get_running_loop().time())):
            store.boot_ms = await store.open_check()
            await asyncio.sleep(300)
            now = pg.now_ms()
            r = {"status": "SYNCING", "lastSyncStartedAtTimestamp": store.boot_ms - 600_000, "updatedAtTimestamp": now - 20_000, rc.START_CLOCK: "store"}

            async def read_row():
                return _row_view(r)

            async def publish(token):
                published.append(token)
                return StartOutcome.STARTED

            async def never(*a):
                raise AssertionError

            claim = ResumeClaim(LOG, store)
            await claim.resume_one(ResumeJob("c1", OWED_ALWAYS, read_row, publish, never))
            await claim.close()

    run_virtual(go)
    assert published == []


@pytest.mark.parametrize("outage_s", [600, 7_200])
def test_a_waiter_outlives_a_graph_outage_and_records_the_catch_up_when_the_graph_answers(outage_s) -> None:
    """The claim store answers all along; only the row cannot be written. Nothing else knows of the debt, so a wait that ran out during the
    outage (1,800 s) would leave the catch-up to the next boot."""
    seen = SimpleNamespace(calls=0, recorded_at=None, ended=None)

    async def go():
        from app.connectors_main import _row_view

        pg = FakePg(0.05)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        loop = asyncio.get_running_loop()
        with patch.object(rc, "time", SimpleNamespace(time=lambda: pg.now_ms() / 1000, monotonic=loop.time)):
            store.boot_ms = await store.open_check()
            down_until = loop.time() + outage_s

            async def read_row():
                now = pg.now_ms()
                return _row_view({"status": "SYNCING", "lastSyncStartedAtTimestamp": store.boot_ms - 600_000, "updatedAtTimestamp": now - 20_000,
                                  rc.START_CLOCK: "store", rc.HB_CLOCK: "store"})

            async def owe_catch_up():
                seen.calls += 1
                if loop.time() < down_until:
                    raise ConnectionError("graph down")
                seen.recorded_at = loop.time() - down_until
                return True

            async def never(*a):
                raise AssertionError("published behind a live run")

            claim = ResumeClaim(LOG, store)
            job = ResumeJob("c1", OWED_ALWAYS, read_row, never, never, owe_catch_up)
            assert await claim.resume_one(job) is True
            seen.ended = await claim.spawn_waiter(job)
            await claim.close()

    run_virtual(go)
    assert seen.ended is True and seen.recorded_at is not None and seen.recorded_at < 120, seen


# --- a note that cannot be written is logged, at most once per connector per window ------------------------------------------------
def test_a_heartbeat_note_that_fails_is_logged_once_per_connector_per_window(caplog) -> None:
    import app.connectors_main as cm

    class G:
        async def update_node_fields_if_match(self, *a, **k):
            raise RuntimeError("refused")

    doc = {"id": "c1", "status": "SYNCING", cm.HB_CLOCK: "pod", "updatedAtTimestamp": 5}
    cm._note_failure_logged_at.clear()
    with caplog.at_level(logging.WARNING):
        asyncio.run(cm._note_pod_heartbeats(G(), LOG, [doc, dict(doc, id="c2")], NOW))
        asyncio.run(cm._note_pod_heartbeats(G(), LOG, [doc], NOW))
        assert sum("heartbeat_note_failed" in r.getMessage() or "heartbeat_note_failed" in str(getattr(r, "event", "")) for r in caplog.records) == 2
        with patch.object(cm.time, "monotonic", lambda: 10**9):
            asyncio.run(cm._note_pod_heartbeats(G(), LOG, [doc], NOW))
    assert sum("heartbeat_note_failed" in r.getMessage() or "heartbeat_note_failed" in str(getattr(r, "event", "")) for r in caplog.records) == 3


# --- the event carries the verdict's row, not a later read -----------------------------------------------------------------------
def _publish_spec(app, judged):
    import app.connectors_main as cm
    from app.connectors.core.factory.connector_factory import ConnectorFactory

    got = []

    class Disp:
        async def submit(self, spec):
            got.append(spec)
            from app.connectors.core.sync.sync_dispatcher import SubmitResult
            return SubmitResult.ACCEPTED

    async def go():
        token = JUDGED_RUN.set(judged)
        try:
            with patch.object(ConnectorFactory, "is_manual_sync_strategy", return_value=False), patch("app.connectors_main.get_dispatcher", lambda: Disp()):
                await cm._publish_startup_resync(SimpleNamespace(), SimpleNamespace(), LOG, connector_name="s3", connector_id="c1", org_id="o",
                                                 app=app, graph_provider=None, resume_token="tok")
        finally:
            JUDGED_RUN.reset(token)

    asyncio.run(go())
    return got[0]


def test_the_licence_carries_the_run_the_decision_judged_and_not_a_later_read_of_the_row() -> None:
    later = {"status": "SYNCING", "lastSyncStartedAtTimestamp": 7, "updatedAtTimestamp": 8}
    assert _publish_spec(later, (1, 2)).resume_over_run == (1, 2)
    assert _publish_spec(later, None).resume_over_run is None, "a row that was not running when the decision was made is begun over nothing"
    assert _publish_spec({"status": "IDLE"}, None).resume_over_run is None


# --- release_licence leaves a status that is not a run's, and the fence is on the heartbeat it judged ----------------------------------
@pytest.mark.parametrize("status", ["DELETING", "QUEUED", "IDLE"])
def test_a_released_licence_never_writes_over_a_status_that_is_not_a_running_one(status) -> None:
    g = Graph(_row(status=status, **{rc.BOOT_RESUME_TOKEN: "t1"}))
    asyncio.run(rc.release_licence(g, "c1", "t1"))
    assert g.row["status"] == status and g.row[rc.BOOT_RESUME_TOKEN] is None


def test_a_released_licence_gives_back_the_running_status_the_fence_wrote() -> None:
    g = Graph(_row(status="IDLE"))
    assert _begin(g) is True and g.row["status"] == "SYNCING"
    asyncio.run(rc.release_licence(g, "c1", "t1"))
    assert g.row["status"] == "IDLE" and g.row[rc.BOOT_RESUME_TOKEN] is None


def test_a_released_licence_leaves_a_newer_run_that_kept_the_token_alone() -> None:
    """An ordinary run that started after the fence keeps the token (a merged upsert) and owns the status: the cleanup is not its."""
    g = Graph(_row(status="IDLE"))
    assert _begin(g) is True
    g.row.update(lastSyncStartedAtTimestamp=NOW + 5000, updatedAtTimestamp=NOW + 5000)  # the newer run's start write
    asyncio.run(rc.release_licence(g, "c1", "t1"))
    assert g.row["status"] == "SYNCING" and g.row["lastSyncStartedAtTimestamp"] == NOW + 5000


def test_a_run_that_starts_between_the_releases_read_and_its_write_is_left_alone() -> None:
    """The start is part of the release's compare-and-set: a newer run's start landing after the read refuses the write."""
    g = Graph(_row(status="IDLE"))
    assert _begin(g) is True
    g.move_on_read = {"lastSyncStartedAtTimestamp": NOW + 5000}
    asyncio.run(rc.release_licence(g, "c1", "t1"))
    assert g.row["status"] == "SYNCING" and g.row[rc.BOOT_RESUME_TOKEN] == "t1" and g.row["lastSyncStartedAtTimestamp"] == NOW + 5000


def test_a_status_that_changes_between_the_read_and_the_release_is_left_alone() -> None:
    g = Graph(_row(**{rc.BOOT_RESUME_TOKEN: "t1"}), move_on_read={"status": "DELETING"})
    asyncio.run(rc.release_licence(g, "c1", "t1"))
    assert g.row["status"] == "DELETING" and g.row[rc.BOOT_RESUME_TOKEN] == "t1"


def test_a_heartbeat_that_lands_between_the_judgement_and_the_fence_is_not_licensed_over() -> None:
    """The run was judged dead (stale heartbeat); it beats before the fence writes: it is alive, nothing is begun over it."""
    stale = NOW - sr.stale_sync_after_ms() - 1000
    g = Graph(_row(updatedAtTimestamp=stale), move_on_read={"updatedAtTimestamp": NOW - 1000})
    assert _begin(g) == LIVE_RUN
    assert g.row.get(rc.BOOT_RESUME_TOKEN) is None and g.row["pendingResync"] is True


# --- the fence's stale window, at its boundary ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(("age_ms_from_window", "begun"), [(-1000, False), (0, False), (1000, True)])
def test_the_fence_judges_a_heartbeat_by_the_whole_stale_window(age_ms_from_window, begun) -> None:
    """One second inside the window and exactly at it: alive (refused, the catch-up on the row); one second outside: dead (begun)."""
    g = Graph(_row(updatedAtTimestamp=NOW - sr.stale_sync_after_ms() - age_ms_from_window))
    assert (_begin(g) is True) is begun
    assert (g.row.get("pendingResync") is True) is (not begun)


# --- phase B's recording of the debt, as connectors_main wires it ----------------------------------------------------------------------
def _owe_job(rows):
    """The ``owe_catch_up`` callable ``_resume_connector`` gives the claim, over a graph whose rows are ``rows`` (read in order, the last repeating)."""
    import app.connectors_main as cm

    reads = list(rows)

    class G(Graph):
        async def get_document(self, cid=None, collection=None, raise_on_error=False, *, document_key=None):
            self.row = dict(reads.pop(0) if len(reads) > 1 else reads[0] or {})
            return None if reads == [None] else dict(self.row)

    g = G({})
    captured = {}

    class Claim:
        async def resume_one(self, job):
            captured["job"] = job
            return False

    b = SimpleNamespace(org_id="o1", connector_id="c1", connector_name="s3", app={"status": "IDLE"}, config_service=None, graph_provider=g)
    container = SimpleNamespace(resume_takeover_tasks=set())
    asyncio.run(cm._resume_connector(container, Claim(), b, OWED_ALWAYS, LOG))
    return captured["job"].owe_catch_up, g


def test_the_recorded_debt_is_refused_when_the_row_is_no_longer_running_and_taken_as_done_when_it_is_gone() -> None:
    idle = {"id": "c1", "status": "IDLE"}
    owe, g = _owe_job([idle, idle])
    assert asyncio.run(owe()) is False and "pendingResync" not in g.row, "the run ended meanwhile: decide again, write nothing"
    owe, _ = _owe_job([idle, None])
    assert asyncio.run(owe()) is True, "the connector was deleted: nothing is owed"


def test_the_recorded_debt_is_written_on_a_row_that_still_runs() -> None:
    running = _row(id="c1")
    owe, g = _owe_job([{"id": "c1", "status": "IDLE"}, running])
    assert asyncio.run(owe()) is True and g.row.get("pendingResync") is True


def test_a_manual_connectors_live_run_owes_nothing_for_a_filter_save() -> None:
    """A filter save sets pendingFullSync alone, which starts no MANUAL connector at boot: recording a catch-up would start it at the run's end.
    A full sync a restart cut short has both flags, and keeps them."""
    from app.connectors.core.factory.connector_factory import ConnectorFactory

    for flags, owed in (({"pendingFullSync": True}, None), ({"pendingFullSync": True, "pendingResync": True}, True)):
        owe, g = _owe_job([{"id": "c1", "status": "IDLE"}, _row(id="c1", **flags)])
        with patch.object(ConnectorFactory, "is_manual_sync_strategy", return_value=True):
            assert asyncio.run(owe()) is True and g.row.get("pendingResync") is owed


# --- phase B when the graph cannot record the debt ---------------------------------------------------------------------------------
def test_a_failure_while_recording_the_debt_is_decided_again_and_never_published_behind_the_live_run() -> None:
    seen = _decide({"status": "SYNCING"}, leased=True, owe=RuntimeError("graph down"))
    assert seen.published == [] and seen.waits is True


# --- a full sync asked for after the start write's read keeps the flag that re-issues it ----------------------------------------------
