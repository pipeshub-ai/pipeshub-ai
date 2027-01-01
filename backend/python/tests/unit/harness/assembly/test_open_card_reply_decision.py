"""Whether text typed after a question card answers it, on the durable path, is the decision Node's admission made.

Admission keeps a regenerated question's stored decision: a reply typed while its card was open stays the card's reply
after the card expires. It sends that as the run input's ``openCardReply`` to a worker that advertises
``open_card_reply``. Without it (an older Node, or a run relaxed off the feature) the worker decides from the run's own
``createdAt``, as before.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.context import RunContext
from app.harness.contracts.state import RunInputSnapshot
from app.harness.worker.capabilities import PIPESHUB_FEATURES

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

EXPIRES_MS = 10_000
BEFORE_EXPIRY_MS = 5_000
AFTER_EXPIRY_MS = 20_000
REPLY = "the European one"
IDS = [{"questionUuid": "q-1", "optionIds": ["eu"], "text": REPLY}]


def _history() -> list[dict[str, Any]]:
    card = {
        "name": "ask_user_question",
        "questions": [{"uuid": "q-1", "question": "Which region?", "options": [{"id": "eu", "label": "Europe"}]}],
        "expiresAt": "1970-01-01T00:00:10Z",
    }
    return [
        {"role": "user_query", "content": "Make the report"},
        {
            "role": "bot_response",
            "content": "",
            "tool_results": [
                {"tool_name": "internaltools__ask_user_question", "status": "success", "result": json.dumps(card)},
            ],
        },
    ]


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _context(created_at: int, decided: bool | None) -> RunContext:
    spec = w.pinned_spec(tool_ids=[], kb=[])
    return RunContext.from_claim(
        w.claim(spec, query=REPLY, previous=_history(), created_at=created_at, open_card_reply=decided)
    )


def test_a_regenerated_reply_after_its_card_expired_reads_as_the_cards_reply() -> None:
    assert _context(AFTER_EXPIRY_MS, True).open_card_reply is True


def test_a_decision_that_the_text_is_a_request_of_its_own_holds_while_the_card_is_open() -> None:
    assert _context(BEFORE_EXPIRY_MS, False).open_card_reply is False


def test_without_a_decision_the_run_decides_from_its_own_admission_time() -> None:
    assert _context(BEFORE_EXPIRY_MS, None).open_card_reply is True
    assert _context(AFTER_EXPIRY_MS, None).open_card_reply is False


def test_the_decision_keeps_the_typed_replys_checked_ids() -> None:
    spec = w.pinned_spec(tool_ids=[], kb=[])
    for decided, kept in ((True, tuple(IDS)), (None, ())):
        claim = w.claim(
            spec, query=REPLY, previous=_history(), created_at=AFTER_EXPIRY_MS, open_card_reply=decided, card_answers=IDS
        )
        assert RunContext.from_claim(claim).card_answers == kept, decided


def test_the_wire_input_takes_a_boolean_or_nothing() -> None:
    base = {"query": "q", "model": {"chatMode": "quick"}}
    assert RunInputSnapshot.model_validate({**base, "openCardReply": True}).open_card_reply is True
    assert RunInputSnapshot.model_validate({**base, "openCardReply": False}).open_card_reply is False
    assert RunInputSnapshot.model_validate(base).open_card_reply is None
    with pytest.raises(ValueError):
        _ = RunInputSnapshot.model_validate({**base, "openCardReply": "maybe"})


def test_this_worker_advertises_the_feature() -> None:
    assert "open_card_reply" in PIPESHUB_FEATURES
