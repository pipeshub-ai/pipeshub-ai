"""Unit tests for the shared embedding retry policy and the embedding server client."""

import logging
import ssl
import warnings
from collections.abc import Callable, Iterator
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from app.capacity.classes import CostClass
from app.config.constants.ai_models import (
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_EMBEDDING_SERVER_URL,
    EMBEDDING_SERVER_MAX_RETRIES,
    EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS,
)
from app.modules.parse_engine import pools
from app.services.messaging.backpressure import BackpressureCoordinator
from app.utils import embedding_server_client
from app.utils.embedding_retry import (
    await_with_retry,
    call_with_retry,
    is_retriable_embedding_error,
    retry_delay_seconds,
    signal_backpressure_if_rate_limited,
)
from app.utils.embedding_server_client import (
    EmbeddingServerEmbeddings,
    _embedding_server_base_url,
    _embedding_server_max_retries,
    _embedding_server_timeout,
    get_embedding_server_embeddings,
)
from app.utils.encryption.secret_key_ring import deployment_embedding_server_key
from harness_core.deadline import CONNECT_TIMEOUT_S


def _rate_limit_error(retry_after: str | None) -> openai.RateLimitError:
    response = MagicMock()
    response.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return openai.RateLimitError("rate limited", response=response, body=None)


class TestRetriableErrors:
    def test_connection_error_is_retriable(self):
        assert is_retriable_embedding_error(openai.APIConnectionError(request=MagicMock()))

    def test_timeout_is_retriable(self):
        assert is_retriable_embedding_error(openai.APITimeoutError(request=MagicMock()))

    def test_a_callers_own_attempt_deadline_is_retriable(self) -> None:
        assert is_retriable_embedding_error(TimeoutError())

    @pytest.mark.asyncio
    async def test_a_retried_timeout_is_named_in_the_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """A bare TimeoutError has no message, so the warning names its type instead."""
        attempts = []

        async def fn() -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError()
            return "ok"

        with patch("app.utils.embedding_retry.retry_delay_seconds", return_value=0), \
                caplog.at_level(logging.WARNING, logger="app.utils.embedding_retry"):
            assert await await_with_retry(
                fn, max_retries=2, operation="aembed_query", service_name="retrieval"
            ) == "ok"

        (note,) = [r for r in caplog.records if r.getMessage() == "embedding.retry"]
        assert (note.error_type, note.attempt, note.max_attempts) == ("TimeoutError", 1, 2)

    def test_a_retried_timeout_is_named_in_the_sync_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        attempts = []

        def fn() -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError()
            return "ok"

        with patch("app.utils.embedding_retry.retry_delay_seconds", return_value=0), \
                patch("app.utils.embedding_retry.time.sleep"), \
                caplog.at_level(logging.WARNING, logger="app.utils.embedding_retry"):
            assert call_with_retry(
                fn, max_retries=2, operation="embed_query", service_name="embedding-server"
            ) == "ok"

        assert "failed (attempt 1/2): TimeoutError;" in caplog.text

    def test_503_is_retriable(self):
        response = MagicMock()
        response.status_code = 503
        assert is_retriable_embedding_error(
            openai.APIStatusError("service unavailable", response=response, body=None)
        )

    def test_400_is_not_retriable(self):
        response = MagicMock()
        response.status_code = 400
        assert not is_retriable_embedding_error(
            openai.BadRequestError("bad request", response=response, body=None)
        )

    def test_500_is_not_retriable(self):
        response = MagicMock()
        response.status_code = 500
        assert not is_retriable_embedding_error(
            openai.InternalServerError(
                "Failed to generate embeddings: trust_remote_code required",
                response=response,
                body={"detail": "trust_remote_code=True required"},
            )
        )

    def test_502_is_retriable(self):
        response = MagicMock()
        response.status_code = 502
        assert is_retriable_embedding_error(
            openai.APIStatusError("bad gateway", response=response, body=None)
        )


class TestEmbeddingServerEmbeddingsRetry:
    def test_call_with_retry_retries_transient_failure(self):
        calls = {"count": 0}

        def _fn():
            calls["count"] += 1
            if calls["count"] == 1:
                raise openai.APIConnectionError(request=MagicMock())
            return [0.1, 0.2, 0.3]


        with patch("time.sleep", return_value=None):
            result = call_with_retry(
                _fn,
                max_retries=3,
                operation="embed_query",
                service_name="EmbeddingServer",
            )

        assert result == [0.1, 0.2, 0.3]
        assert calls["count"] == 2

    @pytest.mark.asyncio
    async def test_await_with_retry_retries_transient_failure(self):
        calls = {"count": 0}

        async def _fn():
            calls["count"] += 1
            if calls["count"] == 1:
                raise openai.APITimeoutError(request=MagicMock())
            return [0.4, 0.5, 0.6]


        with patch(
            "app.utils.embedding_retry.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            result = await await_with_retry(
                _fn,
                max_retries=3,
                operation="aembed_query",
                service_name="EmbeddingServer",
            )

        assert result == [0.4, 0.5, 0.6]
        assert calls["count"] == 2

    def test_call_with_retry_does_not_retry_client_errors(self):
        def _fn():
            response = MagicMock()
            response.status_code = 400
            raise openai.BadRequestError(
                "bad request", response=response, body={"detail": "invalid"}
            )


        with pytest.raises(openai.BadRequestError):
            call_with_retry(_fn, max_retries=3, operation="embed_query", service_name="EmbeddingServer")

    def test_call_with_retry_does_not_retry_500_application_errors(self):
        calls = {"count": 0}

        def _fn():
            calls["count"] += 1
            response = MagicMock()
            response.status_code = 500
            raise openai.InternalServerError(
                "Error code: 500 - trust_remote_code=True required",
                response=response,
                body={"detail": "trust_remote_code=True required"},
            )


        with pytest.raises(openai.InternalServerError):
            call_with_retry(_fn, max_retries=5, operation="embed_documents", service_name="EmbeddingServer")

        assert calls["count"] == 1


class TestEmbeddingServerConfig:
    def test_base_url_appends_v1_to_default(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_SERVER_URL", raising=False)
        assert _embedding_server_base_url() == f"{DEFAULT_EMBEDDING_SERVER_URL}/v1"

    def test_base_url_strips_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://embed:8002/")
        assert _embedding_server_base_url() == "http://embed:8002/v1"

    def test_base_url_preserves_existing_v1_suffix(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_URL", "http://embed:8002/v1")
        assert _embedding_server_base_url() == "http://embed:8002/v1"

    def test_max_retries_default(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_SERVER_MAX_RETRIES", raising=False)
        assert _embedding_server_max_retries() == EMBEDDING_SERVER_MAX_RETRIES

    def test_max_retries_from_env(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_MAX_RETRIES", "7")
        assert _embedding_server_max_retries() == 7

    def test_max_retries_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_MAX_RETRIES", "not-a-number")
        assert _embedding_server_max_retries() == EMBEDDING_SERVER_MAX_RETRIES

    def test_max_retries_clamps_to_minimum_one(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_MAX_RETRIES", "0")
        assert _embedding_server_max_retries() == 1

    def test_timeout_default(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_SERVER_TIMEOUT", raising=False)
        assert _embedding_server_timeout() == EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS

    def test_timeout_from_env(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_TIMEOUT", "45.5")
        assert _embedding_server_timeout() == 45.5

    def test_timeout_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_TIMEOUT", "bad")
        assert _embedding_server_timeout() == EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS

    def test_timeout_clamps_to_minimum_one(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_SERVER_TIMEOUT", "0.1")
        assert _embedding_server_timeout() == 1.0


class TestRetryDelaySeconds:
    def test_exponential_backoff(self):
        assert retry_delay_seconds(1) == 2.0
        assert retry_delay_seconds(2) == 4.0
        assert retry_delay_seconds(3) == 8.0

    def test_backoff_capped_at_thirty_seconds(self):
        assert retry_delay_seconds(10) == 30.0


class TestRetriableErrorsExtended:
    def test_rate_limit_is_retriable(self):
        assert is_retriable_embedding_error(openai.RateLimitError(
            "rate limited", response=MagicMock(), body=None
        ))

    def test_429_is_retriable(self):
        response = MagicMock()
        response.status_code = 429
        assert is_retriable_embedding_error(
            openai.APIStatusError("too many requests", response=response, body=None)
        )

    def test_504_is_retriable(self):
        response = MagicMock()
        response.status_code = 504
        assert is_retriable_embedding_error(
            openai.APIStatusError("gateway timeout", response=response, body=None)
        )

    def test_a_provider_request_timeout_is_retriable(self) -> None:
        """A 408 is the provider's own timeout, raised as a plain status error rather than an APITimeoutError."""
        response = MagicMock()
        response.status_code = 408
        assert is_retriable_embedding_error(
            openai.APIStatusError("Error code: 408", response=response, body={"error": {"code": "Timeout"}})
        )

    def test_non_openai_exception_is_not_retriable(self):
        assert not is_retriable_embedding_error(RuntimeError("boom"))

    def test_api_status_error_with_non_retriable_code(self):
        response = MagicMock()
        response.status_code = 404
        assert not is_retriable_embedding_error(
            openai.APIStatusError("not found", response=response, body=None)
        )


class TestRetryExhaustion:
    def test_call_with_retry_raises_after_all_attempts_exhausted(self):
        calls = {"count": 0}

        def _fn():
            calls["count"] += 1
            raise openai.APIConnectionError(request=MagicMock())


        with patch("time.sleep", return_value=None):
            with pytest.raises(openai.APIConnectionError):
                call_with_retry(_fn, max_retries=2, operation="embed_query", service_name="EmbeddingServer")

        assert calls["count"] == 2

    def test_call_with_retry_runtime_error_when_loop_skipped(self):

        with patch("app.utils.embedding_retry.range", return_value=iter([])):
            with pytest.raises(RuntimeError, match="failed without exception"):
                call_with_retry(lambda: None, max_retries=3, operation="embed_query", service_name="EmbeddingServer")

    @pytest.mark.asyncio
    async def test_await_with_retry_raises_after_all_attempts_exhausted(self):
        calls = {"count": 0}

        async def _fn():
            calls["count"] += 1
            raise openai.RateLimitError(
                "rate limited", response=MagicMock(), body=None
            )


        with patch(
            "app.utils.embedding_retry.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            with pytest.raises(openai.RateLimitError):
                await await_with_retry(
                    _fn, max_retries=2, operation="aembed_query",
                    service_name="EmbeddingServer",
                )

        assert calls["count"] == 2


class TestSignalBackpressureIfRateLimited:
    def test_signals_coordinator_on_429_with_retry_after(self):
        coordinator = BackpressureCoordinator()
        exc = _rate_limit_error("12")

        signal_backpressure_if_rate_limited(exc, service_name="EmbeddingServer", coordinator=coordinator)

        assert coordinator.is_paused() is True
        assert coordinator.paused_services == frozenset({"EmbeddingServer"})

    def test_no_coordinator_is_a_noop(self):
        exc = _rate_limit_error("12")
        signal_backpressure_if_rate_limited(exc, service_name="EmbeddingServer", coordinator=None)  # must not raise

    def test_non_rate_limit_error_does_not_signal(self):
        coordinator = BackpressureCoordinator()
        response = MagicMock()
        response.status_code = 503
        exc = openai.APIStatusError("service unavailable", response=response, body=None)

        signal_backpressure_if_rate_limited(exc, service_name="EmbeddingServer", coordinator=coordinator)

        assert coordinator.is_paused() is False

    def test_rate_limit_without_retry_after_does_not_signal(self):
        coordinator = BackpressureCoordinator()
        exc = _rate_limit_error(None)

        signal_backpressure_if_rate_limited(exc, service_name="EmbeddingServer", coordinator=coordinator)

        assert coordinator.is_paused() is False


class TestCallWithRetrySignalsBackpressure:
    def test_call_with_retry_signals_on_every_429_before_retrying(self):
        coordinator = BackpressureCoordinator()
        calls = {"count": 0}

        def _fn():
            calls["count"] += 1
            if calls["count"] == 1:
                raise _rate_limit_error("9")
            return [0.1]


        with patch("time.sleep", return_value=None):
            result = call_with_retry(
                _fn, max_retries=3, operation="embed_query", service_name="EmbeddingServer",
                backpressure_coordinator=coordinator,
            )

        assert result == [0.1]
        assert coordinator.paused_services == frozenset({"EmbeddingServer"})

    @pytest.mark.asyncio
    async def test_await_with_retry_signals_on_every_429_before_retrying(self):
        coordinator = BackpressureCoordinator()
        calls = {"count": 0}

        async def _fn():
            calls["count"] += 1
            if calls["count"] == 1:
                raise _rate_limit_error("9")
            return [0.2]


        with patch(
            "app.utils.embedding_retry.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            result = await await_with_retry(
                _fn, max_retries=3, operation="aembed_query", service_name="EmbeddingServer",
                backpressure_coordinator=coordinator,
            )

        assert result == [0.2]
        assert coordinator.paused_services == frozenset({"EmbeddingServer"})


class TestEmbeddingServerEmbeddingsBackpressure:
    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_uses_default_coordinator_when_none_passed(self, mock_openai_cls):
        from app.services.messaging.backpressure import (
            get_default_backpressure_coordinator,
        )

        client = EmbeddingServerEmbeddings(max_retries=1)

        assert client._backpressure_coordinator is get_default_backpressure_coordinator()

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_explicit_coordinator_overrides_default(self, mock_openai_cls):
        coordinator = BackpressureCoordinator()
        client = EmbeddingServerEmbeddings(max_retries=1, backpressure_coordinator=coordinator)

        assert client._backpressure_coordinator is coordinator

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_embed_query_signals_coordinator_on_rate_limit(self, mock_openai_cls):
        coordinator = BackpressureCoordinator()
        mock_inner = MagicMock()
        mock_inner.embed_query.side_effect = [_rate_limit_error("6"), [0.9]]
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=2, backpressure_coordinator=coordinator)

        with patch("time.sleep", return_value=None):
            result = client.embed_query("hello")

        assert result == [0.9]
        assert coordinator.paused_services == frozenset({"EmbeddingServer"})


class TestEmbeddingServerEmbeddings:
    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_init_uses_defaults(self, mock_openai_cls, monkeypatch):
        monkeypatch.delenv("EMBEDDING_SERVER_MAX_RETRIES", raising=False)
        monkeypatch.delenv("EMBEDDING_SERVER_TIMEOUT", raising=False)

        client = EmbeddingServerEmbeddings()

        assert client.model == DEFAULT_EMBEDDING_MODEL
        assert client.max_retries == EMBEDDING_SERVER_MAX_RETRIES
        assert client.timeout == EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS
        assert client.trust_remote_code is False
        documents_call, query_call = mock_openai_cls.call_args_list
        expected = {
            "model": DEFAULT_EMBEDDING_MODEL,
            "api_key": deployment_embedding_server_key(),
            "base_url": _embedding_server_base_url(),
            "check_embedding_ctx_length": False,
            "max_retries": 0,
            "timeout": httpx.Timeout(EMBEDDING_SERVER_REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_S),
            "model_kwargs": {},
        }
        clients = {"http_client": ANY, "http_async_client": ANY}
        assert documents_call.kwargs == {**expected, **clients}
        assert query_call.kwargs == {
            **expected,
            **clients,
            "default_headers": {"X-Embedding-Priority": "query"},
        }

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_init_with_explicit_params_and_trust_remote_code(self, mock_openai_cls):
        client = EmbeddingServerEmbeddings(
            model="custom-model",
            max_retries=4,
            timeout=120.0,
            trust_remote_code=True,
        )

        assert client.model == "custom-model"
        assert client.max_retries == 4
        assert client.timeout == 120.0
        assert client.trust_remote_code is True
        documents_call, query_call = mock_openai_cls.call_args_list
        expected = {
            "model": "custom-model",
            "api_key": deployment_embedding_server_key(),
            "base_url": _embedding_server_base_url(),
            "check_embedding_ctx_length": False,
            "max_retries": 0,
            "timeout": httpx.Timeout(120.0, connect=CONNECT_TIMEOUT_S),
            "model_kwargs": {"extra_body": {"trust_remote_code": True}},
        }
        clients = {"http_client": ANY, "http_async_client": ANY}
        assert documents_call.kwargs == {**expected, **clients}
        assert query_call.kwargs == {
            **expected,
            **clients,
            "default_headers": {"X-Embedding-Priority": "query"},
        }

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_queries_are_marked_and_documents_are_not(self, mock_openai_cls) -> None:
        """The server encodes marked requests ahead of indexing batches."""
        documents_client, query_client = MagicMock(), MagicMock()
        mock_openai_cls.side_effect = [documents_client, query_client]
        documents_client.embed_documents.return_value = [[0.1]]
        query_client.embed_query.return_value = [0.2]

        client = EmbeddingServerEmbeddings(max_retries=1)
        client.embed_documents(["a passage"])
        client.embed_query("a question")

        documents_client.embed_documents.assert_called_once_with(["a passage"])
        query_client.embed_query.assert_called_once_with("a question")
        documents_client.embed_query.assert_not_called()

    @pytest.mark.asyncio
    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    async def test_async_queries_are_marked_too(self, mock_openai_cls) -> None:
        documents_client, query_client = MagicMock(), MagicMock()
        mock_openai_cls.side_effect = [documents_client, query_client]
        query_client.aembed_query = AsyncMock(return_value=[0.2])
        documents_client.aembed_query = AsyncMock()

        client = EmbeddingServerEmbeddings(max_retries=1)
        assert await client.aembed_query("a question") == [0.2]
        documents_client.aembed_query.assert_not_awaited()

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_embed_documents_delegates_to_inner(self, mock_openai_cls):
        mock_inner = MagicMock()
        mock_inner.embed_documents.return_value = [[0.1, 0.2], [0.3, 0.4]]
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=1)
        result = client.embed_documents(["hello", "world"])

        assert result == [[0.1, 0.2], [0.3, 0.4]]
        mock_inner.embed_documents.assert_called_once_with(["hello", "world"])

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    def test_embed_query_delegates_to_inner(self, mock_openai_cls):
        mock_inner = MagicMock()
        mock_inner.embed_query.return_value = [0.5, 0.6]
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=1)
        result = client.embed_query("query text")

        assert result == [0.5, 0.6]
        mock_inner.embed_query.assert_called_once_with("query text")

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    @pytest.mark.asyncio
    async def test_aembed_documents_delegates_to_inner(self, mock_openai_cls):
        mock_inner = MagicMock()
        mock_inner.aembed_documents = AsyncMock(return_value=[[0.7], [0.8]])
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=1)
        result = await client.aembed_documents(["async", "docs"])

        assert result == [[0.7], [0.8]]
        mock_inner.aembed_documents.assert_awaited_once_with(["async", "docs"])

    @patch("app.utils.embedding_retry.asyncio.sleep", new_callable=AsyncMock)
    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    @pytest.mark.asyncio
    async def test_aembed_documents_single_attempt_fails_at_once_without_a_backoff_sleep(
        self, mock_openai_cls: MagicMock, sleep: AsyncMock
    ) -> None:
        mock_inner = MagicMock()
        mock_inner.aembed_documents = AsyncMock(side_effect=openai.APIConnectionError(request=MagicMock()))
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=3)
        with pytest.raises(openai.APIConnectionError):
            await client.aembed_documents(["x"], single_attempt=True)

        assert mock_inner.aembed_documents.await_count == 1
        sleep.assert_not_awaited()

    @patch("app.utils.embedding_server_client.OpenAIEmbeddings")
    @pytest.mark.asyncio
    async def test_aembed_query_delegates_to_inner(self, mock_openai_cls):
        mock_inner = MagicMock()
        mock_inner.aembed_query = AsyncMock(return_value=[0.9, 1.0])
        mock_openai_cls.return_value = mock_inner

        client = EmbeddingServerEmbeddings(max_retries=1)
        result = await client.aembed_query("async query")

        assert result == [0.9, 1.0]
        mock_inner.aembed_query.assert_awaited_once_with("async query")


class TestGetEmbeddingServerEmbeddings:
    @patch("app.utils.embedding_server_client.EmbeddingServerEmbeddings")
    def test_factory_returns_configured_client(self, mock_cls):
        mock_instance = MagicMock()
        mock_cls.return_value = mock_instance

        result = get_embedding_server_embeddings(
            "my-model",
            trust_remote_code=True,
        )

        mock_cls.assert_called_once_with(
            model="my-model",
            trust_remote_code=True,
        )
        assert result is mock_instance



class _FakeEmbeddingServer:
    """A real HTTP server answering what the client asks of the embedding server."""

    def __init__(self, models: list[dict], counts: dict | None = None, fail_models: bool = False) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        outer = self
        self.requests: list[tuple[str, str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                outer.requests.append(("GET", self.path, {"auth": self.headers.get("Authorization")}))
                if fail_models:
                    self._send(500, {"error": {"message": "down"}})
                else:
                    self._send(200, {"object": "list", "data": models})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(("POST", self.path, body))
                if self.path == "/v1/embeddings":
                    data = [{"object": "embedding", "index": i, "embedding": [0.5]} for i in range(len(body["input"]))]
                    usage = {"prompt_tokens": 1, "total_tokens": 1}
                    self._send(200, {"object": "list", "model": body["model"], "data": data, "usage": usage})
                    return
                self._send(200, {"model": body["model"], "counts": [(counts or {}).get(t, 1) for t in body["input"]]})

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def embedding_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., _FakeEmbeddingServer]]:
    servers: list[_FakeEmbeddingServer] = []

    def start(*args: object, **kwargs: object) -> _FakeEmbeddingServer:
        server = _FakeEmbeddingServer(*args, **kwargs)
        servers.append(server)
        monkeypatch.setenv("EMBEDDING_SERVER_URL", server.url)
        return server

    yield start
    for server in servers:
        server.close()


def _model(name: str, limit: int | None) -> dict:
    return {"id": name, "object": "model", "created": 1, "owned_by": "pipeshub", "max_seq_length": limit}


class TestMaxInputTokens:
    @pytest.mark.asyncio
    async def test_reads_the_limit_of_its_own_model_over_http(self, embedding_server) -> None:
        server = embedding_server([_model("other", 128), _model("m", 512)])
        client = EmbeddingServerEmbeddings(model="m")
        assert await client.max_input_tokens() == 512
        assert server.requests[0][:2] == ("GET", "/v1/models")
        assert server.requests[0][2]["auth"] == f"Bearer {deployment_embedding_server_key()}"

    @pytest.mark.asyncio
    async def test_reads_the_prompt_overhead_next_to_the_limit(self, embedding_server) -> None:
        embedding_server([{**_model("m", 512), "prompt_tokens": 9}])
        client = EmbeddingServerEmbeddings(model="m")
        assert client.prompt_tokens == 0
        assert await client.max_input_tokens() == 512
        assert client.prompt_tokens == 9

    @pytest.mark.asyncio
    async def test_none_when_the_server_does_not_say(self, embedding_server) -> None:
        embedding_server([_model("m", None)])
        assert await EmbeddingServerEmbeddings(model="m").max_input_tokens() is None
        assert await EmbeddingServerEmbeddings(model="not-loaded").max_input_tokens() is None

    @pytest.mark.asyncio
    async def test_none_and_logged_when_the_server_errors(self, embedding_server, caplog: pytest.LogCaptureFixture) -> None:
        embedding_server([], fail_models=True)
        with caplog.at_level(logging.ERROR):
            assert await EmbeddingServerEmbeddings(model="m").max_input_tokens() is None
        assert "did not report" in caplog.text

    @pytest.mark.asyncio
    async def test_the_default_model_client_reports_the_limit(self, embedding_server) -> None:
        from app.utils.aimodels import get_default_embedding_model

        embedding_server([_model(DEFAULT_EMBEDDING_MODEL, 512)])
        assert await get_default_embedding_model().max_input_tokens() == 512


class TestReadPrecision:
    @pytest.mark.asyncio
    async def test_reads_the_precision_of_its_own_model(self, embedding_server) -> None:
        embedding_server([{**_model("other", 128), "precision": "fp32"}, {**_model("m", 512), "precision": "int8-w"}])
        client = EmbeddingServerEmbeddings(model="m")
        assert client.precision is None
        assert await client.read_precision() == "int8-w"
        assert client.precision == "int8-w"

    @pytest.mark.asyncio
    async def test_none_when_the_server_does_not_say(self, embedding_server) -> None:
        embedding_server([_model("m", 512)])
        client = EmbeddingServerEmbeddings(model="m")
        client.precision = "int8-w"
        # A server that says nothing about the model (it is not loaded) does not erase what was known.
        assert await client.read_precision() == "int8-w"
        assert client.precision == "int8-w"

    @pytest.mark.asyncio
    async def test_none_and_logged_when_the_server_errors(self, embedding_server, caplog: pytest.LogCaptureFixture) -> None:
        embedding_server([], fail_models=True)
        with caplog.at_level(logging.WARNING):
            assert await EmbeddingServerEmbeddings(model="m").read_precision() is None
        assert "weight precision" in caplog.text


class TestListingLoadsTheCaBundleOnce:
    """Each listing opens and closes its own client; the certificates behind it are loaded once per process."""

    @pytest.fixture(autouse=True)
    def _fresh_context(self) -> Iterator[None]:
        embedding_server_client._listing_ssl_context.cache_clear()
        yield
        embedding_server_client._listing_ssl_context.cache_clear()

    @pytest.mark.asyncio
    async def test_repeated_polls_share_one_context(self, embedding_server) -> None:
        server = embedding_server([_model("m", 512)])
        with patch("ssl.create_default_context", wraps=ssl.create_default_context) as load:
            for _ in range(3):
                assert [item.id for item in await embedding_server_client.list_embedding_server_models()] == ["m"]
        assert load.call_count == 1
        assert [request[:2] for request in server.requests] == [("GET", "/v1/models")] * 3
        assert server.requests[0][2]["auth"] == f"Bearer {deployment_embedding_server_key()}"

    @pytest.mark.asyncio
    async def test_the_clients_own_listings_share_it_too(self, embedding_server) -> None:
        embedding_server([{**_model("m", 512), "precision": "fp32"}])
        client = EmbeddingServerEmbeddings(model="m")
        with patch("ssl.create_default_context", wraps=ssl.create_default_context) as load:
            assert await client.read_precision() == "fp32"
            assert await client.max_input_tokens() == 512
            assert client._listed_model_sync().id == "m"
        assert load.call_count == 1


class TestPrecisionAfterReconnect:
    """A restarted server may load another precision; the stamp must follow it."""

    @staticmethod
    def _client(inner_calls):  # noqa: ANN205
        with patch("app.utils.embedding_server_client.OpenAIEmbeddings") as cls:
            inner = MagicMock()
            inner.aembed_documents = AsyncMock(side_effect=inner_calls)
            cls.return_value = inner
            client = EmbeddingServerEmbeddings(model="m", max_retries=2)
        client.precision = "int8-w"
        return client

    @pytest.mark.asyncio
    async def test_rereads_after_a_lost_connection(self, embedding_server) -> None:
        embedding_server([{**_model("m", 512), "precision": "fp32"}])
        lost = openai.APIConnectionError(request=MagicMock())
        client = self._client([lost, [[0.1]]])
        with patch("app.utils.embedding_retry.asyncio.sleep", new=AsyncMock()):
            assert await client.aembed_documents(["a"]) == [[0.1]]
        assert client.precision == "fp32"

    @pytest.mark.asyncio
    async def test_does_not_reread_on_healthy_batches(self, embedding_server) -> None:
        server = embedding_server([{**_model("m", 512), "precision": "fp32"}])
        client = self._client([[[0.1]], [[0.2]]])
        await client.aembed_documents(["a"])
        await client.aembed_documents(["b"])
        assert client.precision == "int8-w"
        assert server.requests == []

    @pytest.mark.asyncio
    async def test_keeps_trying_while_the_read_fails(self, embedding_server) -> None:
        embedding_server([], fail_models=True)
        lost = openai.APIConnectionError(request=MagicMock())
        client = self._client([lost, [[0.1]]])
        with patch("app.utils.embedding_retry.asyncio.sleep", new=AsyncMock()):
            await client.aembed_documents(["a"])
        assert client._precision_stale is True


class TestTrustRemoteCodeOnTheRequest:
    """Against the real OpenAIEmbeddings: the setting reaches the server and building the clients warns of nothing."""

    @pytest.mark.parametrize("trust_remote_code", [False, True])
    def test_sent_only_when_on_and_without_a_library_warning(
        self, embedding_server: Callable[..., _FakeEmbeddingServer], *, trust_remote_code: bool,
    ) -> None:
        server = embedding_server([])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            client = EmbeddingServerEmbeddings(model="m", max_retries=1, trust_remote_code=trust_remote_code)
            assert client.embed_documents(["a"]) == [[0.5]]
            assert client.embed_query("q") == [0.5]
            pools.set_class(CostClass.LARGE)
            try:
                assert client.embed_documents(["b"]) == [[0.5]]
            finally:
                pools.set_class(None)

        assert [str(w.message) for w in caught if "extra_body" in str(w.message)] == []
        assert [path for _, path, _ in server.requests] == ["/v1/embeddings"] * 3
        expected = True if trust_remote_code else None
        assert [body.get("trust_remote_code") for _, _, body in server.requests] == [expected] * 3


class TestCountTokens:
    def test_counts_come_from_the_servers_tokenizer(self, embedding_server) -> None:
        server = embedding_server([], counts={"a": 3, "b": 9})
        assert EmbeddingServerEmbeddings(model="m").count_tokens(["a", "b"]) == [3, 9]
        method, path, body = server.requests[0]
        assert (method, path, body["model"], body["input"]) == ("POST", "/v1/tokenize", "m", ["a", "b"])
