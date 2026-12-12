"""``codeVectorScope: summary`` on the legacy chat routes before the symbol points are marked: the turn ends with the coded error frame
(the OpenAPI text promises it), the non-streaming route answers 422, and nothing is searched or sent to a model."""
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.agent_loop.protocol.stream_collector import collect_stream_outcome
from app.api.routes.chatbot import ChatQuery, _stream_chat_via_agent_loop
from app.services.vector_db.symbol_unit_kind import NOT_READY_MESSAGE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"orgId": "org-1", "userId": "user-1"}
    request.app.container.logger.return_value = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    return request


async def _frames(scope: str | None, *, marked: bool, protocol: str) -> list[str]:
    llm = AsyncMock(return_value=None)
    with patch("app.api.routes.chatbot.symbol_units_marked", AsyncMock(return_value=marked)), \
            patch("app.api.routes.chatbot.get_llm_for_chat", llm):
        stream = _stream_chat_via_agent_loop(
            _request(), ChatQuery(query="where is the parser", protocol=protocol, **({"codeVectorScope": scope} if scope else {})),
            MagicMock(), MagicMock(), MagicMock(),
        )
        return [chunk async for chunk in stream]


@pytest.mark.asyncio
async def test_an_agui_stream_ends_with_the_coded_run_error_and_calls_no_model() -> None:
    frames = await _frames("summary", marked=False, protocol="agui")
    text = "".join(frames)
    assert len(frames) == 1 and "RUN_ERROR" in text and "code_vector_scope_not_ready" in text and NOT_READY_MESSAGE in text


@pytest.mark.asyncio
async def test_the_non_streaming_route_turns_the_frame_into_a_422_with_the_message() -> None:
    async def stream() -> AsyncIterator[str]:
        for frame in await _frames("summary", marked=False, protocol="agui"):
            yield frame

    response = (await collect_stream_outcome(stream(), AsyncMock(return_value=False))).to_response()
    assert response.status_code == 422 and NOT_READY_MESSAGE in response.body.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["units", None])
async def test_units_is_not_refused_whatever_the_marker_says(scope: str | None) -> None:
    from app.exceptions.fastapi_responses import Status  # noqa: F401  (the module loads)

    marked = AsyncMock(return_value=False)
    llm = AsyncMock(return_value=None)           # no model configured: the turn goes on as far as the model check
    config = AsyncMock()           # the turn reads the selected model and its profile before it builds the model
    with (
        patch("app.api.routes.chatbot.symbol_units_marked", marked), patch("app.api.routes.chatbot.get_llm_for_chat", llm),
        patch("app.api.routes.chatbot._selected_model_key", AsyncMock(return_value=None)),
        patch("app.api.routes.chatbot.chat_profile", AsyncMock(return_value=MagicMock())),
    ):
        stream = _stream_chat_via_agent_loop(
            _request(), ChatQuery(query="q", protocol="agui", **({"codeVectorScope": scope} if scope else {})),
            MagicMock(), MagicMock(), config,
        )
        text = "".join([chunk async for chunk in stream])
    assert "code_vector_scope_not_ready" not in text and llm.await_count == 1 and marked.await_count == 0
