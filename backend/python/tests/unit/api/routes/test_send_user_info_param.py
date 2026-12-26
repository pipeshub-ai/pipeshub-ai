"""``?sendUserInfo=`` is read as a boolean by the chat and agent routes.

Query parameters arrive as strings, and the prompt builders only drop the
caller's name, email and organisation when the stored value is ``False``.
These tests use real Starlette query strings, so the string ``"false"``
must turn the user context off end to end.
"""

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.sub_agent_prompt import build_user_context_block
from app.modules.agents.context.user_context import _format_user_context
from app.modules.agents.qna.chat_state import build_initial_state
from tests.support.ai_mode_config import cloud_mode

OFF = ["false", "FALSE", "False", " false ", "0", "no", "NO", "off", "Off"]
ON = ["true", "TRUE", "1", "yes", "on", "", "maybe", "2"]


def _request(query: str | None) -> Request:
    return _request_qs(f"sendUserInfo={query}" if query is not None else "")


def _request_qs(query_string: str) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [],
        "query_string": query_string.encode(),
    }
    request = Request(scope)
    request.state.user = {"orgId": "org-1", "userId": "user-1", "email": "jane@example.com"}
    return request


def _state_for(user_info: dict) -> dict:
    user_info = {**user_info, "fullName": "Jane Doe"}
    return build_initial_state(
        chat_query={"query": "q"},
        user_info=user_info,
        llm=MagicMock(),
        logger=MagicMock(),
        retrieval_service=MagicMock(),
        graph_provider=MagicMock(),
        reranker_service=MagicMock(),
        config_service=MagicMock(),
        model_name="m",
        model_key="k",
        org_info={"name": "Acme"},
        has_sql_connector=False,
    )


class TestParamParsing:
    @pytest.mark.parametrize("value", OFF)
    def test_false_values_turn_it_off(self, value: str) -> None:
        from app.api.routes.chatbot import send_user_info_param

        assert send_user_info_param(_request(value)) is False

    @pytest.mark.parametrize("value", ON)
    def test_other_values_keep_the_default(self, value: str) -> None:
        from app.api.routes.chatbot import send_user_info_param

        assert send_user_info_param(_request(value)) is True

    def test_absent_keeps_the_default(self) -> None:
        from app.api.routes.chatbot import send_user_info_param

        assert send_user_info_param(_request(None)) is True

    @pytest.mark.parametrize(("query_string", "expected"), [
        ("sendUserInfo=false&sendUserInfo=true", False),
        ("sendUserInfo=true&sendUserInfo=0", False),
        ("sendUserInfo=true&sendUserInfo=yes", True),
    ])
    def test_a_repeated_parameter_is_off_when_any_value_is_off(self, query_string: str, expected: bool) -> None:
        from app.api.routes.chatbot import send_user_info_param

        assert send_user_info_param(_request_qs(query_string)) is expected


class TestAgentRoute:
    @pytest.mark.parametrize("value", OFF)
    def test_false_values_reach_state_and_empty_the_user_context(self, value: str) -> None:
        from app.api.routes.agent import _get_user_context

        user_info = _get_user_context(_request(value))
        assert user_info["sendUserInfo"] is False
        state = _state_for(user_info)
        assert state["send_user_info"] is False
        assert _format_user_context(state) == ""

    @pytest.mark.parametrize("value", [*ON, None])
    def test_other_values_keep_the_user_context(self, value: str | None) -> None:
        from app.api.routes.agent import _get_user_context

        user_info = _get_user_context(_request(value))
        assert user_info["sendUserInfo"] is True
        rendered = _format_user_context(_state_for({**user_info, "userEmail": "jane@example.com"}))
        assert "Jane Doe" in rendered
        assert "jane@example.com" in rendered


class TestAgentLoopReaders:
    """The agent loop context and the sub-agent prompt read the same stored value."""

    @staticmethod
    def _context(query_string: str) -> AgentContext:
        from app.api.routes.agent import _get_user_context

        return AgentContext.from_chat_state(dict(_state_for(_get_user_context(_request_qs(query_string)))))

    @pytest.mark.parametrize("query_string", [
        "sendUserInfo=false", "sendUserInfo=0", "sendUserInfo=FALSE", "sendUserInfo=no",
        "sendUserInfo=false&sendUserInfo=true",
    ])
    def test_off_values_drop_the_user_info(self, query_string: str) -> None:
        context = self._context(query_string)
        assert context.send_user_info is False
        assert build_user_context_block(context) == ""

    @pytest.mark.parametrize("query_string", ["sendUserInfo=true", "sendUserInfo=yes", ""])
    def test_other_values_keep_the_user_info(self, query_string: str) -> None:
        context = self._context(query_string)
        assert context.send_user_info is True
        assert "Jane Doe" in build_user_context_block(context)


class TestChatRoute:
    @staticmethod
    async def _user_info(value: str | None, *, user_context_enabled: bool = True) -> dict:
        from app.api.routes.chatbot import (
            ChatQuery,
            _generate_chat_stream_via_agent_loop,
        )

        request = _request(value)
        app = MagicMock()
        app.container.logger.return_value = MagicMock()
        request.scope["app"] = app
        # A live person record: the route refuses a caller it cannot find.
        graph = MagicMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-1", "email": "jane@example.com"})
        graph.get_document = AsyncMock(return_value={"name": "Acme"})

        async def _fake_run_chat_stream(*args, **kwargs) -> AsyncIterator[str]:
            yield "event: complete\ndata: {}\n\n"

        with (
            patch(
                "app.api.routes.chatbot.get_llm_for_chat",
                new=AsyncMock(return_value=(MagicMock(), {"provider": "openai", "isMultimodal": False}, {})),
            ),
            patch(
                "app.api.routes.chatbot.is_user_context_enabled",
                new=AsyncMock(return_value=user_context_enabled),
            ),
            patch("app.api.routes.chatbot.run_chat_stream", side_effect=_fake_run_chat_stream) as run,
            # The config mock holds no AI mode: the chat reads the org as cloud.
            cloud_mode(),
        ):
            [
                chunk
                async for chunk in _generate_chat_stream_via_agent_loop(
                    request, ChatQuery(query="hello"), AsyncMock(), graph, AsyncMock(),
                )
            ]
        return run.call_args.args[1]

    @pytest.mark.parametrize("value", ["false", "0", "no", "FALSE"])
    async def test_false_values_reach_state_and_empty_the_user_context(self, value: str) -> None:
        user_info = await self._user_info(value)
        assert user_info["sendUserInfo"] is False
        state = _state_for(user_info)
        assert state["send_user_info"] is False
        assert _format_user_context(state) == ""

    @pytest.mark.parametrize("value", ["true", "yes", None])
    async def test_other_values_keep_the_user_context(self, value: str | None) -> None:
        user_info = await self._user_info(value)
        assert user_info["sendUserInfo"] is True
        assert "Jane Doe" in _format_user_context(_state_for(user_info))

    async def test_disabled_user_context_setting_still_wins(self) -> None:
        user_info = await self._user_info("true", user_context_enabled=False)
        assert user_info["sendUserInfo"] is False
