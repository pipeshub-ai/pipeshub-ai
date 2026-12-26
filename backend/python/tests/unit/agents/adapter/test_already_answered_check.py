"""The stream's "already answered" check reads only the sender's own turns (``ChatExtension.sender_history``) and
finds the card by the reply's checked question ids."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.agent_loop.card_answers import CardAnswer
from app.modules.agents.chat_extension import ChatExtension
from tests.unit.agents.adapter.test_run_timing import _QUERY, _run

_SENDER_ONLY = [{"role": "user_query", "content": "the sender's own turn"}]


class _SenderTurns(ChatExtension):
    def sender_history(self, context: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return _SENDER_ONLY


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [(CardAnswer("q-1", ("o-1",)),), ()])
async def test_the_check_reads_the_senders_turns_and_the_checked_ids(checked: tuple) -> None:
    spy = MagicMock(return_value=True)
    with (
        patch("app.agents.agent_loop.stream_bridge.card_already_answered", new=spy),
        patch("app.agents.agent_loop.stream_bridge.emit_already_answered", new=AsyncMock()),
        patch("app.agents.agent_loop.stream_bridge.get_chat_extension", new=_SenderTurns),
        patch("app.agents.agent_loop.stream_bridge.request_card_answers", return_value=checked),
    ):
        await _run(None)
    spy.assert_called_once()
    (history, query), kwargs = spy.call_args
    assert history is _SENDER_ONLY
    assert query == _QUERY
    assert kwargs.get("question_uuids") == ({"q-1"} if checked else None)
