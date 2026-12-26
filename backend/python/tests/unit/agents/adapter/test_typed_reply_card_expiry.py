"""A message typed while a question card is open answers it, but only until the card expires (``expiresAt``, set by
``parked_turn.with_expiry``). After that the card is no longer open: what is typed is a request of its own, so a
reply sent days later never lands on a card the person can no longer answer. A card saved without an expiry keeps
today's behaviour."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents.agent_loop.factory import is_open_card_reply

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _card(*expires: str | None, as_text: bool = True) -> dict[str, Any]:
    rows = []
    for expiry in expires:
        payload: dict[str, Any] = {"name": "ask_user_question", "questions": [{"question": "Which project?", "options": []}]}
        if expiry is not None:
            payload["expiresAt"] = expiry
        rows.append({"tool_name": "internaltools__ask_user_question", "status": "success",
                     "result": json.dumps(payload) if as_text else payload})
    return {"role": "bot_response", "content": "", "tool_results": rows}


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds").replace("+00:00", "Z")


USER = {"role": "user_query", "content": "file a bug"}


def test_a_reply_before_the_card_expires_answers_it() -> None:
    assert is_open_card_reply([USER, _card(_iso(NOW + timedelta(hours=1)))], "PLAT", now=NOW)


def test_a_reply_after_the_card_expired_is_a_request_of_its_own() -> None:
    assert not is_open_card_reply([USER, _card(_iso(NOW - timedelta(seconds=1)))], "PLAT", now=NOW)
    assert not is_open_card_reply([USER, _card(_iso(NOW), as_text=False)], "PLAT", now=NOW)


def test_a_card_is_open_while_any_of_its_questions_is() -> None:
    cards = _card(_iso(NOW - timedelta(hours=2)), _iso(NOW + timedelta(hours=2)))
    assert is_open_card_reply([USER, cards], "PLAT", now=NOW)


def test_a_card_without_an_expiry_stays_open_as_before() -> None:
    assert is_open_card_reply([USER, _card(None)], "PLAT", now=NOW)
    assert is_open_card_reply([USER, _card("not a date")], "PLAT", now=NOW)


def test_the_clock_defaults_to_now() -> None:
    assert not is_open_card_reply([USER, _card("2000-01-01T00:00:00Z")], "PLAT")
    assert is_open_card_reply([USER, _card("2999-01-01T00:00:00Z")], "PLAT")


def test_a_failed_ask_beside_an_expired_card_does_not_keep_it_open() -> None:
    turn = _card(_iso(NOW - timedelta(seconds=1)))
    turn["tool_results"].insert(0, {"tool_name": "internaltools__ask_user_question", "status": "error",
                                    "result": "invalid arguments"})
    assert not is_open_card_reply([USER, turn], "PLAT", now=NOW)


def test_an_expiry_without_an_offset_is_read_like_one_that_cannot_be_parsed() -> None:
    """A history sent with a request can carry a card whose expiry has no offset: it cannot be compared with the clock,
    so the card stays open, as for an expiry that does not parse, instead of failing the request."""
    assert is_open_card_reply([USER, _card("2000-01-01T00:00:00")], "PLAT", now=NOW)


def test_a_card_the_history_withholds_keeps_its_expiry() -> None:
    """A card of records reaches a run's history as a notice beside the time it was answerable until."""
    withheld = {"withheld": "A question card was shown.", "expiresAt": _iso(NOW - timedelta(seconds=1))}
    turn = {"role": "bot_response", "content": "", "tool_results": [
        {"tool_name": "internaltools__ask_user_question", "status": "success", "result": json.dumps(withheld)}]}
    assert not is_open_card_reply([USER, turn], "PLAT", now=NOW)
