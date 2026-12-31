"""Tests for ParsingClient HTTP client."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest

from app.config.constants.service import TokenScopes
from app.models.blocks import BlocksContainer
from app.services.base_client import (
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.parsing.client import ParsingClient, ParsingClientError
from app.services.parsing.interface import ParseErrorCode, ParseResult, ParserProvider

if TYPE_CHECKING:
    from contextlib import AbstractContextManager


def _bc_dict() -> dict:
    return {"blocks": [], "block_groups": []}


def _success_response() -> dict:
    return {
        "success": True,
        "block_container": _bc_dict(),
        "provider_used": "default",
        "metadata": {},
    }


# ---------------------------------------------------------------------------
# Mock transport helper
# ---------------------------------------------------------------------------


class _MockTransport(httpx.AsyncBaseTransport):
    def __init__(self, responses: list[httpx.Response]) -> None:
        self._responses = iter(responses)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return next(self._responses)


def _make_response(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


SCOPED_SECRET = "scoped-secret-for-tests"


class _SecretsConfigService:
    async def get_config(self, key, **kwargs):
        return {"scopedJwtSecret": SCOPED_SECRET}


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_success() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(200, _success_response())),
    ):
        result = await client.parse(
            file_content=b"data",
            record_name="test.csv",
            mime_type="text/csv",
            extension="csv",
        )

    assert isinstance(result, ParseResult)
    assert result.provider_used == ParserProvider.DEFAULT


@pytest.mark.asyncio
async def test_parse_with_raw_document_builds_blocks_locally() -> None:
    """Docling-backed providers defer block construction; the client must finish it."""
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    raw_doc_body = {
        "success": True,
        "block_container": None,
        "raw_document": '{"schema_name": "DoclingDocument"}',
        "provider_used": "docling",
        "metadata": {"record_name": "test.pdf"},
    }

    mock_block_container = BlocksContainer(**_bc_dict())
    mock_processor = MagicMock()
    mock_processor.create_blocks = AsyncMock(return_value=mock_block_container)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(200, raw_doc_body)),
    ), patch.object(
        client, "_get_docling_processor", return_value=mock_processor
    ), patch(
        "app.services.parsing.client.DoclingDocument"
    ) as MockDoc:
        MockDoc.model_validate_json.return_value = MagicMock()
        result = await client.parse(
            file_content=b"%PDF-1.4",
            record_name="test.pdf",
            mime_type="application/pdf",
            provider=ParserProvider.DOCLING,
        )

    assert result.block_container is mock_block_container
    assert result.provider_used == ParserProvider.DOCLING
    mock_processor.create_blocks.assert_awaited_once()


@pytest.mark.asyncio
async def test_parse_with_explicit_provider() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    success_body = {**_success_response(), "provider_used": "docling"}

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(200, success_body)),
    ):
        result = await client.parse(
            file_content=b"data",
            record_name="test.pdf",
            mime_type="application/pdf",
            provider=ParserProvider.DOCLING,
        )

    assert result.provider_used == ParserProvider.DOCLING


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_raises_parsing_client_error_on_service_failure() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    error_body = {
        "success": False,
        "error": {
            "code": "PARSE_FAILED",
            "message": "Docling crashed",
            "details": {},
        },
    }

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(500, error_body)),
    ):
        with pytest.raises(ParsingClientError) as exc_info:
            await client.parse(file_content=b"data", record_name="test.pdf")

    assert exc_info.value.code == ParseErrorCode.PARSE_FAILED


@pytest.mark.asyncio
async def test_parse_surfaces_exhausted_backpressure_as_retryable_error() -> None:
    """When base_client exhausts its backpressure budget, parse() must
    surface a retryable ParsingClientError(PARSE_BACKPRESSURE), not let the
    raw ServiceBackpressureError propagate unclassified."""
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(
            side_effect=ServiceBackpressureError(
                "ParsingService parse is backpressured",
                retry_after=5.0,
                service_name="ParsingService",
            )
        ),
    ):
        with pytest.raises(ParsingClientError) as exc_info:
            await client.parse(file_content=b"data", record_name="test.pdf")

    assert exc_info.value.code == ParseErrorCode.PARSE_BACKPRESSURE
    assert exc_info.value.details["retry_after"] == 5.0


@pytest.mark.asyncio
async def test_a_record_queued_after_exhausted_backpressure_shows_it_waits_for_parsing_capacity() -> None:
    from app.exceptions.indexing_exceptions import DocumentProcessingError
    from app.utils.user_errors import (
        RETRY_SCHEDULED,
        WAITING_FOR_PARSING_CAPACITY,
        retry_reason,
    )

    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    busy = ServiceBackpressureError("busy", retry_after=5.0, service_name="ParsingService")
    with patch.object(client, "_post_multipart", new=AsyncMock(side_effect=busy)), \
         pytest.raises(ParsingClientError) as exc_info:
        await client.parse(file_content=b"data", record_name="test.pdf")
    assert retry_reason(exc_info.value) == WAITING_FOR_PARSING_CAPACITY
    # Also when a caller wraps it, as the indexing side does.
    try:
        raise DocumentProcessingError("parse failed") from exc_info.value
    except DocumentProcessingError as wrapped:
        assert retry_reason(wrapped) == WAITING_FOR_PARSING_CAPACITY
    # Any other parse failure keeps the generic text, including a body-coded refusal that is not a capacity wait.
    assert retry_reason(ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "model")) == RETRY_SCHEDULED
    assert retry_reason(ParsingClientError(ParseErrorCode.PARSE_FAILED, "bad")) == RETRY_SCHEDULED


@pytest.mark.asyncio
async def test_parse_raises_service_unavailable_on_connection_error() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1, retry_delay=0.0)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(side_effect=ServiceUnavailableError("Connection refused", service_name="ParsingService")),
    ):
        with pytest.raises(ServiceUnavailableError):
            await client.parse(file_content=b"data", record_name="test.pdf")


# ---------------------------------------------------------------------------
# list_providers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_providers_success() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    providers_body = {"pdf": ["docling", "default"], "csv": ["default"]}

    with patch.object(
        client,
        "_get_json",
        new=AsyncMock(return_value=_make_response(200, providers_body)),
    ):
        result = await client.list_providers()

    assert "pdf" in result
    assert "default" in result["csv"]


@pytest.mark.asyncio
async def test_health_check_returns_true_on_ok() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    with patch("httpx.AsyncClient") as mock_cls:
        mock_instance = AsyncMock()
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=False)
        mock_instance.get = AsyncMock(return_value=httpx.Response(200, json={"status": "ok"}))
        mock_cls.return_value = mock_instance

        result = await client.health_check()

    assert result is True


@pytest.mark.asyncio
async def test_an_unparseable_document_is_not_retried_and_leaves_the_breaker_closed() -> None:
    """A 422 PARSE_FAILED is a fact about the document. Reported as a 500 it
    was retried, counted against the circuit breaker, and five in a row
    failed every other record fast for the breaker's cooldown."""
    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=3, retry_delay=0.0,
        config_service=_SecretsConfigService(),
    )
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _make_response(
            422,
            {"success": False, "error": {"code": "PARSE_FAILED", "message": "cannot parse", "details": {}}},
        )

    fake_httpx = AsyncMock()
    fake_httpx.__aenter__ = AsyncMock(return_value=fake_httpx)
    fake_httpx.__aexit__ = AsyncMock(return_value=False)
    fake_httpx.request = _request

    with patch.object(client, "_make_client", return_value=fake_httpx):
        with pytest.raises(ParsingClientError) as exc_info:
            await client.parse(file_content=b"data", record_name="broken.yaml")

    assert exc_info.value.code == ParseErrorCode.PARSE_FAILED
    assert calls == 1, "a document error must not be retried"
    assert not client.circuit_breaker.is_open
    assert client.circuit_breaker._consecutive_failures == 0


@pytest.mark.asyncio
async def test_a_password_required_answer_becomes_the_typed_error_and_is_not_retried() -> None:
    from app.exceptions.indexing_exceptions import PasswordProtectedError
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )
    from app.utils.user_errors import (
        PASSWORD_PROTECTED,
        is_password_protected,
        to_user_reason,
    )

    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=3, retry_delay=0.0,
        config_service=_SecretsConfigService(),
    )
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _make_response(
            422,
            {"success": False, "error": {
                "code": "PASSWORD_REQUIRED", "message": "needs a password", "details": {"format": "pdf"},
            }},
        )

    fake_httpx = AsyncMock()
    fake_httpx.__aenter__ = AsyncMock(return_value=fake_httpx)
    fake_httpx.__aexit__ = AsyncMock(return_value=False)
    fake_httpx.request = _request

    with patch.object(client, "_make_client", return_value=fake_httpx):
        with pytest.raises(PasswordProtectedError) as exc_info:
            await client.parse(file_content=b"data", record_name="locked.pdf")

    assert calls == 1
    assert not client.circuit_breaker.is_open
    assert client.circuit_breaker._consecutive_failures == 0
    assert is_password_protected(exc_info.value)
    assert to_user_reason(exc_info.value) == PASSWORD_PROTECTED
    assert MessageErrorClassifier.classify_by_exception(exc_info.value) == MessageErrorType.TERMINAL


@pytest.mark.asyncio
async def test_no_model_that_reads_images_is_not_retried_and_tells_what_to_fix() -> None:
    """The parse route's answer when OCR has no multimodal model: one call,
    terminal, and the record stores the reason the route sent."""
    from app.config.constants.arangodb import OriginTypes, RecordTypes
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )
    from app.utils.user_errors import SCANNED_DOCUMENT_NEEDS_OCR, to_user_reason

    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=3, retry_delay=0.0,
        config_service=_SecretsConfigService(),
    )
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _make_response(
            422,
            {"success": False, "error": {
                "code": "PARSE_FAILED",
                "message": SCANNED_DOCUMENT_NEEDS_OCR,
                "details": {"required": "multimodal LLM"},
            }},
        )

    fake_httpx = AsyncMock()
    fake_httpx.__aenter__ = AsyncMock(return_value=fake_httpx)
    fake_httpx.__aexit__ = AsyncMock(return_value=False)
    fake_httpx.request = _request

    with patch.object(client, "_make_client", return_value=fake_httpx):
        with pytest.raises(ParsingClientError) as exc_info:
            await client.parse(file_content=b"data", record_name="scan.pdf")

    assert calls == 1
    assert not client.circuit_breaker.is_open
    assert client.circuit_breaker._consecutive_failures == 0
    # How the record handler sees it (record.py wraps unknown errors this way).
    try:
        raise Exception(str(exc_info.value)) from exc_info.value
    except Exception as wrapped:
        handled = wrapped
    assert MessageErrorClassifier.classify_by_exception(handled) == MessageErrorType.TERMINAL
    assert to_user_reason(handled) == SCANNED_DOCUMENT_NEEDS_OCR
    uploaded = {"origin": OriginTypes.UPLOAD.value, "recordType": RecordTypes.FILE.value}
    synced = {"origin": OriginTypes.CONNECTOR.value, "recordType": RecordTypes.FILE.value}
    assert to_user_reason(handled, record=uploaded) == SCANNED_DOCUMENT_NEEDS_OCR
    assert to_user_reason(handled, record=synced, source="Drive") == SCANNED_DOCUMENT_NEEDS_OCR


@pytest.mark.asyncio
async def test_an_unexpected_parser_failure_is_retried_and_stored_as_temporary() -> None:
    """The parsing service answers an unexpected exception with a 500 and a
    generic body. The client retries it as transient, and the record is told
    of a temporary problem, as before the body stopped carrying the text."""
    from app.utils.user_errors import TEMPORARY_PROBLEM, to_user_reason

    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=2, retry_delay=0.0,
        config_service=_SecretsConfigService(),
    )
    body = {
        "success": False,
        "error": {
            "code": "PARSE_FAILED",
            "message": "Unexpected error while parsing the document",
            "details": {"requestId": "req-1"},
        },
    }
    calls = 0

    async def _request(method, url, **kwargs) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _make_response(500, body)

    fake_httpx = AsyncMock()
    fake_httpx.__aenter__ = AsyncMock(return_value=fake_httpx)
    fake_httpx.__aexit__ = AsyncMock(return_value=False)
    fake_httpx.request = _request

    with patch.object(client, "_make_client", return_value=fake_httpx):
        with pytest.raises(ServiceCallError) as exc_info:
            await client.parse(file_content=b"data", record_name="doc.pdf")

    assert calls == 2
    assert exc_info.value.status_code == 500
    assert "Unexpected error while parsing the document" in str(exc_info.value)
    assert to_user_reason(exc_info.value) == TEMPORARY_PROBLEM


# ---------------------------------------------------------------------------
# Service token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_passes_org_for_token() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    mock_post = AsyncMock(return_value=_make_response(200, _success_response()))

    with patch.object(client, "_post_multipart", new=mock_post):
        await client.parse(file_content=b"data", record_name="test.csv", org_id="org-123")

    assert mock_post.await_args.kwargs["org_id"] == "org-123"


@pytest.mark.asyncio
async def test_list_providers_requests_token_without_org() -> None:
    client = ParsingClient(
        service_url="http://fake-parsing:8092", max_retries=1, config_service=_SecretsConfigService()
    )
    mock_request = AsyncMock(return_value=_make_response(200, {"csv": ["default"]}))

    with patch.object(client, "_request_with_retry", new=mock_request):
        await client.list_providers()

    authorization = mock_request.await_args.kwargs["headers"]["Authorization"]
    claims = jwt.decode(authorization.removeprefix("Bearer "), SCOPED_SECRET, algorithms=["HS256"])
    assert claims["scopes"] == ["document:parse"]
    assert "orgId" not in claims


def test_parsing_client_uses_document_parse_scope() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092")

    assert client._service_scope is TokenScopes.DOCUMENT_PARSE


@pytest.mark.asyncio
async def test_parse_forwards_file_path_when_given() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(200, _success_response())),
    ) as post:
        await client.parse(
            file_content=b"x = 1\n",
            record_name="a.py",
            extension="py",
            file_path="src/pkg/a.py",
        )
        assert post.await_args.kwargs["data"]["file_path"] == "src/pkg/a.py"

        await client.parse(file_content=b"x = 1\n", record_name="a.py", extension="py")
        assert "file_path" not in post.await_args.kwargs["data"]


@pytest.mark.asyncio
async def test_parse_asks_for_masked_mail_text_only_when_told() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)

    with patch.object(
        client,
        "_post_multipart",
        new=AsyncMock(return_value=_make_response(200, _success_response())),
    ) as post:
        await client.parse(file_content=b"mail", record_name="a.eml", extension="eml", redact_secrets=True)
        assert post.await_args.kwargs["data"]["redact_secrets"] == "true"

        await client.parse(file_content=b"mail", record_name="a.eml", extension="eml")
        assert "redact_secrets" not in post.await_args.kwargs["data"]


@pytest.mark.asyncio
async def test_a_pdf_gets_a_read_timeout_from_its_own_budget() -> None:
    """The client-wide read timeout is sized from the generic record budget
    and capped at one Docling batch, so a long filing died there whatever its
    own budget said. With USE_PARSING_SERVICE=true every page batch runs
    inside one /api/v1/parse response, so the deadline has to come from the
    record."""
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    mock_post = AsyncMock(return_value=_make_response(200, _success_response()))

    with patch.object(client, "_post_multipart", new=mock_post):
        await client.parse(
            file_content=b"%PDF-1.7", record_name="filing.pdf",
            mime_type="application/pdf", extension="pdf",
        )

    kwargs = mock_post.await_args.kwargs
    # 5400 * 0.8, above both the 1440s default and the 2400s per-batch cap.
    assert kwargs["read_timeout"] == pytest.approx(4320.0)
    assert kwargs["budget_seconds"] == pytest.approx(5400.0)
    # One attempt can now use the budget, so a second cannot be squeezed in.
    assert kwargs["read_timeout"] * 2 > kwargs["budget_seconds"]


@pytest.mark.asyncio
async def test_a_non_pdf_keeps_the_client_read_timeout() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    mock_post = AsyncMock(return_value=_make_response(200, _success_response()))

    with patch.object(client, "_post_multipart", new=mock_post):
        await client.parse(
            file_content=b"a,b", record_name="rows.csv",
            mime_type="text/csv", extension="csv",
        )

    kwargs = mock_post.await_args.kwargs
    assert kwargs["read_timeout"] == pytest.approx(1440.0)
    assert kwargs["budget_seconds"] == pytest.approx(1800.0)


@pytest.mark.asyncio
async def test_the_per_call_read_timeout_reaches_the_request() -> None:
    """`_request_with_retry` must apply it, not just accept it: the override
    is the whole point, and the retry reserve has to match what one attempt
    is actually allowed."""
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    seen: dict = {}

    class _Recorder(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen["timeout"] = request.extensions.get("timeout")
            return httpx.Response(200, json=_success_response())

    with patch.object(client, "_make_client",
                      lambda: httpx.AsyncClient(transport=_Recorder())):
        await client._request_with_retry(
            "POST", "http://fake-parsing:8092/api/v1/parse",
            operation="parse", read_timeout=4320.0,
        )

    assert seen["timeout"]["read"] == pytest.approx(4320.0)


@pytest.mark.asyncio
async def test_a_refresh_run_tells_the_parsing_service_to_bypass_its_stored_outputs() -> None:
    from app.services.paid_cache.run import begin_run, clear_run

    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    post = AsyncMock(return_value=_make_response(200, _success_response()))

    async def parse() -> None:
        await client.parse(file_content=b"data", record_name="test.csv", mime_type="text/csv", extension="csv")

    with patch.object(client, "_post_multipart", new=post):
        await parse()                                                    # no run: nothing is sent
        begin_run("org-1", "rec-1", None, "index", refresh=True)
        try:
            await parse()
        finally:
            clear_run()

    sent = [call.kwargs["data"] for call in post.await_args_list]
    assert "refresh_paid_outputs" not in sent[0] and "refresh_token" not in sent[0]
    assert sent[1]["refresh_paid_outputs"] == "true" and sent[1]["refresh_token"]


@pytest.mark.asyncio
async def test_every_parse_request_carries_the_record_budget_the_client_applies() -> None:
    from app.services.messaging.config import messaging_env

    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    post = AsyncMock(return_value=_make_response(200, _success_response()))
    with patch.object(client, "_post_multipart", new=post):
        await client.parse(file_content=b"d", record_name="a.pdf", mime_type="application/pdf", extension="pdf")
        await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")

    sent = [float(call.kwargs["data"]["record_budget_s"]) for call in post.await_args_list]
    assert sent == [
        messaging_env.record_processing_timeout_for("pdf", "application/pdf"),
        messaging_env.record_processing_timeout_for("csv", "text/csv"),
    ]


# ---------------------------------------------------------------------------
# The service stopping mid-parse: the marked 503
# ---------------------------------------------------------------------------

from app.services.docling.client import DoclingNotServing  # noqa: E402
from tests.support.scripted_http import Script, install, response  # noqa: E402

DRAINING = {"X-Parsing-Draining": "1", "Retry-After": "0"}
DRAINING_BODY = {"success": False, "error": {"code": "PARSE_DRAINING", "message": "stopping", "details": {}}}
BARE_503 = {"success": False, "error": {"code": "PARSE_FAILED", "message": "oops", "details": {}}}


def _client(**kwargs) -> ParsingClient:
    kwargs.setdefault("max_retries", 2)
    kwargs.setdefault("retry_delay", 0.0)
    return ParsingClient(service_url="http://fake-parsing:8092", config_service=_SecretsConfigService(), **kwargs)


def _no_sleep() -> AbstractContextManager[AsyncMock]:
    return patch("app.services.base_client.asyncio.sleep", new=AsyncMock())


@pytest.mark.asyncio
async def test_a_parse_cut_by_the_service_stopping_is_sent_again() -> None:
    """Marked 503, a bare 503, then the 200: the marked answer spent no transient attempt, so the bare one is re-sent."""
    from app.services.paid_cache.run import begin_run, clear_run

    client = _client()
    script = Script(
        response(503, DRAINING, DRAINING_BODY), response(503, {}, BARE_503), response(200, body=_success_response())
    )
    begin_run("org-1", "rec-1", None, "index", refresh=True)
    try:
        with install(client, script), _no_sleep():
            result = await client.parse(file_content=b"data", record_name="a.csv", mime_type="text/csv", extension="csv")
    finally:
        clear_run()
    assert isinstance(result, ParseResult)
    assert len(script.requests) == 3
    assert client.circuit_breaker._consecutive_failures == 0
    # Every send opens its own connection, and a refresh run names itself the same way each time.
    assert all(sent["headers"].get("Connection") == "close" for sent in script.requests)
    tokens = {sent["data"]["refresh_token"] for sent in script.requests}
    assert len(tokens) == 1 and next(iter(tokens))


class _Budget:
    """A record budget of 10 s, so a 5 s wait cannot be followed by an 8 s read."""

    def __enter__(self) -> _Budget:
        self._patch = patch("app.services.parsing.client.messaging_env")
        env = self._patch.start()
        env.record_processing_timeout_for.return_value = 10.0
        return self

    def __exit__(self, *exc: object) -> None:
        self._patch.stop()


@pytest.mark.asyncio
async def test_a_marked_answer_never_counts_as_delivered_or_breaker_failure() -> None:
    # (a) a marked answer the budget cannot fit another send after: raised drained at once, no breaker failure.
    client = _client(read_timeout=1.0)
    script = Script(response(503, {**DRAINING, "Retry-After": "5"}, DRAINING_BODY))
    with _Budget(), install(client, script), _no_sleep():
        with pytest.raises(ServiceUnavailableError) as raised:
            await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    assert len(script.requests) == 1
    assert getattr(raised.value, "drained", None) is True and raised.value.delivered is False
    assert client.circuit_breaker._consecutive_failures == 0

    # (b) then Docling is not serving: uncounted.
    client = _client()
    docling_down = {
        "success": False,
        "error": {"code": "PARSE_BACKPRESSURE", "message": "no docling", "details": {"reason": "docling_unavailable"}},
    }
    script = Script(response(503, DRAINING, DRAINING_BODY), response(424, {}, docling_down))
    with install(client, script), _no_sleep():
        with pytest.raises(DoclingNotServing):
            await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")

    # (c) then a refusal before anything was sent: the uncounted path.
    refused = {
        "success": False,
        "error": {"code": "PARSE_BACKPRESSURE", "message": "model", "details": {"sent": False}},
    }
    script = Script(response(503, DRAINING, DRAINING_BODY), response(424, {}, refused))
    client = _client()
    with install(client, script), _no_sleep():
        with pytest.raises(ParsingClientError) as raised_c:
            await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    from app.utils.llm import LLMUnavailableError

    assert isinstance(raised_c.value.__cause__, LLMUnavailableError) and raised_c.value.__cause__.sent is False

    # (d) then only refused connections: drained, nothing delivered; the breaker counted the failures as before.
    client = _client()
    script = Script(response(503, DRAINING, DRAINING_BODY), httpx.ConnectError("refused"))
    with install(client, script), _no_sleep():
        with pytest.raises(ServiceUnavailableError) as raised_d:
            await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    assert getattr(raised_d.value, "drained", None) is True and raised_d.value.delivered is False
    assert isinstance(raised_d.value.__cause__, httpx.ConnectError)
    assert len(script.requests) == 3

    # (e) a bare 503 was delivered earlier in the call: the cut is still drained, and delivered says so.
    client = _client(read_timeout=1.0, retry_delay=0.5)
    script = Script(response(503, {}, BARE_503), response(503, {**DRAINING, "Retry-After": "5"}, DRAINING_BODY))
    with _Budget(), install(client, script), _no_sleep():
        with pytest.raises(ServiceUnavailableError) as raised_e:
            await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")
    assert getattr(raised_e.value, "drained", None) is True and raised_e.value.delivered is True



@pytest.mark.asyncio
async def test_each_parse_names_its_request_for_the_services_memory_guard() -> None:
    """The key is stable inside one call (a 429 and its retry are one request) and differs between calls."""
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    post = AsyncMock(return_value=_make_response(200, _success_response()))
    with patch.object(client, "_post_multipart", new=post):
        for _ in range(2):
            await client.parse(file_content=b"data", record_name="test.csv", mime_type="text/csv", extension="csv")
    keys = [call.kwargs["data"]["request_key"] for call in post.await_args_list]
    assert len(keys) == 2 and all(len(k) >= 16 for k in keys) and keys[0] != keys[1]


@pytest.mark.asyncio
async def test_a_parse_under_a_delivery_sends_the_record_id_so_a_hand_back_keeps_its_place() -> None:
    """The same record sends the same key from one call to the next (a hand-back and its re-send), another record another."""
    from app.services.paid_cache.orphan import DeliveryGuard, bind_guard

    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    post = AsyncMock(return_value=_make_response(200, _success_response()))
    with patch.object(client, "_post_multipart", new=post):
        for record_id in ("rec-1", "rec-1", "rec-2"):
            guard = DeliveryGuard(org_id="org-1", record_id=record_id)
            bind_guard(guard)
            try:
                await client.parse(file_content=b"data", record_name="test.csv", mime_type="text/csv", extension="csv")
            finally:
                guard.closed = True  # a closed guard is never returned: nothing leaks into the next test
    keys = [call.kwargs["data"]["request_key"] for call in post.await_args_list]
    assert keys == ["rec-1", "rec-1", "rec-2"]


@pytest.mark.asyncio
async def test_a_language_is_sent_only_when_the_caller_names_one() -> None:
    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=1)
    post = AsyncMock(return_value=_make_response(200, _success_response()))

    with patch.object(client, "_post_multipart", new=post):
        await client.parse(file_content=b"x = 1\n", record_name="x.go", mime_type="text/x-python", extension="py")
        await client.parse(
            file_content=b"x = 1\n", record_name="x.go", mime_type="text/x-python", extension="py", language="python",
        )

    sent = [call.kwargs["data"] for call in post.await_args_list]
    assert "language" not in sent[0]
    assert sent[1]["language"] == "python"
