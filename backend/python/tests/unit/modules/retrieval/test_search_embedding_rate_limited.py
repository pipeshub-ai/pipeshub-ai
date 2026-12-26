"""A query embedding the provider keeps rate limiting, refuses or cannot serve, end to end: a local server answers every call
with a 429 (another 4xx, or a 5xx), the real OpenAI client and the real retry run against it, and search answers a 503 that says what to do,
not an unexplained 500."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import botocore.exceptions
import httpx
import openai
import pytest
import requests

from app.agents.chat_modes import prefetch
from app.api.routes.search import (
    RetrieveQuery,
    SearchQuery,
    _failed_search_headers,
    retrieve,
    search,
)
from app.config.configuration_service import ConfigStoreUnavailable
from app.core.org_context import OrgContext, bind
from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import retrieval_service as retrieval
from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
from app.utils.aimodels import get_embedding_model
from app.utils.custom_embeddings import VoyageAPIError
from app.utils.llm import LLMUnavailableError
from harness_core.deadline import DependencyTimeout
from tests.support.log_capture import assert_not_logged, failure_line
from tests.unit.modules.retrieval import test_source_diversity as search_world

if TYPE_CHECKING:
    from collections.abc import Iterator

_PROVIDER_WORDS = "Rate limit reached for gateway-key-team-7 on tokens per min"


class _Provider:
    """An OpenAI-compatible embeddings endpoint. Refuses the first ``refusals`` calls, then answers."""

    def __init__(self) -> None:
        self.status = 429
        self.headers: dict[str, str] = {}
        self.error: dict[str, Any] = {"message": _PROVIDER_WORDS, "type": "tokens", "code": "rate_limit_exceeded"}
        self.refusals = 10**6
        self.calls = 0
        world = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                world.calls += 1
                refused = world.calls <= world.refusals
                body = json.dumps(
                    {"error": world.error} if refused else
                    {"object": "list", "model": "m", "usage": {"prompt_tokens": 1, "total_tokens": 1},
                     "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * 4}]},
                ).encode()
                self.send_response(world.status if refused else 200)
                for name, value in (world.headers if refused else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def provider() -> Iterator[_Provider]:
    server = _Provider()
    try:
        yield server
    finally:
        server.close()


async def _search(provider: _Provider, sleep: AsyncMock | None = None) -> dict[str, Any]:
    service = search_world._service(search_world._FakeStore())
    service.get_embedding_model_instance = AsyncMock(return_value=get_embedding_model("openAI", {
        "provider": "openAI",
        "configuration": {"model": "text-embedding-3-small", "apiKey": "sk-test", "endpoint": provider.url},
    }, sdk_retries=0))
    service._cached_embedding_is_local = False
    service.logger = logging.getLogger("test.search")
    retrieval._user_cache.clear()
    with patch.object(retrieval, "describe_search_records", AsyncMock()), \
            patch.object(asyncio, "sleep", sleep or AsyncMock()):
        return await service.search_with_filters(["quarterly plan"], "alice", search_world.ORG, limit=5)


async def test_a_rate_limited_query_embedding_answers_503_try_again(
    provider: _Provider, caplog: pytest.LogCaptureFixture,
) -> None:
    provider.headers = {"Retry-After": "12"}
    sleep = AsyncMock()
    with caplog.at_level(logging.INFO):
        result = await _search(provider, sleep)

    # A throttle is retried past the usual attempts, until the window has been slept.
    assert provider.calls > retrieval._RETRIEVAL_EMBED_MAX_RETRIES
    assert sum(c.args[0] for c in sleep.await_args_list) == retrieval.QUERY_EMBEDDING_THROTTLE_WINDOW_SECONDS
    assert result["status"] == Status.EMBEDDING_RATE_LIMITED.value
    assert result["status_code"] == 503
    assert result["message"] == retrieval.EMBEDDING_RATE_LIMITED_MESSAGE
    assert result["searchResults"] == []
    assert _failed_search_headers(result) == {"Retry-After": "60"}
    # The provider's own words name the account; neither the answer nor the log repeats them.
    assert "gateway-key" not in json.dumps(result)
    assert "search.failed" in caplog.text
    assert "gateway-key" not in caplog.text


@pytest.mark.parametrize("value", [
    None, "0", "1", "12", "3600", "inf", "-inf", "nan", "1e400", "-5", "", "99999999999999999999", "<script>",
    "12 ; gateway-key-team-7", "Wed, 21 Oct 2099 07:28:00 GMT",
])
async def test_the_wait_is_fixed_whatever_the_provider_says(provider: _Provider, value: str | None) -> None:
    provider.headers = {"Set-Cookie": "sid=gateway-key-team-7", "X-Request-Id": "gateway-key-team-7"}
    if value is not None:
        provider.headers["Retry-After"] = value

    result = await _search(provider)

    assert result["status"] == Status.EMBEDDING_RATE_LIMITED.value
    assert _failed_search_headers(result) == {"Retry-After": "60"}
    assert "retryAfter" not in result
    assert "gateway-key" not in json.dumps(result)


@pytest.mark.parametrize("status", [
    s for s in Status if s not in {Status.EMBEDDING_RATE_LIMITED, Status.EMBEDDING_TIMED_OUT}
])
def test_no_other_failed_search_names_a_wait(status: Status) -> None:
    assert _failed_search_headers({"status": status.value, "retryAfter": 12}) is None


def _route_request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "user1", "orgId": "org1", "email": "dev@example.com"}
    request.app.container.logger.return_value = MagicMock()
    return request


def _retrieval_answering(results: dict[str, Any]) -> MagicMock:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value=dict(results))
    return retrieval


async def test_the_search_route_sends_the_wait_with_its_503(provider: _Provider) -> None:
    provider.headers = {"Retry-After": "3600", "X-Request-Id": "gateway-key-team-7"}
    limited = await _search(provider)

    response = await search(
        request=_route_request(), body=SearchQuery(query="q", rewriteQuery=False),
        retrieval_service=_retrieval_answering(limited), graph_provider=MagicMock(),
    )

    assert response.status_code == 503
    assert response.headers.get("retry-after") == "60"
    assert response.headers.get("x-request-id") is None
    assert json.loads(response.body)["message"] == retrieval.EMBEDDING_RATE_LIMITED_MESSAGE
    assert b"gateway-key" not in response.body


async def test_the_retrieve_route_sends_the_wait_and_only_the_message(provider: _Provider) -> None:
    limited = await _search(provider)

    with patch("app.api.routes.search.setup_query_transformation"), bind(
        OrgContext("org1", "user1", "user", "jwt", "req-1"),
    ):
        response = await retrieve(
            request=_route_request(), body=RetrieveQuery(query="q"),
            retrieval_service=_retrieval_answering(limited), graph_provider=MagicMock(),
        )

    assert response.status_code == 503
    assert response.headers.get("retry-after") == "60"
    assert json.loads(response.body) == {"message": retrieval.EMBEDDING_RATE_LIMITED_MESSAGE}


async def test_another_503_from_the_routes_names_no_wait() -> None:
    unavailable = {
        "searchResults": [], "records": [], "status": Status.SEARCH_INDEX_UNAVAILABLE.value, "status_code": 503,
        "message": "The search index could not be reached.",
    }

    searched = await search(
        request=_route_request(), body=SearchQuery(query="q", rewriteQuery=False),
        retrieval_service=_retrieval_answering(unavailable), graph_provider=MagicMock(),
    )
    with patch("app.api.routes.search.setup_query_transformation"), bind(
        OrgContext("org1", "user1", "user", "jwt", "req-1"),
    ):
        retrieved = await retrieve(
            request=_route_request(), body=RetrieveQuery(query="q"),
            retrieval_service=_retrieval_answering(unavailable), graph_provider=MagicMock(),
        )

    assert (searched.status_code, retrieved.status_code) == (503, 503)
    assert searched.headers.get("retry-after") is None
    assert retrieved.headers.get("retry-after") is None


async def test_a_limit_that_lifts_during_the_retries_is_not_an_error(provider: _Provider) -> None:
    provider.refusals = retrieval._RETRIEVAL_EMBED_MAX_RETRIES - 1

    assert (await _search(provider))["status_code"] == 200


async def test_a_limit_that_outlasts_three_attempts_still_answers(provider: _Provider) -> None:
    """An indexing run holding the key at its quota: the query's 429s outlast the old three quick attempts."""
    provider.refusals = retrieval._RETRIEVAL_EMBED_MAX_RETRIES + 1

    assert (await _search(provider))["status_code"] == 200
    assert provider.calls == retrieval._RETRIEVAL_EMBED_MAX_RETRIES + 2


async def test_out_of_credit_is_still_its_own_answer(provider: _Provider) -> None:
    provider.error = {"message": "x", "type": "insufficient_quota", "code": "insufficient_quota"}

    assert (await _search(provider))["status"] == Status.EMBEDDING_OUT_OF_CREDIT.value


@pytest.mark.parametrize(("status", "error_class"), [
    (500, "upstream_5xx"), (502, "upstream_5xx"), (503, "unavailable"),
])
async def test_an_embedding_model_that_cannot_serve_the_query_is_named(
    provider: _Provider, caplog: pytest.LogCaptureFixture, status: int, error_class: str,
) -> None:
    """The local embedding server answers a 500 when its model is not installed and downloads are off."""
    provider.status = status
    provider.error = {"message": "gateway-key-team-7 is down", "type": "server_error", "code": None}

    with caplog.at_level(logging.INFO):
        result = await _search(provider)

    assert (result["status"], result["status_code"]) == (Status.EMBEDDING_UNAVAILABLE.value, 503)
    assert result["message"] == retrieval.EMBEDDING_DOWN_MESSAGE
    assert result["searchResults"] == []
    assert "gateway-key" not in json.dumps(result)
    failure_line(caplog.records, "search.failed", error_class, logging.WARNING, "gateway-key")
    assert_not_logged(caplog.records, "gateway-key")


async def test_an_embedding_server_that_cannot_be_reached_is_named(provider: _Provider) -> None:
    with socket.socket() as unlistened:  # bound and never listening, so a connection to it is refused
        unlistened.bind(("127.0.0.1", 0))
        provider.url = f"http://127.0.0.1:{unlistened.getsockname()[1]}/v1"
        result = await _search(provider)

    assert (result["status"], result["status_code"]) == (Status.EMBEDDING_UNAVAILABLE.value, 503)
    assert result["message"] == retrieval.EMBEDDING_DOWN_MESSAGE


async def test_a_504_from_the_embedding_server_is_a_model_that_took_too_long(provider: _Provider) -> None:
    provider.status = 504

    assert (await _search(provider))["status"] == Status.EMBEDDING_TIMED_OUT.value


@pytest.mark.parametrize("error", [DependencyTimeout("embedding", 60.0), VoyageAPIError("x", status_code=408)])
def test_a_call_that_ran_out_of_time_is_named_whichever_provider_says_so(error: Exception) -> None:
    with pytest.raises(retrieval.QueryEmbeddingTimedOutError), retrieval._naming_provider_failures():
        raise error


@pytest.mark.parametrize("error", [ConfigStoreUnavailable("k", read=True), RuntimeError("a bug")])
def test_a_failure_that_is_not_the_model_s_is_not_blamed_on_it(error: Exception) -> None:
    with pytest.raises(type(error)) as raised, retrieval._naming_provider_failures():
        raise error
    assert raised.value is error


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_a_refused_query_embedding_names_the_embedding_model(
    provider: _Provider, caplog: pytest.LogCaptureFixture, status: int,
) -> None:
    provider.status = status
    provider.error = {"message": "gateway-key-team-7 may not do this", "type": "invalid_request_error", "code": None}

    with caplog.at_level(logging.INFO):
        result = await _search(provider)

    assert provider.calls == 1  # a refusal comes back unchanged, so it is not sent again
    assert (result["status"], result["status_code"]) == (Status.EMBEDDING_REFUSED.value, 503)
    assert result["message"] == retrieval.EMBEDDING_REFUSED_MESSAGE
    assert result["searchResults"] == []
    assert "gateway-key" not in json.dumps(result)
    assert "search.failed" in caplog.text
    assert "gateway-key" not in caplog.text


async def test_the_routes_send_the_refusal_sentence_and_no_wait(provider: _Provider) -> None:
    provider.status = 400
    provider.error = {"message": "x", "type": "invalid_request_error", "code": None}
    refused = await _search(provider)

    searched = await search(
        request=_route_request(), body=SearchQuery(query="q", rewriteQuery=False),
        retrieval_service=_retrieval_answering(refused), graph_provider=MagicMock(),
    )
    with patch("app.api.routes.search.setup_query_transformation"), bind(
        OrgContext("org1", "user1", "user", "jwt", "req-1"),
    ):
        retrieved = await retrieve(
            request=_route_request(), body=RetrieveQuery(query="q"),
            retrieval_service=_retrieval_answering(refused), graph_provider=MagicMock(),
        )

    for response in (searched, retrieved):
        assert response.status_code == 503
        assert json.loads(response.body)["message"] == retrieval.EMBEDDING_REFUSED_MESSAGE
        assert response.headers.get("retry-after") is None


@pytest.mark.parametrize(("error", "refused"), [
    (VoyageAPIError("x", status_code=400), True),
    (VoyageAPIError("x", status_code=408), False),
    (VoyageAPIError("x", status_code=429), False),
    (VoyageAPIError("x", status_code=503), False),
    (RuntimeError("no status"), False),
])
def test_what_counts_as_a_refusal(error: Exception, refused: bool) -> None:
    assert EmbeddingGateway.is_refusal(error) is refused


async def test_a_429_that_is_not_the_embedding_is_not_blamed_on_it() -> None:
    class _Refused(Exception):
        status_code = 429

    service = search_world._service(search_world._FakeStore())
    service.get_embedding_model_instance = AsyncMock(side_effect=_Refused())
    retrieval._user_cache.clear()

    result = await service.search_with_filters(["quarterly plan"], "alice", search_world.ORG, limit=5)

    assert result["status"] == Status.ERROR.value


async def test_a_provider_that_is_not_asked_is_said_to_be_unavailable() -> None:
    service = search_world._service(search_world._FakeStore())
    service.get_embedding_model_instance = AsyncMock(side_effect=LLMUnavailableError("internal words", sent=False))
    retrieval._user_cache.clear()

    result = await service.search_with_filters(["quarterly plan"], "alice", search_world.ORG, limit=5)

    assert (result["status_code"], result["message"]) == (503, retrieval.EMBEDDING_UNAVAILABLE_MESSAGE)


@pytest.mark.parametrize(
    "status", [Status.EMBEDDING_RATE_LIMITED, Status.EMBEDDING_REFUSED, Status.EMBEDDING_UNAVAILABLE],
)
def test_chat_treats_it_as_a_search_that_failed_not_one_that_found_nothing(status: Status) -> None:
    assert status.value in prefetch._SEARCH_FAILED_STATUSES


@pytest.mark.parametrize("message", [
    retrieval.EMBEDDING_RATE_LIMITED_MESSAGE, retrieval.EMBEDDING_REFUSED_MESSAGE, retrieval.EMBEDDING_TIMED_OUT_MESSAGE,
    retrieval.EMBEDDING_UNAVAILABLE_MESSAGE,
    retrieval.EMBEDDING_DOWN_MESSAGE,
])
def test_the_gateway_repeats_the_message_word_for_word(message: str) -> None:
    gateway = Path(__file__).resolve().parents[6] / "backend/nodejs/apps/src/libs/errors/reader-friendly.ts"
    if not gateway.exists():
        pytest.skip("the Node sources are not in this checkout")
    assert message in gateway.read_text(encoding="utf-8")


@pytest.mark.parametrize("local", [False, True])
async def test_a_query_embedding_that_takes_too_long_answers_503_try_again(
    provider: _Provider, monkeypatch: pytest.MonkeyPatch, local: bool,
) -> None:
    monkeypatch.setattr(retrieval, "QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(retrieval, "LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS", 0.05)

    async def never_answers(_text: str) -> None:
        await asyncio.Event().wait()

    hanging = MagicMock(aembed_query=never_answers)
    service = search_world._service(search_world._FakeStore())
    service.get_embedding_model_instance = AsyncMock(return_value=hanging)
    service._cached_embedding_is_local = local
    retrieval._user_cache.clear()

    with patch.object(retrieval, "describe_search_records", AsyncMock()), patch.object(asyncio, "sleep", AsyncMock()):
        slow = await service.search_with_filters(["quarterly plan"], "alice", search_world.ORG, limit=5)

    assert (slow["status"], slow["status_code"]) == (Status.EMBEDDING_TIMED_OUT.value, 503)
    assert slow["message"] == retrieval.EMBEDDING_TIMED_OUT_MESSAGE
    assert slow["status"] in prefetch._SEARCH_FAILED_STATUSES

    response = await search(
        request=_route_request(), body=SearchQuery(query="q", rewriteQuery=False),
        retrieval_service=_retrieval_answering(slow), graph_provider=MagicMock(),
    )
    assert response.status_code == 503
    assert response.headers.get("retry-after") == "60"
    assert json.loads(response.body)["message"] == retrieval.EMBEDDING_TIMED_OUT_MESSAGE


@pytest.mark.parametrize("error", [
    openai.APITimeoutError(request=httpx.Request("POST", "http://embeddings.test")),
    httpx.ConnectTimeout("x"),
    VoyageAPIError("x", status_code=504),
    requests.exceptions.ConnectTimeout("connect timed out"),
    requests.exceptions.ReadTimeout("read timed out"),
    botocore.exceptions.ConnectTimeoutError(endpoint_url="http://embeddings.test"),
    botocore.exceptions.ReadTimeoutError(endpoint_url="http://embeddings.test"),
])
def test_a_timeout_of_the_providers_own_client_counts_too(error: Exception) -> None:
    with pytest.raises(retrieval.QueryEmbeddingTimedOutError), retrieval._naming_provider_failures():
        raise error
