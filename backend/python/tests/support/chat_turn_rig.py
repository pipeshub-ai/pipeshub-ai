"""A real chat turn with only the outer edges replaced, for tests that need the request the model is sent.

`POST /chat/stream`'s handler, `run_chat_stream`, the real `PipesHubAgentFactory` (hooks, prompt builder, tools),
the agent loop, `LangChainTransport`, the answer streamer and `AnswerFinalizer` all run. Replaced: the chat model
(`EchoChatModel`, which answers with everything it was sent), retrieval, graph and config services, and the blob
store that holds the record bodies.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import StreamingResponse
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field
from starlette.requests import Request

from app.api.routes.chatbot import askAIStream
from tests.integration.test_agent_turn_limit_e2e import _graph_provider, _route_kwargs
from tests.integration.test_chat_stream_agent_loop_e2e import (
    _drain,
    _events_by_name,
    _mock_retrieval_service,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

try:  # an edition whose route does not read the bound org has no such helper
    from tests.support.bound_org import bound_like_auth
except ImportError:  # pragma: no cover
    @contextmanager
    def bound_like_auth(user: object) -> Iterator[None]:
        yield

ORG = "org-1"
USER = "user-1"


@pytest.fixture
def bound_as_auth() -> Iterator[None]:
    """What `authMiddleware` binds for the user the rig's request carries (the route is called directly)."""
    with bound_like_auth({"orgId": ORG, "userId": USER, "email": "user@corp.example"}):
        yield


def message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(
        part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        if not isinstance(part, dict) or part.get("type") == "text"
    )


class EchoChatModel(BaseChatModel):
    """Answers every call with the whole of what it was sent, so a byte the reader was not meant to see shows up in
    the answer. `script` (when set) answers call N instead, for tests that need a tool call or a stop."""

    calls: list[list[BaseMessage]] = Field(default_factory=list)
    script: list[AIMessage] = Field(default_factory=list)
    tag: str = "echo"

    @property
    def _llm_type(self) -> str:
        return "echo"

    def bind_tools(self, tools: list[Any], **kwargs: object) -> EchoChatModel:
        return self

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.calls.append(list(messages))
        index = len(self.calls) - 1
        if index < len(self.script):
            return self.script[index]
        return AIMessage(content=f"[{self.tag}] " + "\n=====\n".join(message_text(m) for m in messages))

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                  run_manager: object = None, **kwargs: object) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    async def _astream(self, messages: list[BaseMessage], stop: list[str] | None = None,
                       run_manager: object = None, **kwargs: object) -> AsyncIterator[ChatGenerationChunk]:
        message = self._next(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(
            content=message.content,
            tool_call_chunks=[
                {"name": c["name"], "args": json.dumps(c["args"]), "id": c["id"], "index": i}
                for i, c in enumerate(message.tool_calls)
            ],
        ))


def search_hit(vrid: str, text: str, *, block: int = 0, score: float = 0.9) -> dict[str, Any]:
    return {
        "content": text, "score": score,
        "metadata": {
            "virtualRecordId": vrid, "blockIndex": block, "blockType": "text", "recordId": f"rec-{vrid}",
            "recordName": f"Doc {vrid}", "origin": "UPLOAD", "connector": "KB", "mimeType": "text/plain",
            "orgId": ORG, "isBlockGroup": False,
        },
    }


def fake_record(vrid: str, text: str) -> dict[str, Any]:
    block = {
        "id": f"b-{vrid}", "index": 0, "type": "text", "format": "txt", "data": text,
        "citation_metadata": {"page_number": 1}, "comments": [], "children_records": [],
    }
    return {
        "id": f"rec-{vrid}", "frontend_url": f"https://example.test/records/rec-{vrid}", "record_name": f"Doc {vrid}",
        "context_metadata": f"Doc {vrid}", "block_containers": {"blocks": [block], "block_groups": []},
        "virtual_record_id": vrid, "org_id": ORG, "record_type": "FILE", "mime_type": "text/plain",
        "version": 0, "origin": "UPLOAD", "connector_name": "KB",
    }


@contextmanager
def chat_world(model: BaseChatModel, docs: dict[str, str], *, provider: str = "openai") -> Iterator[dict[str, Any]]:
    """Patches the outer edges; yields the keyword arguments for `askAIStream` (retrieval returns `docs`)."""
    kwargs = _route_kwargs()
    hits = [search_hit(v, t) for v, t in docs.items()]
    kwargs["retrieval_service"] = _mock_retrieval_service(hits)
    kwargs["retrieval_service"].search_with_filters.return_value["virtual_to_record_map"] = {
        v: {
            "id": f"rec-{v}", "_key": f"rec-{v}", "virtualRecordId": v, "recordType": "FILE", "recordName": f"Doc {v}.txt",
            "origin": "UPLOAD", "connectorName": "KB", "mimeType": "text/plain", "version": 0,
        }
        for v in docs
    }
    graph = _graph_provider()
    graph.get_document.return_value = {"isFile": True, "extension": "txt"}
    graph.get_nodes_by_field_in.return_value = []
    kwargs["graph_provider"] = graph
    records = {v: fake_record(v, t) for v, t in docs.items()}

    async def _get_record(self: object, virtual_record_id: str, org_id: str, *a: object, **k: object) -> dict[str, Any] | None:
        record = records.get(virtual_record_id)
        return None if record is None else json.loads(json.dumps(record))

    with ExitStack() as stack:
        stack.enter_context(patch(
            "app.modules.transformers.blob_storage.BlobStorage.get_record_from_storage", new=_get_record,
        ))
        for target, new in (
            ("app.utils.execute_query.has_sql_connector_configured", AsyncMock(return_value=False)),
            ("app.utils.fetch_slack_thread.has_slack_connector_configured", AsyncMock(return_value=False)),
            ("app.api.routes.chatbot.get_llm_for_chat", AsyncMock(return_value=(
                model, {"provider": provider, "isMultimodal": False, "contextLength": 128000}, {},
            ))),
        ):
            stack.enter_context(patch(target, new=new))
        yield kwargs


def real_request(
    body: dict[str, Any], *, org: str = ORG, user: str = USER, query_string: bytes = b"", email: str | None = None,
    role: str | None = None,
) -> Request:
    """A real Starlette request (its body readable more than once through `request_with_json_body`), as the route gets it.
    `role`: the caller's confirmed org role, as the auth middleware leaves it (absent: a member)."""
    payload = json.dumps(body).encode()
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.Event().wait()  # the client stays connected: `is_disconnected()` is answered by a cancelled wait
        return {"type": "http.disconnect"}

    app = SimpleNamespace(container=MagicMock(), state=SimpleNamespace())
    app.container.logger.return_value = logging.getLogger(__name__)
    scope = {
        "type": "http", "method": "POST", "path": "/api/v1/chat/stream", "headers": [], "query_string": query_string,
        "app": app, "state": {"user": {
            "orgId": org, "userId": user, "email": email or f"{user}@corp.example", **({"role": role} if role else {}),
        }},
    }
    return Request(scope, receive)


async def _identify(request: Any) -> None:  # noqa: ANN401
    """The route guard an edition puts in front of the loop (`require_identified_caller`), where it has one."""
    try:
        from app.api.middlewares.identified_caller import require_identified_caller
    except ImportError:
        return
    await require_identified_caller(request)


@dataclass
class Turn:
    events: dict[str, list[dict]]
    json_body: dict[str, Any] | None = None

    @property
    def answer(self) -> str:
        assert "RUN_ERROR" not in self.events, self.events.get("RUN_ERROR")
        if self.json_body is not None:
            return self.json_body["answer"]
        return self.events["RUN_FINISHED"][-1]["result"]["answer"]

    @property
    def final(self) -> dict[str, Any]:
        """The completion the client and Node read."""
        return self.json_body if self.json_body is not None else self.events["RUN_FINISHED"][-1]["result"]


async def run_turn(
    model: BaseChatModel, docs: dict[str, str], body: dict[str, Any], *, handler: Callable[..., Any] | None = None,
    on_search: Callable[[], None] | None = None, org: str = ORG, user: str = USER, query_string: bytes = b"", email: str | None = None,
    role: str | None = None,
) -> Turn:
    """One chat turn through `handler` (default: the shared `/chat/stream`; a test may pass an edition's route).

    `on_search` runs inside every retrieval call, where a retrieval cache would note its decision."""
    async def one_request() -> Turn:
        with chat_world(model, docs) as kwargs, bound_like_auth({"orgId": org, "userId": user}):
            if on_search is not None:
                service = kwargs["retrieval_service"]
                result = service.search_with_filters.return_value

                async def search(*a: object, **k: object) -> dict[str, Any]:
                    on_search()
                    return result

                service.search_with_filters.side_effect = search
            request = real_request(body, org=org, user=user, query_string=query_string, email=email, role=role)
            await _identify(request)
            response = await (handler or askAIStream)(request=request, **kwargs)
            if isinstance(response, StreamingResponse):
                return Turn(_events_by_name(await _drain(response)))
            return Turn({}, json.loads(response.body))

    # Its own task, as every HTTP request has: what the route sets in its context (an interceptor, a plan) dies with it.
    return await asyncio.create_task(one_request())
