"""``apply_chosen_records``: what a request's setup does with the answer of ``edition_services.chosen_records``.

A usable set is kept and makes the request strict about the review of what a knowledge call returns. ``None`` (the
default) changes nothing. A failure (an error, a timeout, an answer that does not hold up, or an answer that says the
records are unavailable) is never silent: nothing is filtered by the choice, the request is not strict, and its
answer carries the notice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import pytest

from app import edition_services
from app.modules.retrieval import chosen_records as cr
from app.modules.retrieval.chosen_records import (
    CHOSEN_RECORD_IDS_STATE_KEY,
    CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY,
    DEFAULT_CHOSEN_RECORDS_NOTICE,
    MAX_CHOSEN_RECORDS,
    ChosenRecords,
    apply_carried_chosen_records,
    apply_chosen_records,
    chosen_records_notice,
    chosen_records_unavailable,
    register_chosen_records_notice,
    with_chosen_records_notice,
)
from tests.support.log_capture import assert_not_logged
from tests.support.settle import settle

NOTICE = "An earlier choice could not be loaded for this answer."


def _state() -> dict[str, Any]:
    return {
        "review_strict": False, CHOSEN_RECORD_IDS_STATE_KEY: (), CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: False,
        "query": "q",
    }


async def _apply(state: dict[str, Any]) -> dict[str, Any]:
    await apply_chosen_records(state, org_id="org-1", user_id="user-1", conversation_id="c-1")
    return state


def _seam(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[Any]:  # noqa: ANN401
    """Install a seam that answers ``answer`` (raised when it is an exception); the contexts it was given."""
    seen: list[Any] = []

    async def _chosen(context: Any) -> Any:  # noqa: ANN401
        seen.append(context)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(edition_services, "chosen_records", _chosen)
    return seen


@pytest.fixture(autouse=True)
def _default_notice() -> Any:  # noqa: ANN401
    register_chosen_records_notice(DEFAULT_CHOSEN_RECORDS_NOTICE)
    yield
    register_chosen_records_notice(DEFAULT_CHOSEN_RECORDS_NOTICE)


def test_the_notice_is_the_neutral_sentence() -> None:
    assert DEFAULT_CHOSEN_RECORDS_NOTICE == NOTICE == chosen_records_notice()


async def test_the_default_changes_nothing_and_the_answer_is_unchanged() -> None:
    assert await edition_services.chosen_records(cr.ChosenRecordsContext("o", "u", "c", {})) is None
    state = _state()
    before = dict(state)
    await _apply(state)
    assert state == before
    assert not chosen_records_unavailable(state)
    assert with_chosen_records_notice("The answer.", state) == "The answer."


async def test_a_set_is_kept_sorted_and_unique_and_makes_the_request_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _seam(monkeypatch, ChosenRecords(record_ids=("rec-b", "rec-a", "rec-b")))
    state = await _apply(_state())
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ("rec-a", "rec-b")
    assert state["review_strict"] is True
    assert not chosen_records_unavailable(state)
    assert with_chosen_records_notice("The answer.", state) == "The answer."
    [context] = seen
    assert (context.org_id, context.user_id, context.conversation_id) == ("org-1", "user-1", "c-1")
    assert context.state is state


@pytest.mark.parametrize("answer", [None, ChosenRecords(), ChosenRecords(record_ids=())])
async def test_none_or_an_empty_set_is_no_choice_and_says_nothing(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:  # noqa: ANN401
    _seam(monkeypatch, answer)
    state = _state()
    before = dict(state)
    await _apply(state)
    assert state == before
    assert with_chosen_records_notice("The answer.", state) == "The answer."


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("store down"),
        TimeoutError(),
        ChosenRecords(unavailable=True),
        ChosenRecords(record_ids=("rec-a",), unavailable=True),
        ChosenRecords(record_ids=("has space",)),
        ChosenRecords(record_ids=("rec-a", 7)),  # type: ignore[arg-type]
        ChosenRecords(record_ids="rec-a"),  # type: ignore[arg-type]
        ChosenRecords(record_ids=tuple(f"r{i}" for i in range(MAX_CHOSEN_RECORDS + 1))),
        ChosenRecords(record_ids=("rec-a",), unavailable="yes"),  # type: ignore[arg-type]
        ["rec-a"],
        {"record_ids": ["rec-a"]},
        "rec-a",
    ],
    ids=["error", "seam-timeout-error", "reported", "reported-with-ids", "bad-id", "non-string-id", "ids-not-a-list",
         "too-many", "flag-not-bool", "list", "mapping", "string"],
)
async def test_a_failure_is_never_silent_nothing_is_filtered_and_the_answer_carries_the_notice(
    monkeypatch: pytest.MonkeyPatch, answer: Any,  # noqa: ANN401
) -> None:
    _seam(monkeypatch, answer)
    state = _state()
    state["review_strict"] = True  # a stricter setup earlier must not survive a choice that could not be loaded
    state[CHOSEN_RECORD_IDS_STATE_KEY] = ("rec-old",)
    await _apply(state)
    assert state[CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY] is True
    assert state["review_strict"] is False, "no filtering for a choice that could not be loaded"
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ()
    assert chosen_records_unavailable(state)
    assert with_chosen_records_notice("The answer.", state) == f"The answer.\n\n{NOTICE}"
    assert with_chosen_records_notice("", state) == NOTICE


async def test_a_seam_that_runs_past_the_timeout_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow(context: Any) -> None:  # noqa: ANN401
        await asyncio.sleep(10)

    monkeypatch.setattr(edition_services, "chosen_records", _slow)
    monkeypatch.setattr(cr, "CHOSEN_RECORDS_TIMEOUT_SECONDS", 0.01)
    state = await _apply(_state())
    assert chosen_records_unavailable(state) and state["review_strict"] is False


async def test_ids_returned_after_swallowing_the_timeout_cancellation_are_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _late(context: Any) -> ChosenRecords:  # noqa: ANN401
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(10)
        return ChosenRecords(record_ids=("rec-late",))

    monkeypatch.setattr(edition_services, "chosen_records", _late)
    monkeypatch.setattr(cr, "CHOSEN_RECORDS_TIMEOUT_SECONDS", 0.01)
    state = await settle(_apply(_state()))
    assert chosen_records_unavailable(state)
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == () and state["review_strict"] is False


async def test_setup_does_not_wait_for_an_extension_that_ignores_its_timeout_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled, release = asyncio.Event(), asyncio.Event()

    async def _stubborn(context: Any) -> ChosenRecords:  # noqa: ANN401
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return ChosenRecords(record_ids=("rec-late",))

    monkeypatch.setattr(edition_services, "chosen_records", _stubborn)
    monkeypatch.setattr(cr, "CHOSEN_RECORDS_TIMEOUT_SECONDS", 0.01)
    try:
        state = await settle(_apply(_state()))
        assert chosen_records_unavailable(state) and state["review_strict"] is False
        # The extension was cancelled, and its cleanup is still held: setup finished without waiting for it.
        await settle(cancelled.wait())
        assert not release.is_set()
    finally:
        release.set()


async def test_cancellation_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    _seam(monkeypatch, asyncio.CancelledError())
    state = _state()
    with pytest.raises(asyncio.CancelledError):
        await _apply(state)
    assert not chosen_records_unavailable(state)


async def test_a_failure_logs_the_reason_and_no_ids_or_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _seam(monkeypatch, RuntimeError("secret-record-id-7 could not be read"))
    with caplog.at_level(logging.DEBUG):
        await _apply(_state())
        _seam(monkeypatch, ChosenRecords(record_ids=("secret-record-id-8", "has space")))
        await _apply(_state())
    assert_not_logged(caplog.records, "secret-record-id-7", "secret-record-id-8")
    assert [r.getMessage() for r in caplog.records].count("chosen_records.unavailable reason=error:RuntimeError") == 1
    assert [r.getMessage() for r in caplog.records].count("chosen_records.unavailable reason=invalid") == 1


def test_the_notice_can_be_replaced_for_the_process_and_an_empty_text_restores_the_default() -> None:
    register_chosen_records_notice("  Another sentence.  ")
    assert chosen_records_notice() == "Another sentence."
    assert with_chosen_records_notice("A.", {CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: True}) == "A.\n\nAnother sentence."
    register_chosen_records_notice("   ")
    assert chosen_records_notice() == DEFAULT_CHOSEN_RECORDS_NOTICE


@pytest.mark.parametrize("value", [False, None, 1, "true", [True]])
def test_only_a_true_flag_adds_the_notice(value: Any) -> None:  # noqa: ANN401
    assert with_chosen_records_notice("A.", {CHOSEN_RECORDS_UNAVAILABLE_STATE_KEY: value}) == "A."


# --- a set derived before the run started -----------------------------------------------------------------------


def test_a_carried_set_is_kept_sorted_and_makes_the_review_strict() -> None:
    state = _state()
    apply_carried_chosen_records(state, ("rec-b", "rec-a", "rec-a"), unavailable=False)
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == ("rec-a", "rec-b") and state["review_strict"] is True


def test_no_carried_set_leaves_the_request_as_it_was() -> None:
    state = _state()
    apply_carried_chosen_records(state, (), unavailable=False)
    assert state == _state()


@pytest.mark.parametrize("ids", [(), ("rec-a",), ("has space",), "rec-a", (1,)])
def test_a_carried_set_reported_unavailable_is_not_used_and_the_request_is_not_strict(ids: Any) -> None:  # noqa: ANN401
    state = {**_state(), "review_strict": True, CHOSEN_RECORD_IDS_STATE_KEY: ("stale",)}
    apply_carried_chosen_records(state, ids, unavailable=True)
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == () and state["review_strict"] is False
    # The run's own answer carries the notice once; the state is not marked, so the finalizer does not add it again.
    assert not chosen_records_unavailable(state)


@pytest.mark.parametrize("ids", [("has space",), ("",), (1,), "rec-a", tuple(f"r{n}" for n in range(MAX_CHOSEN_RECORDS + 1))])
def test_a_carried_set_that_does_not_hold_up_is_not_used(ids: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    state = _state()
    with caplog.at_level(logging.DEBUG):
        apply_carried_chosen_records(state, ids, unavailable=False)
    assert state[CHOSEN_RECORD_IDS_STATE_KEY] == () and state["review_strict"] is False
    assert_not_logged(caplog.records, "has space")
