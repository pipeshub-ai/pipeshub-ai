"""Sync progress: what a run counts, what it leaves behind, and how it is read back.

The numbers people see must be right or absent. A record reaches the processor
once per user who can see it, so counts are per record per run; a run's end
folds its live snapshot into history in the same write as IDLE; and a failure
keeps a reason someone can act on.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httplib2
import httpx
import pytest

from app.config.constants.arangodb import AppStatus, ProgressStatus
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.constants import ConnectorStateKeys as Keys
from app.connectors.core.constants import SyncRunOutcome
from app.connectors.core.sync import sync_progress as sync_progress_module
from app.connectors.core.sync.progress_view import (
    STALL_AFTER_MS,
    _indexing_summary,
    _live_run,
    build_progress_view,
)
from app.connectors.core.sync.sync_errors import SyncErrorCode, classify_sync_error
from app.connectors.core.sync.sync_progress import (
    SYNC_RUNS_KEPT,
    ChangeKind,
    SyncPhase,
    SyncProgress,
    current_sync_progress,
    merged_run_history,
    parse_run_history,
    reset_current_sync_progress,
    set_current_sync_progress,
)
from app.connectors.core.sync.sync_runner import (
    _run_record,
    record_failed_start,
    run_sync_task,
)
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    SITE_LISTING_REFUSALS,
)
from app.connectors.sources.box_personal.tokens import NOT_SIGNED_IN, SIGN_IN_AGAIN
from app.connectors.sources.slack.common.token_renewal import RECONNECT_MESSAGE
from app.sources.client.google.send_safe_http import SendSafeHttp
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.microsoft.send_safe_middleware import SendReportHandler
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.settle import SETTLE_S, settle

_LOG = logging.getLogger("test")


def _progress() -> SyncProgress:
    return SyncProgress(connector_id="c1", run_id="r1", full=False)


# ---- counting -------------------------------------------------------------


def test_a_record_seen_by_many_users_counts_once() -> None:
    p = _progress()
    for _ in range(50):
        p.note_record("file-1", ChangeKind.NEW)
    assert p.counts()["found"] == 1
    assert p.new == 1


def test_a_record_first_seen_unchanged_then_changed_counts_as_changed() -> None:
    p = _progress()
    p.note_record("file-1", ChangeKind.UNCHANGED)
    p.note_record("file-1", ChangeKind.CHANGED)
    assert (p.unchanged, p.changed, p.counts()["found"]) == (0, 1, 1)


def test_a_record_already_counted_new_is_not_moved() -> None:
    p = _progress()
    p.note_record("file-1", ChangeKind.NEW)
    p.note_record("file-1", ChangeKind.UNCHANGED)
    assert (p.new, p.unchanged) == (1, 0)


def test_items_read_and_not_written_are_found_and_unchanged_until_one_is_written() -> None:
    progress = _progress()
    progress.note_unchanged(["a", "b", "a"])
    assert progress.counts()["found"] == progress.counts()["unchanged"] == 2
    progress.note_record("b", ChangeKind.CHANGED)
    assert {k: v for k, v in progress.counts().items() if v} == {"found": 2, "unchanged": 1, "changed": 1}


def test_phase_only_moves_forward() -> None:
    p = _progress()
    p.enter_phase(SyncPhase.PEOPLE)
    p.note_containers(["a", "b", "c"])
    p.note_record("r", ChangeKind.NEW)
    assert p.phase is SyncPhase.CONTENT
    p.note_containers(["d"])
    assert p.phase is SyncPhase.CONTENT


def test_a_container_pushed_again_is_counted_once() -> None:
    p = _progress()
    p.note_containers(["space-1", "space-2"])
    p.note_containers(["space-2", "space-3"])
    assert p.counts()["containers"] == 3


def test_a_total_the_count_has_passed_is_not_shown() -> None:
    """ "14 of 12" is a wrong number; "14" alone is a true one."""
    p = _progress()
    p.set_units("bucket", 0, 12)
    p.advance_units("bucket", 12)
    assert p.snapshot()["unit"] == {"kind": "bucket", "done": 12, "total": 12}
    p.advance_units("bucket", 2)
    assert p.snapshot()["unit"] == {"kind": "bucket", "done": 14, "total": None}
    assert p.run_entry(outcome="succeeded", finished_at=1)["unit"] == {"kind": "bucket", "done": 14, "total": None}


def test_a_total_announced_for_one_unit_is_not_shown_for_another() -> None:
    p = _progress()
    p.set_units("mailbox", 0, 40)
    p.advance_units("user")
    assert p.snapshot()["unit"] == {"kind": "user", "done": 1, "total": None}


def test_short_pauses_are_not_reported_as_throttling() -> None:
    p = _progress()
    p.note_throttled(2)
    assert p.snapshot()["throttledUntil"] is None
    p.note_throttled(120)
    assert p.snapshot()["throttledUntil"] > get_epoch_timestamp_in_ms()


def test_a_closed_run_ignores_late_reports() -> None:
    p = _progress()
    p.close()
    p.note_record("r", ChangeKind.NEW)
    p.note_removed(3)
    assert p.counts()["found"] == 0 and p.removed == 0


def test_progress_is_only_visible_to_its_own_connector() -> None:
    token = set_current_sync_progress(_progress())
    try:
        assert current_sync_progress("c1") is not None
        assert current_sync_progress("kb-1") is None
    finally:
        reset_current_sync_progress(token)
    assert current_sync_progress() is None


def test_history_is_newest_first_and_capped() -> None:
    stored = None
    for i in range(SYNC_RUNS_KEPT + 3):
        stored = merged_run_history(stored, {"runId": f"r{i}"})
    runs = parse_run_history(stored)
    assert len(runs) == SYNC_RUNS_KEPT
    assert runs[0]["runId"] == f"r{SYNC_RUNS_KEPT + 2}"


def test_history_keeps_the_last_finished_full_run() -> None:
    stored: object = None
    for name, full, outcome in [
        ("old", True, "succeeded"), ("last", True, "succeeded"), ("stopped", True, "stopped"),
        *((f"q{i}", False, "succeeded") for i in range(SYNC_RUNS_KEPT * 2)),
    ]:
        stored = merged_run_history(stored, {"runId": name, "full": full, "outcome": outcome})
    names = [run["runId"] for run in parse_run_history(stored)]
    assert names == [*(f"q{i}" for i in range(SYNC_RUNS_KEPT * 2 - 1, SYNC_RUNS_KEPT, -1)), "last"]


def test_unreadable_history_reads_as_empty() -> None:
    assert parse_run_history("not json") == []
    assert parse_run_history(None) == []


# ---- failure reasons ------------------------------------------------------


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com/x?token=abc")
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(status, request=request))


class AtlassianQuotaExhausted(Exception):
    pass


class ZendeskAuthError(Exception):
    pass


def _named(name: str) -> Exception:
    return type(name, (Exception,), {})("boom")


@pytest.mark.parametrize(
    "exc, code",
    [
        (_http_error(401), "auth"),
        (_http_error(403), "permission"),
        (_http_error(429), "rate_limit"),
        (_http_error(503), "source_unavailable"),
        (AtlassianQuotaExhausted(), "rate_limit"),
        (ZendeskAuthError("nope"), "auth"),
        (TimeoutError(), "network"),
        (RuntimeError("invalid_grant: token has been expired or revoked"), "auth"),
        (RuntimeError("something odd"), "unknown"),
        # Whole words only: "Author" is not "Auth", and "ThreadError" holds no "ReadError".
        (_named("AuthorNotFoundError"), "not_found"),
        (_named("MailThreadError"), "unknown"),
        (RuntimeError("could not parse the sslcert option"), "unknown"),
    ],
)
def test_failures_are_classified(exc: BaseException, code: str) -> None:
    assert classify_sync_error(exc)["code"] == code


@pytest.mark.parametrize("status, code", [(401, "auth"), (403, "permission"), (404, "not_found")])
def test_a_refused_confluence_site_is_named_by_what_it_answered(status: int, code: str) -> None:
    exc = ReconnectRequiredError(f"Confluence refused the user list. {SITE_LISTING_REFUSALS[status]}")
    assert classify_sync_error(exc)["code"] == code


@pytest.mark.parametrize("message", [SIGN_IN_AGAIN, NOT_SIGNED_IN, RECONNECT_MESSAGE])
def test_a_connector_that_must_be_reconnected_says_so(message: str) -> None:
    assert classify_sync_error(ReconnectRequiredError(message))["code"] == "auth"


def test_a_code_the_error_states_itself_is_taken() -> None:
    """The connector that raised it knows more than its name says ("incomplete", here)."""
    error = type("DriveSyncIncomplete", (Exception,), {"sync_error_code": SyncErrorCode.PERMISSION})("turn on the scope")
    assert classify_sync_error(error) == {"code": "permission", "detail": "turn on the scope"}


def test_a_wrapped_error_is_classified_by_its_cause() -> None:
    try:
        try:
            raise _http_error(401)
        except httpx.HTTPStatusError as inner:
            raise RuntimeError("sync failed") from inner
    except RuntimeError as outer:
        assert classify_sync_error(outer)["code"] == "auth"


def test_the_stored_detail_carries_no_secrets() -> None:
    detail = classify_sync_error(
        RuntimeError(
            "GET https://api.example.com/v1/files?access_token=s3cr3t failed; "
            "refresh_token=abcd1234 Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig"
        )
    )["detail"]
    assert "s3cr3t" not in detail
    assert "abcd1234" not in detail
    assert "eyJhbGciOiJIUzI1NiJ9" not in detail


def test_a_short_bearer_token_is_scrubbed_too() -> None:
    detail = classify_sync_error(RuntimeError("Authorization: Bearer abc123def456 was refused"))["detail"]
    assert "abc123def456" not in detail


# ---- reading it back ------------------------------------------------------


def _doc(**fields) -> dict:
    return {"id": "c1", "status": AppStatus.SYNCING.value, **fields}


def test_a_snapshot_on_an_idle_connector_is_not_shown() -> None:
    snapshot = json.dumps({"runId": "r1", "lastActivityAt": get_epoch_timestamp_in_ms()})
    assert _live_run(_doc(status=AppStatus.IDLE.value, syncProgress=snapshot), get_epoch_timestamp_in_ms()) is None


def test_a_quiet_run_is_shown_as_stalled_unless_it_is_throttled() -> None:
    now = get_epoch_timestamp_in_ms()
    old = now - STALL_AFTER_MS - 1000
    quiet = _live_run(_doc(syncProgress=json.dumps({"runId": "r1", "lastActivityAt": old})), now)
    assert quiet["stalled"] is True
    waiting = _live_run(
        _doc(syncProgress=json.dumps({"runId": "r1", "lastActivityAt": old, "throttledUntil": now + 60_000})), now
    )
    assert waiting["stalled"] is False and waiting["throttledUntil"] == now + 60_000


async def _through_the_http_client(status: int) -> None:
    client = HTTPClient(token="t")
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(status)))
    await client.execute(HTTPRequest(method="GET", url="https://source.example/page"))


async def _through_the_graph_client(status: int) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(status))
    await SendReportHandler().send(httpx.Request("GET", "https://graph.microsoft.com/v1.0/users"), transport)


async def _through_the_google_client(status: int) -> None:
    answer = (httplib2.Response({"status": str(status)}), b"")
    with patch.object(httplib2.Http, "request", lambda *_a, **_k: answer):
        await asyncio.to_thread(SendSafeHttp().request, "https://www.googleapis.com/drive/v3/files")


@pytest.mark.parametrize("call", [_through_the_http_client, _through_the_graph_client, _through_the_google_client])
async def test_a_long_read_between_two_writes_is_not_a_stall_while_the_source_answers(call: Callable[[int], Awaitable[None]]) -> None:
    """A connector that saves pages in batches reads for many minutes with nothing to count."""
    quiet_since = get_epoch_timestamp_in_ms() - STALL_AFTER_MS - 1000
    progress = SyncProgress(connector_id="c1", run_id="r1", full=False, last_activity_at=quiet_since)
    token = set_current_sync_progress(progress)
    try:
        await call(503)
        assert progress.last_activity_at == quiet_since, "a source that only fails is not headway"
        await call(200)
        assert progress.last_activity_at > quiet_since + STALL_AFTER_MS
    finally:
        reset_current_sync_progress(token)
    await call(200)  # outside a sync there is nothing to tell


@pytest.mark.parametrize(("wait", "shown"), [("120", True), ("86400", True), ("2", False), (None, False)])
async def test_a_microsoft_throttle_shows_as_a_pause_and_not_as_a_silent_read(wait: str | None, shown: bool) -> None:
    progress = _progress()
    token = set_current_sync_progress(progress)
    answer = httpx.Response(429, headers={"Retry-After": wait} if wait else {})
    try:
        await SendReportHandler().send(
            httpx.Request("GET", "https://graph.microsoft.com/v1.0/users"), httpx.MockTransport(lambda _request: answer)
        )
    finally:
        reset_current_sync_progress(token)
    assert (progress.throttled_until is not None) is shown
    # The call asks again within five minutes, whatever Microsoft names: a day-long pause is not announced.
    assert (progress.throttled_until or 0) <= get_epoch_timestamp_in_ms() + 300_000


def test_an_expired_throttle_is_not_shown() -> None:
    now = get_epoch_timestamp_in_ms()
    run = _live_run(_doc(syncProgress=json.dumps({"runId": "r1", "lastActivityAt": now, "throttledUntil": now - 1})), now)
    assert run["throttledUntil"] is None


def test_no_estimate_until_the_speed_is_known() -> None:
    assert _indexing_summary({"QUEUED": 100}, indexed_recently=5)["etaSeconds"] is None
    summary = _indexing_summary({"QUEUED": 100}, indexed_recently=100)
    assert summary["etaSeconds"] == 600


def test_the_speed_is_measured_from_the_first_record_finished() -> None:
    """A minute into indexing, 60 finished is a record a second: over the whole window it read as six a minute,
    and the estimate was ten times too long."""
    assert _indexing_summary({"QUEUED": 600}, 60, span_ms=60_000)["etaSeconds"] == 600
    assert _indexing_summary({"QUEUED": 600}, 60, span_ms=20_000)["etaSeconds"] is None, "one burst is not the pace"
    assert _indexing_summary({"QUEUED": 600}, 60, span_ms=3_600_000)["etaSeconds"] == 6000, "never beyond the window"


async def test_the_view_measures_the_speed_from_the_first_finish_the_store_reports() -> None:
    gp = _graph_provider({"id": "c-speed", "status": "IDLE"})
    gp.has_records_indexed_since = AsyncMock(return_value=True)
    gp.count_connector_records_by_status = AsyncMock(return_value={"QUEUED": 600})
    gp.count_records_indexed_since = AsyncMock(return_value=(120, get_epoch_timestamp_in_ms() - 120_000))

    indexing = (await build_progress_view(gp, "o1", "c-speed"))["indexing"]
    assert indexing["indexedRecently"] == 120
    assert 590 <= indexing["etaSeconds"] <= 600


async def test_the_view_says_at_once_when_indexing_is_on_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    gp = _graph_provider({"id": "c-hold", "status": "IDLE"})
    gp.has_records_indexed_since = AsyncMock(return_value=True)
    gp.count_connector_records_by_status = AsyncMock(return_value={"QUEUED": 3})
    gp.count_records_indexed_since = AsyncMock(return_value=(0, None))
    held = AsyncMock(return_value=True)
    monkeypatch.setattr("app.connectors.core.sync.progress_view.work_held", held)

    assert (await build_progress_view(gp, "o1", "c-hold"))["indexing"]["onHold"] is True
    held.assert_awaited_once_with("o1", "c-hold", models=True)
    held.return_value = False
    assert (await build_progress_view(gp, "o1", "c-hold"))["indexing"]["onHold"] is False, "not read from the cached counts"


async def test_a_hold_that_cannot_be_asked_about_does_not_fail_the_view(monkeypatch: pytest.MonkeyPatch) -> None:
    gp = _graph_provider({"id": "c-hold-error", "status": "IDLE"})
    gp.has_records_indexed_since = AsyncMock(return_value=True)
    gp.count_connector_records_by_status = AsyncMock(return_value={"QUEUED": 3})
    gp.count_records_indexed_since = AsyncMock(return_value=(0, None))
    monkeypatch.setattr(
        "app.connectors.core.sync.progress_view.work_held", AsyncMock(side_effect=RuntimeError("plug-in broke"))
    )

    indexing = (await build_progress_view(gp, "o1", "c-hold-error"))["indexing"]

    assert indexing["onHold"] is False
    assert indexing["waiting"] == 3


async def test_a_hold_check_that_stalls_does_not_hold_up_the_view(monkeypatch: pytest.MonkeyPatch) -> None:
    gp = _graph_provider({"id": "c-hold-stall", "status": "IDLE"})
    gp.has_records_indexed_since = AsyncMock(return_value=True)
    gp.count_connector_records_by_status = AsyncMock(return_value={"QUEUED": 3})
    gp.count_records_indexed_since = AsyncMock(return_value=(0, None))
    cancelled = asyncio.Event()

    async def never_answers(*_args: object, **_kwargs: object) -> bool:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return True

    monkeypatch.setattr("app.connectors.core.sync.progress_view.work_held", never_answers)
    monkeypatch.setattr("app.connectors.core.sync.progress_view._ON_HOLD_TIMEOUT_S", 0.01)

    # The outer limit only turns a missing deadline into a failure instead of a hung run.
    view = await asyncio.wait_for(build_progress_view(gp, "o1", "c-hold-stall"), 30)

    assert view["indexing"]["onHold"] is False
    assert view["indexing"]["waiting"] == 3
    assert cancelled.is_set()


def test_queued_work_with_nothing_moving_is_waiting_in_line() -> None:
    assert _indexing_summary({"QUEUED": 10}, 0)["waitingInLine"] is True
    assert _indexing_summary({"QUEUED": 10, "IN_PROGRESS": 1}, 0)["waitingInLine"] is False


# ---- the runner -----------------------------------------------------------


def _graph_provider(doc: dict | None = None) -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=doc or {"id": "c1", "status": "SYNCING"})
    gp.has_records_indexed_since = AsyncMock(return_value=True)
    return gp


def _idle_write(gp: AsyncMock) -> dict:
    (idle,) = [c.args[2] for c in gp.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    return idle


def _connector(run_sync) -> MagicMock:
    connector = MagicMock()
    connector.run_sync = run_sync
    return connector


async def test_a_failed_run_leaves_its_reason_and_history_in_the_idle_write() -> None:
    gp = _graph_provider({"id": "c1", Keys.SYNC_RUNS: json.dumps([{"runId": "older"}])})

    async def run_sync() -> None:
        progress = current_sync_progress("c1")
        progress.note_record("a", ChangeKind.NEW)
        raise _http_error(401)

    with contextlib.suppress(httpx.HTTPStatusError):
        await run_sync_task(_connector(run_sync), "c1", gp, _LOG, trigger="manual", started_by="u1")

    idle = _idle_write(gp)
    assert idle[Keys.SYNC_PROGRESS] is None
    runs = parse_run_history(idle[Keys.SYNC_RUNS])
    assert [r["runId"] for r in runs][1:] == ["older"]
    assert runs[0]["outcome"] == "failed"
    assert runs[0]["trigger"] == "manual" and runs[0]["startedBy"] == "u1"
    assert runs[0]["counts"]["new"] == 1
    assert json.loads(idle[Keys.LAST_SYNC_ERROR])["code"] == "auth"


async def test_a_successful_run_clears_the_last_failure() -> None:
    gp = _graph_provider()

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    idle = _idle_write(gp)
    assert idle[Keys.LAST_SYNC_ERROR] is None
    assert parse_run_history(idle[Keys.SYNC_RUNS])[0]["outcome"] == "succeeded"


async def test_a_new_connector_is_marked_as_awaiting_its_first_sync() -> None:
    gp = _graph_provider({"id": "c1", "type": "DRIVE"})
    gp.has_records_indexed_since = AsyncMock(return_value=False)

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    assert any(c.args[2] == {Keys.AWAITING_FIRST_SYNC: True} for c in gp.update_node.await_args_list)


async def test_a_connector_with_indexed_content_is_not_announced_again() -> None:
    gp = _graph_provider({"id": "c1", "type": "DRIVE"})

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    assert not any(Keys.AWAITING_FIRST_SYNC in c.args[2] for c in gp.update_node.await_args_list)


# ---- after a restart ------------------------------------------------------


def test_a_run_cut_off_by_a_restart_becomes_a_failed_run_in_history() -> None:
    from app.connectors_main import interrupted_run_record

    snapshot = {"runId": "r9", "trigger": "schedule", "full": True, "startedAt": 1, "counts": {"found": 4}}
    fields = interrupted_run_record(
        {Keys.SYNC_PROGRESS: json.dumps(snapshot), Keys.SYNC_RUNS: json.dumps([{"runId": "r8"}])}, 99
    )
    runs = parse_run_history(fields[Keys.SYNC_RUNS])
    assert [r["runId"] for r in runs] == ["r9", "r8"]
    assert runs[0]["outcome"] == "failed" and runs[0]["error"]["code"] == "interrupted"
    assert runs[0]["counts"] == {"found": 4}
    assert fields[Keys.SYNC_PROGRESS] is None
    assert json.loads(fields[Keys.LAST_SYNC_ERROR])["code"] == "interrupted"


def test_a_restart_with_no_snapshot_only_clears_it() -> None:
    from app.connectors_main import interrupted_run_record

    assert interrupted_run_record({}, 99) == {Keys.SYNC_PROGRESS: None}


async def test_history_unread_at_the_start_is_read_again_before_the_idle_write() -> None:
    gp = _graph_provider()
    stored = {"id": "c1", "status": "SYNCING", Keys.SYNC_RUNS: json.dumps([{"runId": "older"}])}
    reads = iter([None])
    gp.get_document = AsyncMock(side_effect=lambda **_: next(reads, stored))

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    runs = parse_run_history(_idle_write(gp)[Keys.SYNC_RUNS])
    assert [r["runId"] for r in runs][1:] == ["older"]


async def test_history_that_cannot_be_read_is_left_alone_with_the_last_failure() -> None:
    """The card reads the latest run from the history, so the last error must not move without it."""
    gp = _graph_provider()
    stored = {"id": "c1", "status": "SYNCING"}
    reads = iter([None, None, None])  # the start's read of the flag, the run's read, the history's
    gp.get_document = AsyncMock(side_effect=lambda **_: next(reads, stored))

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    idle = _idle_write(gp)
    assert Keys.SYNC_RUNS not in idle and Keys.LAST_SYNC_ERROR not in idle
    assert idle[Keys.SYNC_PROGRESS] is None


async def test_a_history_re_read_that_hangs_still_ends_in_the_idle_write(monkeypatch) -> None:
    from app.connectors.core.sync import sync_runner

    monkeypatch.setattr(sync_runner, "_HISTORY_REREAD_TIMEOUT_S", 0.05)
    gp = _graph_provider()
    stored = {"id": "c1", "status": "SYNCING"}
    calls = 0

    async def get_document(**_: object) -> dict | None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return None
        if calls == 3:
            await asyncio.Event().wait()
        return stored

    gp.get_document = AsyncMock(side_effect=get_document)

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    idle = _idle_write(gp)
    assert Keys.SYNC_RUNS not in idle and Keys.LAST_SYNC_ERROR not in idle


async def test_live_progress_is_written_only_while_the_doc_is_this_runs() -> None:
    gp = _graph_provider({"id": "c1", "status": "SYNCING", Keys.LAST_SYNC_STARTED_AT: 1234})

    async def run_sync() -> None:
        current_sync_progress("c1").note_record("a", ChangeKind.NEW)
        await asyncio.sleep(0.05)

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    writes = [c for c in gp.update_node_fields_if_match.await_args_list if Keys.SYNC_PROGRESS in c.args[2]]
    expected = {"status": AppStatus.SYNCING.value, Keys.LAST_SYNC_STARTED_AT: 1234}
    assert writes and all(c.args[3] == expected for c in writes)


@pytest.mark.parametrize(("runs", "has_content", "expected"), [
    (None, True, True),
    (None, False, False),
    (json.dumps([{"runId": "r1", "outcome": "succeeded"}]), False, True),
])
async def test_content_synced_before_history_was_kept_is_reported(
    runs: str | None, has_content: bool, expected: bool
) -> None:
    """An upgraded install has content but no runs; it must not read as never synced."""
    connector_id = f"c-content-{runs is None}-{has_content}"
    gp = _graph_provider({"id": connector_id, "status": "IDLE", Keys.SYNC_RUNS: runs})
    gp.has_records_indexed_since = AsyncMock(return_value=has_content)
    gp.count_connector_records_by_status = AsyncMock(return_value={})
    gp.count_records_indexed_since = AsyncMock(return_value=(0, None))

    view = await build_progress_view(gp, "o1", connector_id)
    assert view["hasSearchableContent"] is expected
    if runs:
        gp.has_records_indexed_since.assert_not_awaited()


def _failed_start_write(gp: AsyncMock) -> tuple[dict, dict]:
    (call,) = gp.update_node_fields_if_match.await_args_list
    return call.args[2], call.args[3]


async def test_a_sync_that_could_not_start_is_a_failed_run_with_its_reason() -> None:
    """An expired sign-in fails init, so no run ever starts; the card must still say why."""
    good = json.dumps([{"runId": "r0", "outcome": "succeeded", "counts": {"found": 9}}])
    gp = _graph_provider({"id": "c1", "status": "IDLE", Keys.SYNC_RUNS: good})
    await record_failed_start(gp, _LOG, "c1", _http_error(401), trigger="schedule")

    written, expected = _failed_start_write(gp)
    runs = json.loads(written[Keys.SYNC_RUNS])
    assert [r["outcome"] for r in runs] == ["failed", "succeeded"]
    assert runs[0]["trigger"] == "schedule" and runs[0]["error"]["code"] == "auth"
    assert json.loads(written[Keys.LAST_SYNC_ERROR])["code"] == "auth"
    assert expected == {"status": "IDLE", Keys.SYNC_RUNS: good}


async def test_the_same_failed_start_again_replaces_its_entry() -> None:
    """Retries of a failing init must not push the real runs out of the history."""
    earlier = json.dumps([
        {"runId": "f1", "outcome": "failed", "error": {"code": "auth"}, "counts": {"found": 0}},
        {"runId": "r0", "outcome": "succeeded", "counts": {"found": 9}},
    ])
    gp = _graph_provider({"id": "c1", "status": "IDLE", Keys.SYNC_RUNS: earlier})
    await record_failed_start(gp, _LOG, "c1", _http_error(401), trigger="startup")

    runs = json.loads(_failed_start_write(gp)[0][Keys.SYNC_RUNS])
    assert [(r["runId"], r["outcome"]) for r in runs] == [("f1", "failed"), ("r0", "succeeded")]


@pytest.mark.parametrize("status", ["SYNCING", "DELETING"])
async def test_a_failed_start_leaves_a_running_or_departing_connector_alone(status: str) -> None:
    gp = _graph_provider({"id": "c1", "status": status})
    await record_failed_start(gp, _LOG, "c1", RuntimeError("x"), trigger="schedule")
    gp.update_node_fields_if_match.assert_not_awaited()


async def test_recording_a_failed_start_never_raises() -> None:
    gp = _graph_provider()
    gp.get_document = AsyncMock(side_effect=RuntimeError("db down"))
    await record_failed_start(gp, _LOG, "c1", None, trigger="startup")


# ---- first sync ready -----------------------------------------------------


def _watch_provider(app: dict, pending: dict, claimed: bool = True) -> AsyncMock:
    gp = AsyncMock()
    gp.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    gp.get_org_apps = AsyncMock(return_value=[app])
    gp.count_connector_records_by_status = AsyncMock(side_effect=[pending, {"COMPLETED": 1200}])
    gp.update_node_fields_if_match = AsyncMock(return_value=claimed)
    return gp


def _ready_app(**fields) -> dict:
    return {
        "_key": "c1", "name": "Drive", "type": "DRIVE", "isActive": True, "status": "IDLE",
        "createdBy": "u1", "lastSyncedBy": "u2",
        Keys.AWAITING_FIRST_SYNC: True, Keys.LAST_SYNC_OUTCOME: "succeeded", **fields,
    }


async def test_a_first_sync_is_announced_once_everything_is_searchable() -> None:
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp = _watch_provider(_ready_app(), {})
    notifications = AsyncMock()
    assert await check_first_syncs(gp, notifications, _LOG) == ["c1"]
    sent = notifications.publish_notification.await_args.kwargs
    assert sent["recipient_user_ids"] == ["u1", "u2"]
    assert "1,200" in sent["message"]


async def test_a_source_its_client_has_sent_nothing_to_is_announced_only_once_its_files_are_indexed() -> None:
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    empty, notifications = json.dumps({Keys.NOTHING_SENT_YET: True}), AsyncMock()
    gp = _watch_provider(_ready_app(name="shop", **{Keys.LAST_SYNC_SUMMARY: empty}), {})
    assert await check_first_syncs(gp, notifications, _LOG) == []
    gp.update_node_fields_if_match.assert_not_awaited()  # still "being set up"
    notifications.publish_notification.assert_not_awaited()

    # The files arrive: the next run has no such summary. First they are indexed, then it is announced.
    arrived = _ready_app(name="shop", **{Keys.LAST_SYNC_SUMMARY: None})
    assert await check_first_syncs(_watch_provider(arrived, {"QUEUED": 3}), notifications, _LOG) == []
    assert await check_first_syncs(_watch_provider(arrived, {}), notifications, _LOG) == ["c1"]
    sent = notifications.publish_notification.await_args.kwargs
    assert sent["title"] == "shop is ready"
    assert sent["message"] == "1,200 items from shop are now searchable."


async def test_a_finished_first_sync_with_nothing_searchable_is_still_announced() -> None:
    """Another connector that finds nothing, or pushed files that all failed: nobody waits without a word."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp, notifications = _watch_provider(_ready_app(), {}), AsyncMock()
    gp.count_connector_records_by_status = AsyncMock(return_value={})
    assert await check_first_syncs(gp, notifications, _LOG) == ["c1"]
    assert "found nothing to make searchable" in notifications.publish_notification.await_args.kwargs["message"]


async def test_a_limited_connector_is_announced_to_its_creator_only() -> None:
    """Nobody else can search it, so nobody else is told that it is searchable."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp, notifications = _watch_provider(_ready_app(accessLimit="CREATOR"), {}), AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "key-1"})
    gp.get_gated_apps = AsyncMock(return_value=[{"_key": "c1"}])
    assert await check_first_syncs(gp, notifications, _LOG) == ["c1"]
    sent = notifications.publish_notification.await_args.kwargs
    assert sent["recipient_user_ids"] == ["u1"]
    assert "1,200 items from Drive are now searchable" in sent["message"]
    gp.get_user_by_user_id.assert_awaited_once_with("u1", raise_on_error=True, org_id="org-1")
    gp.get_gated_apps.assert_awaited_once_with("key-1", "org-1")


@pytest.mark.parametrize("broken", ["get_user_by_user_id", "get_gated_apps"])
async def test_a_limited_connector_is_not_announced_while_its_creators_access_cannot_be_read(broken: str) -> None:
    """A store that cannot answer is not a creator who cannot open it: the next check asks again."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp, notifications = _watch_provider(_ready_app(accessLimit="CREATOR"), {}), AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "key-1"})
    gp.get_gated_apps = AsyncMock(return_value=[{"_key": "c1"}])
    # As the stores do: the soft reads answer nothing on a failure, the strict ones raise.
    gp.get_app_creator_user = AsyncMock(return_value=None)
    gp.get_user_apps = AsyncMock(return_value=[])
    getattr(gp, broken).side_effect = RuntimeError("the store is down")
    assert await check_first_syncs(gp, notifications, _LOG) == []
    gp.update_node_fields_if_match.assert_not_awaited()
    notifications.publish_notification.assert_not_awaited()


@pytest.mark.parametrize("creator", [{"_key": "key-1"}, None])
async def test_a_limited_connector_its_creator_cannot_open_is_not_called_searchable(creator: dict | None) -> None:
    """First synced without a licence: no one was linked, so the content is hidden from the creator too."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp, notifications = _watch_provider(_ready_app(accessLimit="CREATOR"), {}), AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value=creator)
    gp.get_gated_apps = AsyncMock(return_value=[{"_key": "another"}])
    assert await check_first_syncs(gp, notifications, _LOG) == ["c1"]
    sent = notifications.publish_notification.await_args.kwargs
    assert "searchable" not in sent["message"]
    assert "license key" in sent["message"]
    assert sent["payload"]["searchable"] == 0


async def test_the_watch_reads_each_org_under_that_org() -> None:
    """The watch starts with no org bound; a store that reads one org at a time refuses any read without one."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs
    from app.core.org_context import current_or_system, current_org_id

    seen: list[tuple[str, str | None]] = []
    gp = _watch_provider(_ready_app(), {})

    async def orgs(**_: object) -> list[dict]:
        seen.append(("orgs", current_or_system().kind))
        return [{"_key": "org-1"}]

    async def apps(org_id: str) -> list[dict]:
        seen.append(("apps", current_org_id()))
        return [_ready_app()]

    async def counts(connector_id: str, statuses: list[str]) -> dict:
        seen.append(("counts", current_org_id()))
        return {} if "QUEUED" in statuses else {"COMPLETED": 3}

    gp.get_all_orgs, gp.get_org_apps, gp.count_connector_records_by_status = orgs, apps, counts
    assert await check_first_syncs(gp, AsyncMock(), _LOG) == ["c1"]
    assert seen == [("orgs", "system"), ("apps", "org-1"), ("counts", "org-1"), ("counts", "org-1")]


async def test_a_notice_the_broker_refused_is_tried_again() -> None:
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp = _watch_provider(_ready_app(), {})
    notifications = AsyncMock()
    notifications.publish_notification = AsyncMock(return_value=False)
    assert await check_first_syncs(gp, notifications, _LOG) == []
    claim, give_back = gp.update_node_fields_if_match.await_args_list
    assert give_back.args[2] == {Keys.AWAITING_FIRST_SYNC: True, Keys.READY_AT: None}
    assert give_back.args[3] == {Keys.AWAITING_FIRST_SYNC: False}


@pytest.mark.parametrize(
    "app, pending, claimed",
    [
        (_ready_app(), {"QUEUED": 3}, True),
        (_ready_app(status="SYNCING"), {}, True),
        (_ready_app(**{Keys.LAST_SYNC_OUTCOME: "failed"}), {}, True),
        (_ready_app(isActive=False), {}, True),
        (_ready_app(), {}, False),
    ],
)
async def test_no_announcement_while_not_ready_or_already_claimed(app: dict, pending: dict, claimed: bool) -> None:
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    notifications = AsyncMock()
    assert await check_first_syncs(_watch_provider(app, pending, claimed), notifications, _LOG) == []
    notifications.publish_notification.assert_not_awaited()


# ---- why records are not searchable ---------------------------------------


def test_stats_group_unsearchable_records_by_reason() -> None:
    from app.services.graph_db.common.utils import build_connector_stats_response

    rows = [
        {"recordType": "FILE", "indexingStatus": "FAILED", "reason": "Too large", "cnt": 2},
        {"recordType": "MAIL", "indexingStatus": "FAILED", "reason": "Too large", "cnt": 3},
        {"recordType": "FILE", "indexingStatus": "EMPTY", "reason": None, "cnt": 1},
        {"recordType": "FILE", "indexingStatus": "COMPLETED", "reason": None, "cnt": 9},
    ]
    result = build_connector_stats_response(rows, ["FAILED", "EMPTY", "COMPLETED"], "o", "c")
    assert result["byReason"] == [
        {"indexingStatus": "FAILED", "reason": "Too large", "count": 5},
        {"indexingStatus": "EMPTY", "reason": None, "count": 1},
    ]
    assert result["stats"]["total"] == 15

    # Counts that keep no reason (PostgreSQL's stored counts) take the reasons from their own rows; the totals stay the counts'.
    kept = [{k: v for k, v in row.items() if k != "reason"} for row in rows]
    reasons = [{"indexingStatus": "FAILED", "reason": "Too large", "cnt": 5}, {"indexingStatus": "EMPTY", "reason": "Empty", "cnt": 1},
               {"indexingStatus": "COMPLETED", "reason": "not reasoned", "cnt": 9}]
    result = build_connector_stats_response(kept, ["FAILED", "EMPTY", "COMPLETED"], "o", "c", reasons=reasons)
    assert result["byReason"] == [
        {"indexingStatus": "FAILED", "reason": "Too large", "count": 5},
        {"indexingStatus": "EMPTY", "reason": "Empty", "count": 1},
    ]
    assert result["stats"]["total"] == 15


# ---- every way a run can end ----------------------------------------------


@pytest.mark.parametrize("outcome", list(SyncRunOutcome))
def test_every_way_a_run_can_end_is_decided(outcome: SyncRunOutcome) -> None:
    """An outcome added later ("partial" was) must be placed on purpose, not fall through as nothing."""
    record = _run_record(
        _progress(), outcome, "[]", error={"code": "auth", "detail": None}, skip_code=None, started_by=None
    )
    entry = parse_run_history(record[Keys.SYNC_RUNS])[0]
    assert entry["outcome"] == outcome.value
    assert ("error" in entry) == (outcome is SyncRunOutcome.FAILED)
    assert record[Keys.SYNC_PROGRESS] is None
    if outcome is SyncRunOutcome.FAILED:
        assert json.loads(record[Keys.LAST_SYNC_ERROR])["code"] == "auth"
    elif outcome in (SyncRunOutcome.SUCCEEDED, SyncRunOutcome.PARTIAL):
        # The run reached the end, so the source works: an older failure no longer stands.
        assert record[Keys.LAST_SYNC_ERROR] is None
    else:
        assert outcome in (SyncRunOutcome.STOPPED, SyncRunOutcome.SKIPPED)
        assert Keys.LAST_SYNC_ERROR not in record


@pytest.mark.parametrize("outcome", list(SyncRunOutcome))
async def test_a_first_sync_is_ready_once_a_run_has_read_the_source_to_the_end(outcome: SyncRunOutcome) -> None:
    """A source that always skips some part ends "partial" every time; it must not stay "being set up" for good."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    gp = _watch_provider(_ready_app(**{Keys.LAST_SYNC_OUTCOME: outcome.value}), {})
    ready = await check_first_syncs(gp, AsyncMock(), _LOG)
    assert (ready == ["c1"]) == (outcome in (SyncRunOutcome.SUCCEEDED, SyncRunOutcome.PARTIAL))


async def test_a_partial_first_sync_waits_for_the_full_sync_it_is_owed() -> None:
    """A clean-up that failed leaves what the source dropped still linked; the full sync owed for it decides."""
    from app.connectors.core.sync.first_sync_watch import check_first_syncs

    owed = _ready_app(**{Keys.LAST_SYNC_OUTCOME: "partial", Keys.PENDING_FULL_SYNC: True})
    gp = _watch_provider(owed, {})
    assert await check_first_syncs(gp, AsyncMock(), _LOG) == []
    gp.update_node_fields_if_match.assert_not_awaited()


# ---- whose failure it is --------------------------------------------------


def test_a_failure_of_our_own_store_is_not_blamed_on_the_source() -> None:
    import asyncpg
    import redis.exceptions
    from neo4j.exceptions import ServiceUnavailable

    from app.core.db.errors import ConnectionLost, DbTimeout
    from app.exceptions.graph_db_exceptions import (
        GraphQueryError,
        GraphUnavailableError,
        Neo4jUnavailableError,
    )

    wrapped_driver_error = GraphQueryError("records.upsert failed")
    wrapped_driver_error.__cause__ = asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
    ours = (
        ServiceUnavailable("Couldn't connect to neo4j:7687"),
        redis.exceptions.ConnectionError("Error 111 connecting to redis:6379. Connection refused."),
        Neo4jUnavailableError("Neo4j is unavailable"),
        GraphUnavailableError("the graph store is unavailable"),
        wrapped_driver_error,
        ConnectionLost("the graph store's connection went away", retry_safe=False),
        DbTimeout("a statement timed out"),
    )
    for exc in ours:
        assert classify_sync_error(exc)["code"] == "unknown"
        try:
            raise RuntimeError("could not save the batch") from exc
        except RuntimeError as wrapped:
            assert classify_sync_error(wrapped)["code"] == "unknown"


def test_the_source_s_failure_is_still_read_when_a_store_error_follows_it() -> None:
    from neo4j.exceptions import ServiceUnavailable

    try:
        try:
            raise ServiceUnavailable("neo4j is down")
        except ServiceUnavailable as inner:
            raise _http_error(401) from inner
    except httpx.HTTPStatusError as outer:
        assert classify_sync_error(outer)["code"] == "auth"


@pytest.mark.parametrize(
    "message",
    [
        "Saved 500 of 900 records",
        "Expected 401 rows, got 400",
        "Could not write permission edges for 403 records",
        "429 files were left out",
    ],
)
def test_a_count_or_our_own_wording_is_not_read_as_a_status(message: str) -> None:
    assert classify_sync_error(RuntimeError(message))["code"] == "unknown"


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("HTTP 401", "auth"),
        ("401 Unauthorized", "auth"),
        ("status code 403", "permission"),
        ("The caller does not have permission", "permission"),
        ("Insufficient Permission", "permission"),
        ("Error 429: slow down", "rate_limit"),
        ("Request failed with status code 500", "source_unavailable"),
        ("503 Service Unavailable", "source_unavailable"),
    ],
)
def test_a_status_the_message_names_is_read(message: str, code: str) -> None:
    assert classify_sync_error(RuntimeError(message))["code"] == code


def test_an_error_that_cannot_be_printed_is_still_classified() -> None:
    class Unprintable(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    assert classify_sync_error(Unprintable()) == {"code": "unknown", "detail": None}


def test_an_error_that_causes_itself_ends() -> None:
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first
    assert classify_sync_error(first)["code"] == "unknown"


# ---- several things at once -----------------------------------------------


async def test_two_connectors_syncing_at_once_keep_their_own_counts() -> None:
    gps = {cid: _graph_provider({"id": cid, "status": "SYNCING"}) for cid in ("c1", "c2")}

    async def sync(cid: str, other: str, records: int) -> None:
        async def run_sync() -> None:
            for i in range(records):
                current_sync_progress(cid).note_record(f"{cid}-{i}", ChangeKind.NEW)
                await asyncio.sleep(0)
            assert current_sync_progress(other) is None

        await run_sync_task(_connector(run_sync), cid, gps[cid], _LOG)

    await asyncio.gather(sync("c1", "c2", 3), sync("c2", "c1", 5))
    found = {cid: parse_run_history(_idle_write(gp)[Keys.SYNC_RUNS])[0]["counts"]["new"] for cid, gp in gps.items()}
    assert found == {"c1": 3, "c2": 5}


async def test_work_a_connector_fans_out_counts_into_its_own_run() -> None:
    gp = _graph_provider()

    async def run_sync() -> None:
        async def one(i: int) -> None:
            current_sync_progress("c1").note_record(f"task-{i}", ChangeKind.NEW)

        await asyncio.gather(*(one(i) for i in range(4)))
        await asyncio.to_thread(lambda: current_sync_progress("c1").note_record("thread", ChangeKind.NEW))

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    assert parse_run_history(_idle_write(gp)[Keys.SYNC_RUNS])[0]["counts"]["new"] == 5


async def test_a_task_that_outlives_its_run_reports_into_nothing() -> None:
    gp = _graph_provider()
    release = asyncio.Event()
    seen: list[object] = []
    stragglers: list[asyncio.Task] = []

    async def run_sync() -> None:
        async def straggler() -> None:
            await release.wait()
            seen.append(current_sync_progress("c1"))

        stragglers.append(asyncio.create_task(straggler()))

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    release.set()
    await stragglers[0]
    assert seen == [None]


async def test_a_store_that_refuses_progress_writes_does_not_fail_the_sync() -> None:
    gp = _graph_provider()
    gp.update_node_fields_if_match = AsyncMock(side_effect=RuntimeError("store down"))

    async def run_sync() -> None:
        current_sync_progress("c1").note_record("a", ChangeKind.NEW)
        await asyncio.sleep(0.05)

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    run = parse_run_history(_idle_write(gp)[Keys.SYNC_RUNS])[0]
    assert (run["outcome"], run["counts"]["new"]) == ("succeeded", 1)


async def test_a_progress_write_in_flight_when_the_run_ends_is_let_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancel there closes the store's connection under the write, and the Neo4j server logs an error for it."""
    gp = _graph_provider()
    began, answer, ended = asyncio.Event(), asyncio.Event(), []
    wait = asyncio.wait

    async def wait_for_the_writer(tasks: set[asyncio.Task], **kwargs: object) -> object:
        # The store answers only once the runner waits for the writer, so the write is in flight when the run ends.
        if any(getattr(t, "get_name", str)() == "sync_progress_c1" for t in tasks):
            answer.set()
        return await wait(tasks, **kwargs)

    monkeypatch.setattr(asyncio, "wait", wait_for_the_writer)

    async def write(*args: object, **_: object) -> bool:
        if Keys.SYNC_PROGRESS in args[2]:
            began.set()
            try:
                await answer.wait()
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise
            ended.append("answered")
        return True

    gp.update_node_fields_if_match = AsyncMock(side_effect=write)
    gp.update_node = AsyncMock(side_effect=lambda *a, **_: ended.append("idle") if a[2].get("status") == AppStatus.IDLE.value else None)

    async def run_sync() -> None:
        await began.wait()

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG)
    assert ended == ["answered", "idle"]


async def test_a_progress_write_the_store_never_answers_does_not_hold_up_the_idle_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.sync import sync_runner

    monkeypatch.setattr(sync_runner, "_PROGRESS_WRITER_STOP_TIMEOUT_S", 0.05)
    gp = _graph_provider()
    began, cancelled = asyncio.Event(), asyncio.Event()

    async def write(*args: object, **_: object) -> bool:
        if Keys.SYNC_PROGRESS in args[2]:
            began.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return True

    gp.update_node_fields_if_match = AsyncMock(side_effect=write)

    async def run_sync() -> None:
        await began.wait()

    # Not wait_for: its cancel would end the runner's wait too, and hide a wait without a bound.
    run = asyncio.create_task(run_sync_task(_connector(run_sync), "c1", gp, _LOG))
    done, _ = await asyncio.wait({run}, timeout=SETTLE_S)
    if not done:
        run.cancel()
    assert done, "the run waited on a write the store never answered"
    await run
    assert _idle_write(gp)
    await settle(cancelled.wait())


# ---- what is read back ----------------------------------------------------


def _counting_provider(doc: dict) -> AsyncMock:
    gp = _graph_provider(doc)
    gp.count_connector_records_by_status = AsyncMock(return_value={})
    gp.count_records_indexed_since = AsyncMock(return_value=(0, None))
    return gp


async def test_garbage_left_in_the_progress_fields_does_not_break_the_answer() -> None:
    gp = _counting_provider({
        "id": "garbage-1", "status": "SYNCING", "isActive": True,
        Keys.SYNC_PROGRESS: "{not json", Keys.SYNC_RUNS: '{"a": 1}', Keys.LAST_SYNC_ERROR: "[]",
    })
    view = await build_progress_view(gp, "org-1", "garbage-1")
    assert (view["run"], view["recentRuns"], view["lastRun"], view["lastError"]) == (None, [], None, None)
    assert view["status"] == "SYNCING"


async def test_many_viewers_at_once_cost_one_count() -> None:
    gp = _counting_provider({"id": "many-1", "status": "IDLE", "isActive": True, Keys.SYNC_RUNS: "[]"})
    views = await asyncio.gather(*(build_progress_view(gp, "org-1", "many-1") for _ in range(25)))
    assert len(views) == 25
    assert gp.count_connector_records_by_status.await_count == 1


async def test_a_run_that_just_ended_is_not_read_with_a_count_from_before_its_last_items() -> None:
    doc = {"id": "ended-1", "status": "SYNCING", "isActive": True, Keys.SYNC_RUNS: "[]"}
    gp = _counting_provider(doc)
    assert (await build_progress_view(gp, "org-1", "ended-1"))["indexing"]["waiting"] == 0
    doc.update({"status": "IDLE", Keys.SYNC_RUNS: json.dumps([{"runId": "r1", "outcome": "succeeded", "finishedAt": 1}])})
    gp.count_connector_records_by_status.return_value = {ProgressStatus.QUEUED.value: 13}
    assert (await build_progress_view(gp, "org-1", "ended-1"))["indexing"]["waiting"] == 13


def test_a_run_that_just_left_a_long_pause_is_not_stalled() -> None:
    now = get_epoch_timestamp_in_ms()
    old = now - STALL_AFTER_MS - 1000
    run = _live_run(
        _doc(syncProgress=json.dumps({"runId": "r1", "lastActivityAt": old, "throttledUntil": now - 5_000})), now
    )
    assert (run["stalled"], run["throttledUntil"]) == (False, None)
    much_later = _live_run(
        _doc(syncProgress=json.dumps({"runId": "r1", "lastActivityAt": old, "throttledUntil": old + 1})), now
    )
    assert much_later["stalled"] is True


# ---- what a connector may hand over ---------------------------------------


def test_past_the_dedupe_limit_counts_go_on_and_say_they_are_approximate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_progress_module, "_DEDUPE_LIMIT", 3)
    p = _progress()
    for i in range(5):
        p.note_record(f"file-{i}", ChangeKind.NEW)
    assert (p.new, p.approximate) == (5, True)
    assert p.snapshot()["approximate"] is True


def test_odd_reports_from_a_connector_are_tamed_not_raised() -> None:
    p = _progress()
    p.set_units("mailbox", -4, -1)
    assert (p.units_done, p.units_total) == (0, 0)
    p.advance_units("site")
    assert (p.unit_kind, p.units_done, p.units_total) == ("site", 1, None), "the mailboxes' total is not the sites'"
    p.note_removed(0)
    p.note_removed(-3)
    p.note_filtered("date", 0)
    p.note_containers([])
    p.note_containers([None, ""])
    p.note_record(None, ChangeKind.NEW)
    p.note_record("", ChangeKind.NEW)
    assert p.counts() == {"found": 0, "new": 0, "changed": 0, "unchanged": 0, "removedCounted": 0, "filtered": 0, "containers": 0}
    json.dumps(p.snapshot())


def test_a_connector_outside_a_run_reports_into_nothing() -> None:
    from app.connectors.core.sync.sync_progress import (
        NO_PROGRESS,
        report_filtered,
        report_throttled,
    )

    assert current_sync_progress("c1") is None
    report_throttled(60)
    report_filtered("date", 3)
    NO_PROGRESS.set_units("mailbox", 1, 2)
    NO_PROGRESS.advance_units("mailbox")
    NO_PROGRESS.note_filtered("date")
    NO_PROGRESS.note_throttled(60)


def _handed_over(record_id: str = "r1", revision: str = "v1", **fields) -> SimpleNamespace:
    return SimpleNamespace(**{
        "id": record_id, "connector_id": "c1", "external_revision_id": revision,
        "is_placeholder": False, "is_internal": False, "is_file": True, "record_name": "Report", **fields,
    })


@pytest.mark.parametrize(
    ("record", "stored", "restored", "content_changed", "counted"),
    [
        (_handed_over(), None, False, False, {"new": 1}),
        (_handed_over(), _handed_over(), False, False, {"unchanged": 1}),
        (_handed_over(revision="v2"), _handed_over(), False, False, {"changed": 1}),
        (_handed_over(record_name="Report 2"), _handed_over(), False, False, {"changed": 1}),
        (_handed_over(), _handed_over(), False, True, {"changed": 1}),
        (_handed_over(), _handed_over(), True, False, {"new": 1}),
        (_handed_over(revision="v2"), _handed_over(is_placeholder=True), False, True, {"new": 1}),
        (_handed_over(is_file=False), None, False, False, {}),
        (_handed_over(is_placeholder=True), None, False, False, {}),
        (_handed_over(is_internal=True), None, False, False, {}),
        (_handed_over(connector_id="another-connector"), None, False, False, {}),
    ],
    ids=["new", "unchanged", "new revision", "new name", "content update", "back from trash", "over its placeholder", "folder", "placeholder",
         "internal", "another connector's record"],
)
def test_the_processor_counts_what_the_stats_count(
    record: SimpleNamespace, stored: SimpleNamespace | None, restored: bool, content_changed: bool, counted: dict,
) -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    progress = _progress()
    token = set_current_sync_progress(progress)
    try:
        DataSourceEntitiesProcessor._note_sync_progress(
            MagicMock(), record, stored, restored_from_trash=restored, content_changed=content_changed
        )
    finally:
        reset_current_sync_progress(token)
    expected = {"new": 0, "changed": 0, "unchanged": 0, **counted}
    assert {k: progress.counts()[k] for k in expected} == expected
    assert progress.counts()["found"] == sum(counted.values())


def test_every_connector_that_announces_a_unit_also_advances_it() -> None:
    """A unit that is announced and never advanced reads "0 of 12" for the whole sync.

    The calls sit in each connector's own loop, where a merge can drop one half without any test of that connector noticing.
    """
    import re
    from pathlib import Path

    import app.connectors.sources as sources

    call = re.compile(r'progress\.(set_units|advance_units)\(\s*"([a-z_]+)"')
    announced: dict[str, set[str]] = {}
    advanced: dict[str, set[str]] = {}
    for path in Path(sources.__path__[0]).rglob("*.py"):
        for verb, kind in call.findall(path.read_text()):
            (announced if verb == "set_units" else advanced).setdefault(str(path), set()).add(kind)
    assert len(announced) >= 20
    assert {path: kinds - advanced.get(path, set()) for path, kinds in announced.items() if kinds - advanced.get(path, set())} == {}
    assert {path: kinds - announced.get(path, set()) for path, kinds in advanced.items() if kinds - announced.get(path, set())} == {}
