"""A copy that cannot be settled is read again after a wait that doubles with how long it has owed, at most a day, and is given up (SKIPPED
with a reason, or the entity marker removed) once it has owed for a week: no copy is re-armed for ever. A legacy twin whose classification is
IN_PROGRESS counts as still to finish however long it has run (nothing stamps the run while it works; recovery re-queues a dead one), so the copy
waits on it until the twin ends or the week is over."""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.pipeline.followers import (
    OWED_GIVE_UP_MS,
    OWED_RETRY_CAP_MS,
    OWED_UNSETTLED,
    FollowerEnrichment,
    RevisionState,
    SettleResult,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    OWED_SINCE_FIELD,
    copy_enrichment_fields,
)

HOUR = 3_600_000
NOW = 100 * 24 * HOUR


class _Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> int:
        return self.now


def _row(stage: str = "classify", **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    marker, due = ("classifyOwed", "classifyOwedDueAt") if stage == "classify" else ("entitiesOwed", "entitiesOwedDueAt")
    return {
        "id": "copy", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED",
        "extractionStatus": "NOT_STARTED", marker: True, due: NOW, OWED_SINCE_FIELD: NOW, **fields,
    }


def _graph(docs: dict[str, dict[str, Any]] | None = None) -> MagicMock:
    docs = docs or {}
    graph = MagicMock()
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=sorted(docs))
    graph.get_document = AsyncMock(side_effect=lambda key, *a, **k: docs.get(key))
    graph.copy_document_relationships = AsyncMock(side_effect=RuntimeError("poison"))
    graph.settle_owed_copy = AsyncMock(return_value=True)
    graph.set_owed_due_time = AsyncMock(return_value=True)
    return graph


def _enrichment(graph: MagicMock, clock: _Clock) -> FollowerEnrichment:
    return FollowerEnrichment(graph, MagicMock(), lambda _job: None, logger=logging.getLogger("backoff-unit"), clock_ms=clock)  # type: ignore[arg-type]


def _poisoned(stage: str = "classify") -> tuple[MagicMock, FollowerEnrichment, _Clock]:
    """A recorded revision whose settle raises on every try."""
    clock = _Clock()
    graph = _graph()
    enrichment = _enrichment(graph, clock)
    enrichment.settle = AsyncMock(side_effect=RuntimeError("poison"))  # type: ignore[method-assign]
    return graph, enrichment, clock


def test_the_attach_writes_when_the_copy_began_to_owe() -> None:
    fields = copy_enrichment_fields("COMPLETED", {"extractionStatus": "QUEUED", "contentRev": "r1"}, 1234, entities_owed=True)
    assert fields[OWED_SINCE_FIELD] == 1234
    narrow = copy_enrichment_fields("COMPLETED", {"extractionStatus": "QUEUED"}, 1234, owed_markers=False)
    assert OWED_SINCE_FIELD not in narrow, "nothing owed, nothing to date"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owed_for", "wait"),
    [(60_000, DUPLICATE_RECONCILE_GRACE_MS), (3 * HOUR, 3 * HOUR), (3 * 24 * HOUR, OWED_RETRY_CAP_MS)],
    ids=["young-grace", "doubles", "capped-at-a-day"],
)
async def test_a_failed_settle_waits_as_long_as_the_copy_has_owed(owed_for: int, wait: int) -> None:
    graph, enrichment, clock = _poisoned()
    row = _row(**{OWED_SINCE_FIELD: NOW - owed_for})
    assert await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=True)) is SettleResult.SKIPPED_NOOP
    assert graph.set_owed_due_time.await_args.args[:4] == ("copy", "r1", "classify", clock.now + wait)


@pytest.mark.asyncio
async def test_a_copy_with_no_owed_since_dates_its_wait_from_its_attach() -> None:
    graph, enrichment, clock = _poisoned()
    row = _row(**{OWED_SINCE_FIELD: None, "lastIndexTimestamp": NOW - 5 * HOUR})
    await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=True))
    assert graph.set_owed_due_time.await_args.args[3] == clock.now + 5 * HOUR


@pytest.mark.asyncio
async def test_a_classification_owed_for_a_week_is_given_up_skipped_with_its_reason(caplog: pytest.LogCaptureFixture) -> None:
    graph, enrichment, clock = _poisoned()
    row = _row(**{OWED_SINCE_FIELD: NOW - OWED_GIVE_UP_MS})
    with caplog.at_level(logging.WARNING, logger="backoff-unit"):
        result = await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=True))
    assert result is SettleResult.SETTLED
    graph.set_owed_due_time.assert_not_awaited()
    args, kwargs = graph.settle_owed_copy.await_args
    assert args[:3] == ("copy", "r1", "classify")
    assert args[3] == {"extractionStatus": "SKIPPED", "lastExtractionTimestamp": clock.now, "reason": OWED_UNSETTLED}
    assert not kwargs.get("keep_marker")
    assert any("followers.owed_given_up" in r.getMessage() for r in caplog.records)
    assert enrichment.counters["owed_given_up"] == 1


@pytest.mark.asyncio
async def test_entities_owed_for_a_week_lose_their_marker() -> None:
    graph, enrichment, _clock = _poisoned("entities")
    row = _row("entities", **{OWED_SINCE_FIELD: NOW - OWED_GIVE_UP_MS - 1})
    assert await enrichment.settle_or_defer(row, "entities", RevisionState(state=None, recorded=True)) is SettleResult.SETTLED
    assert graph.settle_owed_copy.await_args.args[:4] == ("copy", "r1", "entities", {})


@pytest.mark.asyncio
async def test_a_poison_copy_is_re_armed_a_bounded_number_of_times_and_then_ends() -> None:
    graph, enrichment, clock = _poisoned()
    row = _row()
    rearms = 0
    for _ in range(100):
        graph.set_owed_due_time.reset_mock()
        graph.settle_owed_copy.reset_mock()
        await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=True))
        if graph.settle_owed_copy.await_count:
            break
        rearms += 1
        clock.now = row["classifyOwedDueAt"] = graph.set_owed_due_time.await_args.args[3]  # stored, and read again at that time
    assert graph.settle_owed_copy.await_count == 1, "it ended"
    assert rearms <= 20, rearms
    assert clock.now - NOW >= OWED_GIVE_UP_MS


@pytest.mark.asyncio
async def test_a_fenced_copy_backs_off_too() -> None:
    from app.services.graph_db.copy_fence import CopyFenceError

    graph, enrichment, clock = _poisoned()
    enrichment.settle = AsyncMock(side_effect=CopyFenceError("moved"))  # type: ignore[method-assign]
    await enrichment.settle_or_defer(_row(**{OWED_SINCE_FIELD: NOW - 2 * HOUR}), "classify", RevisionState(state=None, recorded=True))
    assert graph.set_owed_due_time.await_args.args[3] == clock.now + 2 * HOUR


def _legacy(twin: dict[str, Any], **copy: Any) -> tuple[MagicMock, FollowerEnrichment, _Clock, dict[str, Any]]:  # noqa: ANN401
    clock = _Clock()
    row = _row(**copy)
    graph = _graph({"copy": row, "twin": {
        "id": "twin", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED", **twin,
    }})
    return graph, _enrichment(graph, clock), clock, row


@pytest.mark.asyncio
async def test_a_copy_waiting_on_a_pending_twin_backs_off_and_is_given_up_after_a_week() -> None:
    graph, enrichment, clock, row = _legacy({"extractionStatus": "QUEUED"}, **{OWED_SINCE_FIELD: NOW - 4 * HOUR})
    assert await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=False), legacy=True) is SettleResult.IN_FLIGHT
    assert graph.set_owed_due_time.await_args.args[3] == clock.now + 4 * HOUR

    graph, enrichment, clock, row = _legacy({"extractionStatus": "QUEUED"}, **{OWED_SINCE_FIELD: NOW - OWED_GIVE_UP_MS})
    assert await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=False), legacy=True) is SettleResult.SETTLED
    assert graph.settle_owed_copy.await_args.args[3]["reason"] == OWED_UNSETTLED
    graph.set_owed_due_time.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_twin_in_progress_past_the_stale_window_is_waited_on_and_the_copy_takes_its_enrichment_when_it_ends() -> None:
    """Nothing stamps ``lastExtractionTimestamp`` while a classification runs, so one that overruns stale recovery's window looks like a dead one;
    recovery re-queues the dead one and the live one still ends. The copy stays owed (never SKIPPED on it) and takes the twin's enrichment once
    the twin has ended, even when no follower job reports the end."""
    overran = {"extractionStatus": "IN_PROGRESS", "processingStartedAt": NOW - 400 * HOUR, "lastExtractionTimestamp": NOW - 400 * HOUR}
    graph, enrichment, clock, row = _legacy(overran, **{OWED_SINCE_FIELD: NOW - HOUR})
    result = await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=False), legacy=True)
    assert result is SettleResult.IN_FLIGHT, "the copy waits: the twin's classification may still end"
    graph.settle_owed_copy.assert_not_awaited()
    assert graph.set_owed_due_time.await_args.args[3] == clock.now + HOUR, "read again later, on the backoff the retry cap bounds"

    ended = {"extractionStatus": "COMPLETED", "lastExtractionTimestamp": NOW, "processingStartedAt": NOW - 400 * HOUR}
    graph, enrichment, _clock, row = _legacy(ended, **{OWED_SINCE_FIELD: NOW - HOUR})
    graph.copy_document_relationships = AsyncMock(return_value=True)
    result = await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=False), legacy=True)
    assert result is SettleResult.SETTLED
    graph.copy_document_relationships.assert_awaited_once()
    assert graph.settle_owed_copy.await_args.args[3]["extractionStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_a_twin_that_never_ends_ends_the_copys_wait_at_the_give_up_age() -> None:
    stuck = {"extractionStatus": "IN_PROGRESS", "processingStartedAt": NOW - 400 * HOUR}
    graph, enrichment, _clock, row = _legacy(stuck, **{OWED_SINCE_FIELD: NOW - OWED_GIVE_UP_MS})
    result = await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=False), legacy=True)
    assert result is SettleResult.SETTLED
    assert graph.settle_owed_copy.await_args.args[3]["reason"] == OWED_UNSETTLED
    graph.set_owed_due_time.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_copy_that_waited_on_its_stage_past_the_give_up_age_gets_retries_of_its_own() -> None:
    """The age a copy spends waiting on a stage that carries it (no due time) is not retry history: its first failed settle after a long
    backlog is retried from the grace period, its clock restarted, and it is given up only after a week of its own retries."""
    graph, enrichment, clock = _poisoned()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    row = _row(**{OWED_SINCE_FIELD: NOW - 8 * 24 * HOUR, "classifyOwedDueAt": None})
    assert await enrichment.settle_or_defer(row, "classify", RevisionState(state=None, recorded=True)) is SettleResult.SKIPPED_NOOP
    graph.settle_owed_copy.assert_not_awaited()
    assert graph.set_owed_due_time.await_args.args[:4] == ("copy", "r1", "classify", clock.now + DUPLICATE_RECONCILE_GRACE_MS)
    args = graph.update_node_fields_if_match.await_args.args
    assert args[2] == {OWED_SINCE_FIELD: clock.now} and args[3]["classifyOwedDueAt"] is None, "the restart is fenced on the copy still waiting"

    clock.now += DUPLICATE_RECONCILE_GRACE_MS  # the next failure: from its restarted clock, not the attach
    again = _row(**{OWED_SINCE_FIELD: NOW, "classifyOwedDueAt": clock.now})
    assert await enrichment.settle_or_defer(again, "classify", RevisionState(state=None, recorded=True)) is SettleResult.SKIPPED_NOOP
    graph.settle_owed_copy.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_entities_give_up_is_logged_with_its_reason(caplog: pytest.LogCaptureFixture) -> None:
    """Entities have no status field on the copy to carry the reason, and only a classification heals a copy: an entities give-up is final for
    the revision and says so in the log."""
    graph, enrichment, _clock = _poisoned("entities")
    row = _row("entities", **{OWED_SINCE_FIELD: NOW - OWED_GIVE_UP_MS})
    with caplog.at_level(logging.WARNING, logger="backoff-unit"):
        await enrichment.settle_or_defer(row, "entities", RevisionState(state=None, recorded=True))
    lines = [r.getMessage() for r in caplog.records if "followers.owed_given_up" in r.getMessage()]
    assert lines and OWED_UNSETTLED in lines[0] and "stage=entities" in lines[0]


@pytest.mark.asyncio
async def test_a_sibling_given_up_at_the_cap_is_no_decision_about_the_content() -> None:
    """A copy given up (SKIPPED, OWED_UNSETTLED) says nothing about the content: a copy whose twin FAILED still ends FAILED with its marker kept
    (the twin's retry settles it), not SKIPPED on its sibling's give-up, as it does beside a sibling with no enrichment source."""
    clock = _Clock()
    docs = {
        "copy": _row(),
        "twin": {"id": "twin", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED",
                 "extractionStatus": "FAILED", "reason": "model_unavailable"},
        "given-up": {"id": "given-up", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED",
                     "extractionStatus": "SKIPPED", "reason": OWED_UNSETTLED},
    }
    graph = _graph(docs)
    result = await _enrichment(graph, clock).settle_or_defer(docs["copy"], "classify", RevisionState(state=None, recorded=False), legacy=True)
    assert result is SettleResult.KEPT
    assert graph.settle_owed_copy.await_args.args[3]["extractionStatus"] == "FAILED"
    assert graph.settle_owed_copy.await_args.kwargs.get("keep_marker") is True
