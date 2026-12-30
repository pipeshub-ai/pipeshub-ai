"""Coverage for `askAIStream`'s agent-loop dispatch.

`_generate_chat_stream_via_agent_loop()` is the sole handler for all chat
modes — the legacy direct-LLM pipeline and the removed
`PIPESHUB_CHAT_USE_AGENT_LOOP` kill-switch no longer exist.  `tests/unit/agents/chat_modes/test_chat_turn.py`
covers `run_chat_stream()` itself in depth.  This file is the seam between
the route layer and that package.
"""

from collections.abc import AsyncIterator, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import QueryParams

from app.agents.chat_modes.policy import AGENT_POLICY, WEB_SEARCH_POLICY
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.ai_mode_config import cloud_mode


class TestGenerateChatStreamViaAgentLoop:
    @staticmethod
    def _mock_request(body: dict) -> MagicMock:
        request = MagicMock()
        request.state.user = {"orgId": "org-1", "userId": "user-1", "email": "u@corp.com"}
        request.query_params = QueryParams("sendUserInfo=true")
        request.app.container.logger.return_value = MagicMock()
        return request

    async def test_a_token_without_skill_write_is_told_apart(self) -> None:
        from app.api.routes.chatbot import (
            ChatQuery,
            _generate_chat_stream_via_agent_loop,
        )

        request = self._mock_request({})
        request.state.user.update(isOAuth=True, oauthScopes=["conversation:chat"])

        async def _fake_run_chat_stream(*args: object, **kwargs: object) -> AsyncIterator[str]:
            yield "event: complete\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai"}, {})),
            ),
            patch("app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream) as ran,
        ):
            _ = [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, ChatQuery(query="hello"), AsyncMock(), AsyncMock(), AsyncMock(),
                )
            ]

        assert ran.call_args.args[0]["canWriteSkills"] is False

    async def test_llm_init_failure_yields_run_error_without_calling_run_chat_stream(self):
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello")

        with (
            patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=None)),
            patch("app.api.routes.chatbot.run_chat_stream") as mock_run_chat_stream,
        ):
            events = [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        mock_run_chat_stream.assert_not_called()
        assert len(events) == 1
        assert events[0].startswith("event: RUN_ERROR\n")
        assert '"type": "RUN_ERROR"' in events[0]

    async def test_llm_init_failure_with_agui_protocol_yields_run_error(self):
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello", protocol="agui")

        with (
            patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=None)),
            patch("app.api.routes.chatbot.run_chat_stream") as mock_run_chat_stream,
        ):
            events = [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        mock_run_chat_stream.assert_not_called()
        assert len(events) == 1
        assert events[0].startswith("event: RUN_ERROR\n")
        assert '"type": "RUN_ERROR"' in events[0]

    async def test_protocol_forwards_agui_when_explicitly_requested(self):
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello", protocol="agui")

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: RUN_FINISHED\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        assert mock_run_chat_stream.call_args.kwargs["protocol"] == "agui"

    async def test_builds_query_dict_and_user_info_and_forwards_policy(self):
        """The plain-dict contract `run_chat_stream()` expects -- see
        `chat_modes/setup.py`'s module docstring for why it never sees
        `ChatQuery`/`Request` directly."""
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(
            query="what's our refund policy?",
            chatMode="agent",
            conversationId="conv-1",
            attachments=[{"virtualRecordId": "vr1", "mimeType": "application/pdf"}],
            filters={"apps": ["confluence"]},
        )

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: complete\ndata: {}\n\n"

        # The user may access vr1's record.
        graph_provider = MagicMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
        graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"vr1": "rec-1"}))

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            events = [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), graph_provider, AsyncMock(),
                )
            ]

        assert events == ["event: complete\ndata: {}\n\n"]
        mock_run_chat_stream.assert_called_once()
        call_args = mock_run_chat_stream.call_args
        query_dict, user_info = call_args.args[0], call_args.args[1]

        assert query_dict["query"] == "what's our refund policy?"
        assert query_dict["chatMode"] == "agent"
        assert query_dict["conversationId"] == "conv-1"
        assert query_dict["attachments"] == [{"virtualRecordId": "vr1", "mimeType": "application/pdf", "recordId": "rec-1"}]
        assert query_dict["filters"] == {"apps": ["confluence"]}
        # Opt-in, disabled by default — see `ChatQuery.enableRecordIdShortening`.
        assert query_dict["enableRecordIdShortening"] is False
        assert query_dict["canWriteSkills"] is True

        assert user_info["userId"] == "user-1"
        assert user_info["orgId"] == "org-1"
        assert user_info["userEmail"] == "u@corp.com"

        policy_arg = call_args.args[3]
        assert policy_arg is AGENT_POLICY
        assert call_args.kwargs["protocol"] == "agui"

    async def test_enable_record_id_shortening_forwarded_when_requested(self):
        """Opt-in — see `ChatQuery.enableRecordIdShortening` — must reach
        `query_dict` unchanged when the caller explicitly sets it."""
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello", enableRecordIdShortening=True)

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: complete\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        query_dict = mock_run_chat_stream.call_args.args[0]
        assert query_dict["enableRecordIdShortening"] is True

    async def test_ollama_provider_keeps_tool_calls_enabled(self):
        """Ollama must not be forced into the no-tools degradation path --
        `internal_search` needs tool calling to reach `fetch_full_record`
        mid-run (see `_generate_chat_stream_via_agent_loop`'s docstring).
        `run_chat_stream`'s `supports_tool_calls` defaults to `True`, so this
        asserts the chat route doesn't override that default for Ollama."""
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello", chatMode="web_search")

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: status\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "ollama", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        assert "supports_tool_calls" not in mock_run_chat_stream.call_args.kwargs
        assert mock_run_chat_stream.call_args.args[3] is WEB_SEARCH_POLICY

    async def test_labs_user_context_flag_off_forces_send_user_info_false(self):
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello")

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: complete\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.is_user_context_enabled",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        user_info = mock_run_chat_stream.call_args.args[1]
        assert user_info["sendUserInfo"] is False

    async def test_labs_user_context_flag_on_keeps_send_user_info(self):
        from app.api.routes.chatbot import ChatQuery, _generate_chat_stream_via_agent_loop

        request = self._mock_request({})
        query_info = ChatQuery(query="hello")

        async def _fake_run_chat_stream(*args, **kwargs):
            yield "event: complete\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.is_user_context_enabled",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream,
            ) as mock_run_chat_stream,
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, query_info, AsyncMock(), MagicMock(), AsyncMock(),
                )
            ]

        user_info = mock_run_chat_stream.call_args.args[1]
        assert user_info["sendUserInfo"] is True


class TestAskAIStreamDefaultDispatch:
    """Every `chatMode` routes through the agent loop."""

    @staticmethod
    def _mock_request(body: dict) -> MagicMock:
        request = MagicMock()
        request.state.user = {"orgId": "org-1", "userId": "user-1", "email": "u@corp.com"}
        request.query_params = QueryParams("sendUserInfo=true")
        request.json = AsyncMock(return_value=body)
        request.app.container.logger.return_value = MagicMock()
        return request

    @pytest.mark.parametrize("chat_mode", ["agent", "internal_search", "web_search"])
    async def test_every_chat_mode_dispatches_to_agent_loop(self, monkeypatch, chat_mode):
        from app.api.routes.chatbot import askAIStream

        request = self._mock_request({"query": "hello", "chatMode": chat_mode})

        async def _fake_agent_loop_stream(**kwargs):
            yield "event: complete\ndata: {}\n\n"

        with patch(
            "app.api.routes.chatbot._generate_chat_stream_via_agent_loop",
            side_effect=_fake_agent_loop_stream,
        ) as mock_agent_loop:
            response = await askAIStream(
                request=request, retrieval_service=AsyncMock(), graph_provider=AsyncMock(),
                config_service=AsyncMock(),
            )
            events = [chunk async for chunk in response.body_iterator]

        assert events == ["event: complete\ndata: {}\n\n"]
        mock_agent_loop.assert_called_once()


@pytest.fixture(autouse=True)
def _cloud_mode() -> Iterator[None]:
    """These tests are about the route, not AI modes: the org reads as cloud (`tests/support/ai_mode_config`)."""
    with cloud_mode():
        yield
