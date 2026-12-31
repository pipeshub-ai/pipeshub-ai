"""A block of answer choices never reaches the model, on either engine, across later turns.

Both loops replay the saved history with ``history_messages`` (a durable run renders the history it imported with the same
function). A bot turn's block (ids and a label) and a reply that picked from it are not part of what the model is sent,
however many turns follow.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.agents.agent_loop.factory import history_messages
from tests.unit.agents.adapter.conftest import make_context

BLOCK = {
    "id": "blkSECRET01",
    "label": "Use LABELSECRET copy",
    "options": [{"id": "optSECRET1", "recordId": "recSECRET1"}, {"id": "optSECRET2", "recordId": "recSECRET2"}],
}
MARKERS = ("blkSECRET01", "LABELSECRET", "optSECRET1", "optSECRET2", "recSECRET1", "recSECRET2", "answerChoices")


def _turns(count: int) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = [
        {"role": "user_query", "content": "What is the travel policy?"},
        {"role": "bot_response", "content": "Book through the portal.", "answerChoices": BLOCK},
    ]
    for n in range(count):
        turns += [
            {"role": "user_query", "content": f"follow up {n}"},
            {"role": "bot_response", "content": f"answer {n}"},
        ]
    # The reply that picked from the block names it by id.
    turns.insert(
        2,
        {"role": "user_query", "content": "Use the other copy", "answers": [{"questionUuid": "blkSECRET01", "optionIds": ["optSECRET1"]}]},
    )
    return turns


@pytest.mark.parametrize("later", [1, 2, 3])
async def test_the_block_and_the_pick_that_used_it_are_never_replayed_to_the_model(later: int) -> None:
    messages = await history_messages(_turns(later), make_context())
    sent = json.dumps([m.model_dump(mode="json") for m in messages])
    assert "travel policy" in sent  # the history itself is replayed
    for marker in MARKERS:
        assert marker not in sent, marker


async def test_the_check_sees_a_block_that_is_planted_in_a_turn_s_text() -> None:
    planted = _turns(1)
    planted[1] = {"role": "bot_response", "content": f"Book through the portal. {json.dumps(BLOCK)}"}
    messages = await history_messages(planted, make_context())
    sent = json.dumps([m.model_dump(mode="json") for m in messages])
    assert "blkSECRET01" in sent and "recSECRET2" in sent
