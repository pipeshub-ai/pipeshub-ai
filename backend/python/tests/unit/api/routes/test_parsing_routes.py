"""Tests for POST /api/v1/parse and GET /api/v1/parse/providers endpoints."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient, MockTransport, Response

from app.api.middlewares.auth import authMiddleware
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.request_context import RequestContextMiddleware
from app.api.routes.parsing import router as parsing_router
from app.exceptions.indexing_exceptions import ProviderRateLimitedTooLongError
from app.models.blocks import BlocksContainer
from app.modules.indexing.rate_limit_deferral import (
    provider_rate_limit_wait,
    provider_refusal_wait,
)
from app.services.base_client import ServiceCallError
from app.services.docling.client import DoclingNotServing, DoclingUnavailableError
from app.services.llm_gateway.gateway import ProviderUnavailableError, RateLimited
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.messaging.provider_rate_limit import (
    ProviderRateLimitRequeue,
    ProviderRefusalRequeue,
)
from app.services.parsing.client import ParsingClient, ParsingClientError
from app.services.parsing.interface import (
    DOCLING_UNAVAILABLE_REASON,
    ParseError,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from app.services.parsing.registry import ParserRegistry
from app.services.resource_governor import Pool, ResourceGovernor
from app.services.resource_governor.models import ResourceSnapshot
from app.utils.error_class import log_failure
from app.utils.llm import LLMUnavailableError
from tests.support.log_capture import assert_text_free, failure_line
from tests.support.provider_errors import SENTINELS, openai_error
from tests.support.record_event_harness import Harness
from tests.support.record_event_harness import make_payload as _payload
from tests.support.record_event_harness import make_record as _record
from tests.support.settle import settle

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_governor(*, heavy_limit: int = 5, light_limit: int | None = None) -> ResourceGovernor:
    """Build a real ``ResourceGovernor`` with a fixed probe so the heavy-parse
    ceiling is deterministic, mirroring parsing_main.py's lifespan setup.

    ``light_limit``, when given, is poked directly into the registry after
    construction — the light ceiling derives from ``cpu_quota`` (floored at
    8, see policy.py) and isn't independently settable via the constructor,
    same as ``test_consumer_concurrency_governor.py``'s pattern for pinning
    a specific pool's limit in tests.
    """
    snapshot = ResourceSnapshot(
        cpu_quota=4.0,
        cpu_utilisation=0.1,
        cpu_throttled_ratio=0.0,
        cpu_pressure=0.0,
        mem_limit_bytes=8 * 1024 ** 3,
        mem_working_set_bytes=1 * 1024 ** 3,
        source="test",
    )

    class _FixedProbe:
        def snapshot(self) -> ResourceSnapshot:
            return snapshot

    governor = ResourceGovernor(
        logger=logging.getLogger("test.parsing_routes.governor"),
        env_parse=heavy_limit,
        probe=_FixedProbe(),
    )
    if light_limit is not None:
        governor._registry.set(Pool.LIGHT_PARSE, light_limit)
    return governor


async def _authenticated_as_indexing(request: Request) -> Request:
    request.state.user = {
        "token_type": "scoped",
        "scopes": ["document:parse"],
        "orgId": "org-123",
    }
    return request


def _build_app(
    registry: ParserRegistry, heavy_limit: int = 5, light_limit: int | None = None
) -> FastAPI:
    app = FastAPI()
    app.state.parser_registry = registry
    # Mirrors the governor set up in parsing_main.py's lifespan.
    app.state.governor = _make_governor(heavy_limit=heavy_limit, light_limit=light_limit)
    app.include_router(parsing_router)
    app.dependency_overrides[authMiddleware] = _authenticated_as_indexing

    @app.get("/health")
    async def health_check() -> dict:
        # Deliberately outside the parsing router / admission gates,
        # mirroring parsing_main.py's real health endpoint.
        return {"status": "ok"}

    return app


def _empty_bc() -> BlocksContainer:
    return BlocksContainer(blocks=[], block_groups=[])


def _ok_result() -> ParseResult:
    return ParseResult(
        block_container=_empty_bc(),
        provider_used=ParserProvider.DEFAULT,
        metadata={},
    )


# ---------------------------------------------------------------------------
# POST /api/v1/parse — success
# ---------------------------------------------------------------------------


def test_parse_endpoint_success() -> None:
    registry = MagicMock(spec=ParserRegistry)
    mock_parser = MagicMock()
    mock_parser.parse = AsyncMock(return_value=_ok_result())
    registry.resolve = MagicMock(return_value=mock_parser)

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.csv", b"a,b\n1,2", "text/csv")},
        data={"record_name": "test.csv", "mime_type": "text/csv", "extension": "csv", "provider": "default"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["provider_used"] == "default"
    mock_parser.parse.assert_awaited_once()


def test_parse_endpoint_with_explicit_provider() -> None:
    registry = MagicMock(spec=ParserRegistry)
    mock_parser = MagicMock()
    mock_parser.parse = AsyncMock(return_value=_ok_result())
    registry.resolve = MagicMock(return_value=mock_parser)

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.pdf", b"%PDF-1.4", "application/pdf")},
        data={
            "record_name": "test.pdf",
            "mime_type": "application/pdf",
            "extension": "pdf",
            "provider": "default",
        },
    )

    assert response.status_code == 200
    registry.resolve.assert_called_once()
    mock_parser.parse.assert_awaited_once()


# ---------------------------------------------------------------------------
# POST /api/v1/parse — error cases
# ---------------------------------------------------------------------------


def test_parse_endpoint_no_provider_returns_400() -> None:
    registry = MagicMock(spec=ParserRegistry)

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.xyz", b"data", "application/octet-stream")},
        data={"mime_type": "application/octet-stream", "extension": "xyz"},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "NO_PROVIDER_PROVIDED"


def test_parse_endpoint_unsupported_format() -> None:
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(
        side_effect=ParseError(ParseErrorCode.UNSUPPORTED_FORMAT, "No parser for xyz")
    )

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.xyz", b"data", "application/octet-stream")},
        data={"mime_type": "application/octet-stream", "extension": "xyz", "provider": "default"},
    )

    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "UNSUPPORTED_FORMAT"


def test_parse_endpoint_parse_failed() -> None:
    registry = MagicMock(spec=ParserRegistry)
    mock_parser = MagicMock()
    mock_parser.parse = AsyncMock(
        side_effect=ParseError(ParseErrorCode.PARSE_FAILED, "Docling crashed")
    )
    registry.resolve = MagicMock(return_value=mock_parser)

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.pdf", b"bad data", "application/pdf")},
        data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
    )

    # A document the service could not parse is not a service failure: 422,
    # so the client reads the error code instead of retrying and counting it
    # against the parsing circuit breaker.
    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "PARSE_FAILED"


def test_parse_endpoint_invalid_provider() -> None:
    registry = MagicMock(spec=ParserRegistry)

    app = _build_app(registry)
    client = TestClient(app)

    response = client.post(
        "/api/v1/parse",
        files={"file": ("test.pdf", b"data", "application/pdf")},
        data={"mime_type": "application/pdf", "provider": "nonexistent_provider"},
    )

    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False


def test_parse_endpoint_unexpected_exception(caplog: pytest.LogCaptureFixture) -> None:
    """The 500 body names the failure without echoing the exception text. The log
    line has its class and frames but not its text either: a model provider's error
    (VLM OCR) carries its response body, and any text can quote the document."""
    registry = MagicMock(spec=ParserRegistry)
    mock_parser = MagicMock()
    mock_parser.parse = AsyncMock(side_effect=RuntimeError("Boom /srv/secret token=abc"))
    registry.resolve = MagicMock(return_value=mock_parser)

    app = _build_app(registry)
    client = TestClient(app)

    with caplog.at_level(logging.ERROR, logger="app.api.routes.parsing"):
        response = client.post(
            "/api/v1/parse",
            files={"file": ("test.pdf", b"data", "application/pdf")},
            data={"mime_type": "application/pdf", "provider": "default"},
        )

    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "PARSE_FAILED"
    assert body["error"]["message"] == "Unexpected error while parsing the document"
    assert body["error"]["details"] == {"requestId": "-"}
    assert "RuntimeError" not in response.text
    assert "Boom" not in response.text
    assert "/srv/secret" not in response.text
    # The file name can be personal: neither the line nor its stack carries it.
    fields = failure_line(caplog.records, "parse.failed", "internal", logging.ERROR, *SENTINELS, "Boom", "test.pdf")
    assert fields["provider"] == "default"
    assert isinstance(fields["parse_ms"], int)
    (line,) = [r for r in caplog.records if r.getMessage() == "parse.failed"]
    assert "RuntimeError: <message omitted>" in line.exc_text


def test_a_model_provider_error_while_parsing_is_logged_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        response = _post_pdf_to_parser_raising(openai_error(401))

    assert response.status_code == 500
    failure_line(caplog.records, "parse.failed", "misconfigured", logging.ERROR, *SENTINELS)
    assert_text_free(caplog.records, *SENTINELS)


@pytest.mark.parametrize(("status", "error_class", "level"), [
    (400, "bad_request", logging.WARNING),
    (401, "misconfigured", logging.ERROR),
])
def test_a_parse_failure_already_logged_below_keeps_its_line_at_its_level(
    caplog: pytest.LogCaptureFixture, status: int, error_class: str, level: int,
) -> None:
    # VLM OCR logs vlm_ocr.page_failed for the last page, then re-raises that error once every page failed.
    error = openai_error(status)
    log_failure(logging.getLogger("test.vlm_ocr"), "vlm_ocr.page_failed", error, include_error_text=False)

    with caplog.at_level(logging.DEBUG):
        response = _post_pdf_to_parser_raising(error)

    assert response.status_code == 500
    (line,) = [r for r in caplog.records if r.getMessage() == "parse.failed"]
    assert (line.levelno, line.error_class, line.error_type, line.provider) == (
        level, error_class, type(error).__name__, "default",
    )
    assert isinstance(line.parse_ms, int)
    assert line.exc_text is None
    assert_text_free(caplog.records, *SENTINELS)


def _post_pdf_to_parser_raising(exc: Exception) -> Response:
    registry = MagicMock(spec=ParserRegistry)
    mock_parser = MagicMock()
    mock_parser.parse = AsyncMock(side_effect=exc)
    registry.resolve = MagicMock(return_value=mock_parser)
    client = TestClient(_build_app(registry))
    return client.post(
        "/api/v1/parse",
        files={"file": ("scan.pdf", b"data", "application/pdf")},
        data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
    )


def test_no_model_that_reads_images_is_a_422_carrying_the_reason_to_store() -> None:
    """A scanned PDF with no multimodal model set up fails the same way on
    every attempt. As a 500 the indexer retried it as an outage and then told
    the person of a temporary problem instead of what to fix."""
    from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError
    from app.utils.user_errors import SCANNED_DOCUMENT_NEEDS_OCR

    response = _post_pdf_to_parser_raising(
        MultimodalModelNotConfiguredError(
            "No multimodal LLM found in configuration.", details={"required": "multimodal LLM"}
        )
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "PARSE_FAILED"
    assert error["message"] == SCANNED_DOCUMENT_NEEDS_OCR
    assert error["details"] == {"required": "multimodal LLM"}


def test_any_other_document_processing_error_is_still_a_500() -> None:
    """A parser's plain DocumentProcessingError (here: a model client VLM OCR could not build) stays a 500."""
    from app.exceptions.indexing_exceptions import DocumentProcessingError

    response = _post_pdf_to_parser_raising(
        DocumentProcessingError("Failed to get multimodal LLM: unknown model")
    )

    assert response.status_code == 500
    assert response.json()["error"]["message"] == "Unexpected error while parsing the document"


def test_ai_settings_that_cannot_be_read_are_answered_424_without_a_sent_flag(caplog: pytest.LogCaptureFixture) -> None:
    """No ``sent``: the indexer counts the retry, as it does in process (a ``sent: false`` would hand it back uncounted).
    Logged once at WARNING without the store's error text, which can name its host."""
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError

    outage = AISettingsUnavailableError("Could not read the workspace's AI settings", details={"error": "kv-host-7 refused"})
    outage.__cause__ = ConnectionError("kv-host-7 refused")
    with caplog.at_level(logging.DEBUG, logger="app.api.routes.parsing"):
        response = _post_pdf_to_parser_raising(outage)

    assert response.status_code == 424
    error = response.json()["error"]
    assert error["code"] == ParseErrorCode.PARSE_BACKPRESSURE.value
    assert error["message"] == "The workspace's AI settings could not be read; retry later"
    assert sorted(error["details"]) == ["reason", "requestId"] and "sent" not in error["details"]
    (line,) = [r for r in caplog.records if r.name == "app.api.routes.parsing" and r.levelno >= logging.WARNING]
    assert line.levelno == logging.WARNING and line.exc_info is None
    assert line.getMessage() == "Parse deferred: provider=default, the AI settings could not be read"
    assert_text_free(caplog.records, "kv-host-7", "Could not read the workspace")


_ONE_MULTIMODAL_MODEL = {
    "llm": [{"provider": "openai", "isDefault": True, "isMultimodal": True, "configuration": {"model": "gpt-4o"}}],
}


def _ocr_resolving_its_model(settings: AsyncMock) -> MagicMock:
    """A parser that is VLM OCR picking its model from the org's AI settings, the step before any page."""
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

    async def parse(*_args: object, **_kwargs: object) -> None:
        await VLMOCRStrategy(logging.getLogger("ocr"), settings)._get_multimodal_llm()

    parser = MagicMock()
    parser.parse = parse
    return parser


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["placement", "ai_settings"])
async def test_a_model_lookup_whose_store_does_not_answer_is_answered_once_and_not_charged_to_the_parsing_breaker(
    store: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VLM OCR cannot read the org's placement rule or AI settings to pick its model. As a 500 the client re-sent the
    parse and charged its breaker, which, open, fails every parse of every file type. Retried and counted, as in process."""
    from tests.support.model_placement import placement_unreadable

    if store == "placement":
        placement_unreadable(monkeypatch)
        settings = AsyncMock(get_config=AsyncMock(return_value=_ONE_MULTIMODAL_MODEL))
    else:
        settings = AsyncMock(get_config=AsyncMock(side_effect=ConnectionError("store unreachable")))
    parser = _ocr_resolving_its_model(settings)
    statuses: list[int] = []
    client = _indexer_client(parser, statuses)

    for _ in range(client.circuit_breaker.failure_threshold + 1):
        _, raised = await _indexer_parses(parser, client)
        assert isinstance(raised, ParsingClientError) and raised.code == ParseErrorCode.PARSE_BACKPRESSURE
        assert not isinstance(raised, RequeueWithoutAttempt)
        assert MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TRANSIENT

    assert statuses == [424] * (client.circuit_breaker.failure_threshold + 1)
    assert not client.circuit_breaker.is_open


# ---------------------------------------------------------------------------
# GET /api/v1/parse/providers
# ---------------------------------------------------------------------------


def test_list_providers_endpoint() -> None:
    registry = MagicMock(spec=ParserRegistry)
    registry.list_all_formats.return_value = {
        "pdf": ["docling", "default"],
        "csv": ["default"],
    }

    app = _build_app(registry)
    client = TestClient(app)

    response = client.get("/api/v1/parse/providers")

    assert response.status_code == 200
    body = response.json()
    assert "pdf" in body
    assert "csv" in body
    assert "docling" in body["pdf"]


# ---------------------------------------------------------------------------
# Concurrency gate
# ---------------------------------------------------------------------------


def _slow_parser(
    release_event: asyncio.Event, hold_seconds: float = 0.0, entered: asyncio.Event | None = None
) -> MagicMock:
    """A stub IParser whose .parse() blocks until *release_event* is set (or
    *hold_seconds* elapses, whichever comes first) so tests can control
    exactly how long a "slot" stays held. *entered* is set once .parse() runs,
    which the route does only while it holds the gate slot.
    """
    mock_parser = MagicMock()

    async def _parse(*_args: object, **_kwargs: object) -> ParseResult:
        if entered is not None:
            entered.set()
        try:
            await asyncio.wait_for(release_event.wait(), timeout=hold_seconds or None)
        except asyncio.TimeoutError:
            pass
        return _ok_result()

    mock_parser.parse = _parse
    return mock_parser


@pytest.mark.asyncio
async def test_second_request_waits_then_succeeds_once_slot_frees(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the heavy-parse ceiling at 1, a second heavy (pdf) request queues
    behind the first and completes once the first releases its slot — it
    should not be rejected as long as the slot frees before the gate timeout.
    """
    import app.api.routes.parsing as parsing_routes

    monkeypatch.setattr(parsing_routes, "PARSE_QUEUE_WAIT_WARN_SECONDS", 0.05)
    monkeypatch.setattr(parsing_routes, "PARSE_GATE_TIMEOUT_SECONDS", 5.0)

    release_event = asyncio.Event()
    entered = asyncio.Event()
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=_slow_parser(release_event, entered=entered))

    app = _build_app(registry, heavy_limit=1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = asyncio.create_task(
            client.post(
                "/api/v1/parse",
                files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=10)  # the first request holds the slot

        second = asyncio.create_task(
            client.post(
                "/api/v1/parse",
                files={"file": ("b.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
            )
        )
        await asyncio.sleep(0.1)  # second is now queued on the gate

        release_event.set()  # free the first request's slot
        first_response, second_response = await asyncio.gather(first, second)

    assert first_response.status_code == 200
    assert second_response.status_code == 200


@pytest.mark.asyncio
async def test_second_request_gets_429_backpressure_after_gate_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the heavy-parse ceiling at 1, a second request that can't get a
    slot within PARSE_GATE_TIMEOUT_SECONDS gets a retryable 429 with
    Retry-After and PARSE_BACKPRESSURE instead of hanging or a bare 503."""
    import app.api.routes.parsing as parsing_routes

    monkeypatch.setattr(parsing_routes, "PARSE_QUEUE_WAIT_WARN_SECONDS", 0.02)
    monkeypatch.setattr(parsing_routes, "PARSE_GATE_TIMEOUT_SECONDS", 0.1)

    release_event = asyncio.Event()  # held during the assertions, then set to let the first request drain before the client closes
    entered = asyncio.Event()
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=_slow_parser(release_event, hold_seconds=30.0, entered=entered))

    app = _build_app(registry, heavy_limit=1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = asyncio.create_task(
            client.post(
                "/api/v1/parse",
                files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=10)  # the first request holds the slot

        second_response = await client.post(
            "/api/v1/parse",
            files={"file": ("b.pdf", b"%PDF-1.4", "application/pdf")},
            data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
        )

        release_event.set()
        await first

    assert second_response.status_code == 429
    assert second_response.headers["retry-after"] == "5"
    body = second_response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "PARSE_BACKPRESSURE"
    assert body["error"]["details"]["tier"] == "heavy"


@pytest.mark.asyncio
async def test_light_request_proceeds_while_heavy_pool_saturated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A light (csv) request must not queue behind a saturated heavy pool —
    the two tiers are routed to independent gates so Jira/Confluence-shaped
    "blocks" payloads never starve behind a slow PDF/OCR parse."""
    import app.api.routes.parsing as parsing_routes

    monkeypatch.setattr(parsing_routes, "PARSE_QUEUE_WAIT_WARN_SECONDS", 5.0)
    monkeypatch.setattr(parsing_routes, "PARSE_GATE_TIMEOUT_SECONDS", 5.0)

    heavy_release = asyncio.Event()  # held during the assertions, then set to let the heavy request drain before the client closes
    entered = asyncio.Event()
    light_parser = MagicMock()
    light_parser.parse = AsyncMock(return_value=_ok_result())

    def _resolve(_mime: str, extension: str, _provider: object) -> MagicMock:
        if extension == "pdf":
            return _slow_parser(heavy_release, entered=entered)
        return light_parser

    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(side_effect=_resolve)

    app = _build_app(registry, heavy_limit=1, light_limit=1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        heavy_task = asyncio.create_task(
            client.post(
                "/api/v1/parse",
                files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=10)  # the heavy request holds the heavy-parse slot

        light_response = await settle(
            client.post(
                "/api/v1/parse",
                files={"file": ("b.csv", b"a,b\n1,2", "text/csv")},
                data={"mime_type": "text/csv", "extension": "csv", "provider": "default"},
            ),
        )
        # Answered while the heavy parse still held its slot, not after it.
        assert not heavy_task.done()

        heavy_release.set()
        await heavy_task

    assert light_response.status_code == 200


@pytest.mark.asyncio
async def test_health_stays_responsive_while_parse_in_flight() -> None:
    """/health is not gated by the parsing admission gates, so it must
    respond even while the single heavy-parse slot is held by an in-flight
    request."""
    release_event = asyncio.Event()
    entered = asyncio.Event()
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=_slow_parser(release_event, entered=entered))

    app = _build_app(registry, heavy_limit=1)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        parse_task = asyncio.create_task(
            client.post(
                "/api/v1/parse",
                files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=10)  # the parse request holds the slot

        health_response = await settle(client.get("/health"))
        assert not parse_task.done()
        assert health_response.status_code == 200
        assert health_response.json()["status"] == "ok"

        release_event.set()
        await parse_task


# ---------------------------------------------------------------------------
# Service-token enforcement (real signed tokens, real auth middleware)
# ---------------------------------------------------------------------------

JWT_SECRET = "session-secret-for-tests"
SCOPED_SECRET = "scoped-secret-for-tests"


class _SecretsConfigService:
    async def get_config(self, key, **kwargs):
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}


def _sign(claims: dict, secret: str = SCOPED_SECRET) -> str:
    now = int(time.time())
    return jwt.encode({"iat": now, "sst": now * 1000, "exp": now + 3600, **claims}, secret, algorithm="HS256")


def _parse_token(**claims) -> str:
    return _sign({"scopes": ["document:parse"], **claims})


def _real_auth_client(parser: MagicMock | None = None) -> TestClient:
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    registry.list_all_formats = MagicMock(return_value={"csv": ["default"]})
    app = _build_app(registry)
    app.dependency_overrides.clear()
    app.container = SimpleNamespace(
        logger=lambda: logging.getLogger("test.parsing_routes.auth"),
        config_service=_SecretsConfigService,
    )
    return TestClient(app)


def _ok_parser() -> MagicMock:
    parser = MagicMock()
    parser.parse = AsyncMock(return_value=_ok_result())
    return parser


def _post_parse(client: TestClient, token: str | None, org_id: str | None = None) -> Response:
    data = {"record_name": "test.csv", "mime_type": "text/csv", "extension": "csv", "provider": "default"}
    if org_id is not None:
        data["org_id"] = org_id
    return client.post(
        "/api/v1/parse",
        files={"file": ("test.csv", b"a,b\n1,2", "text/csv")},
        data=data,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )


def test_parse_without_token_is_401_and_parser_not_called() -> None:
    parser = _ok_parser()

    response = _post_parse(_real_auth_client(parser), token=None)

    assert response.status_code == 401
    parser.parse.assert_not_awaited()


def test_parse_with_user_token_is_403() -> None:
    parser = _ok_parser()
    session = _sign(
        {"userId": "user-1", "orgId": "org-123", "role": "admin", "jti": uuid.uuid4().hex},
        JWT_SECRET,
    )

    with patch(
        "app.api.middlewares.auth.fetch_caller_role",
        new_callable=AsyncMock,
        return_value=CallerRole(CallerRoleStatus.VALID, "admin"),
    ):
        response = _post_parse(_real_auth_client(parser), session)

    assert response.status_code == 403
    assert response.json()["detail"] == "This route requires a service token"
    parser.parse.assert_not_awaited()


def test_parse_with_classify_scope_is_403() -> None:
    parser = _ok_parser()
    token = _sign({"scopes": ["document:classify"], "orgId": "org-123"})

    response = _post_parse(_real_auth_client(parser), token)

    assert response.status_code == 403
    parser.parse.assert_not_awaited()


def test_parse_with_unaccepted_scope_is_401() -> None:
    parser = _ok_parser()
    token = _sign({"scopes": ["mail:send"], "orgId": "org-123"})

    response = _post_parse(_real_auth_client(parser), token)

    assert response.status_code == 401
    parser.parse.assert_not_awaited()


def test_parse_with_parse_token_succeeds() -> None:
    parser = _ok_parser()

    response = _post_parse(_real_auth_client(parser), _parse_token(orgId="org-123"), org_id="org-123")

    assert response.status_code == 200
    assert response.json()["success"] is True
    parser.parse.assert_awaited_once()


def test_parse_token_without_org_is_401() -> None:
    parser = _ok_parser()

    response = _post_parse(_real_auth_client(parser), _parse_token(), org_id="org-123")

    assert response.status_code == 401
    assert response.json()["detail"] == "Token missing orgId"
    parser.parse.assert_not_awaited()


def test_parse_form_org_mismatch_is_403_and_parser_not_called() -> None:
    parser = _ok_parser()

    response = _post_parse(_real_auth_client(parser), _parse_token(orgId="org-123"), org_id="org-other")

    assert response.status_code == 403
    assert response.json()["detail"] == "org_id does not match the service token"
    parser.parse.assert_not_awaited()


def test_providers_without_token_is_401() -> None:
    response = _real_auth_client().get("/api/v1/parse/providers")

    assert response.status_code == 401


def test_providers_with_orgless_parse_token_is_200() -> None:
    response = _real_auth_client().get(
        "/api/v1/parse/providers",
        headers={"Authorization": f"Bearer {_parse_token()}"},
    )

    assert response.status_code == 200
    assert response.json() == {"csv": ["default"]}


@pytest.mark.asyncio
async def test_a_parse_already_braked_in_this_memory_is_not_braked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The all-in-one image: indexing braked the parse, so parsing admits it up to its
    ceiling instead of queueing it behind its own braked limit."""
    import app.api.routes.parsing as parsing_routes
    import app.services.resource_governor.memory_domain as memory_domain_module

    monkeypatch.setattr(parsing_routes, "PARSE_QUEUE_WAIT_WARN_SECONDS", 0.02)
    monkeypatch.setattr(parsing_routes, "PARSE_GATE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(memory_domain_module, "memory_domain_id", lambda: "dom-1")

    release_event = asyncio.Event()
    entered: list[asyncio.Event] = [asyncio.Event(), asyncio.Event()]
    started = 0

    async def _parse(*_args: object, **_kwargs: object) -> ParseResult:
        # Holds its slot until released, so no wall-clock hold can expire under load.
        nonlocal started
        entered[started].set()
        started += 1
        await release_event.wait()
        return _ok_result()

    parser = MagicMock()
    parser.parse = _parse
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    app = _build_app(registry, heavy_limit=4)
    # As parsing_main installs it: it reads the stamp an upstream service sent.
    app.add_middleware(RequestContextMiddleware)
    # Braked below its ceiling by memory pressure.
    app.state.governor._registry.set(Pool.HEAVY_PARSE, 1)
    pdf = {"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    form = {"mime_type": "application/pdf", "extension": "pdf", "provider": "default"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tasks: list[asyncio.Task] = []

        def post(headers: dict[str, str] | None = None) -> asyncio.Task:
            task = asyncio.create_task(client.post("/api/v1/parse", files=pdf, data=form, headers=headers))
            tasks.append(task)
            return task

        try:
            first = post()
            await asyncio.wait_for(entered[0].wait(), timeout=30)  # the first request holds the one braked slot
            elsewhere = post({"x-pipeshub-admitted-in": "dom-2"})
            # Rejected it ends at once; wrongly admitted it would sit in the parser, so the wait is bounded.
            await asyncio.wait({elsewhere}, timeout=10)
            assert elsewhere.done(), "a parse braked in another memory was admitted"
            braked_here = post({"x-pipeshub-admitted-in": "dom-1"})
            # Admitted past the brake it enters the parser; if it queued instead it ends as a 429.
            entry = asyncio.create_task(entered[1].wait())
            tasks.append(entry)
            done, _ = await asyncio.wait({entry, braked_here}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            assert entry in done, "a parse braked in this memory was not admitted"
            release_event.set()
            first_response, same_memory_response = await asyncio.gather(first, braked_here)
            braked_elsewhere = elsewhere.result()
        finally:
            release_event.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert first_response.status_code == 200
    assert braked_elsewhere.status_code == 429
    assert same_memory_response.status_code == 200


# ---------------------------------------------------------------------------
# Docling down on the DEFAULT provider: the indexer's view (real route, real ParsingClient, real classifier)
# ---------------------------------------------------------------------------


def _default_pdf_provider(docling_error: Exception) -> tuple[SmartPDFParser, MagicMock]:
    docling, layout, ocr = MagicMock(), MagicMock(), MagicMock()
    docling.parse = AsyncMock(side_effect=docling_error)
    layout.parse = AsyncMock(side_effect=ParseError(ParseErrorCode.PARSE_FAILED, "PdfPlumber+OpenCV failed"))
    ocr.parse = AsyncMock(side_effect=ParseError(ParseErrorCode.PARSE_FAILED, "OCR could not read it"))
    return SmartPDFParser(docling, ocr, large_pdf_parser=layout), ocr


def _indexer_client(parser: SmartPDFParser, statuses: list[int]) -> ParsingClient:
    """The real ParsingClient, talking to the real route that serves *parser*; it notes every status answered."""
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    transport = ASGITransport(app=_build_app(registry))

    async def record(response: Response) -> None:
        statuses.append(response.status_code)

    client = ParsingClient(
        service_url="http://parsing.test", max_retries=2, retry_delay=0.0, config_service=_SecretsConfigService()
    )
    client._make_client = lambda: AsyncClient(transport=transport, event_hooks={"response": [record]})
    return client


async def _indexer_parses(parser: SmartPDFParser, client: ParsingClient | None = None) -> tuple[list[int], Exception]:
    """Statuses the route answered and what ParsingClient raised for one parse."""
    statuses: list[int] = []
    client = client or _indexer_client(parser, statuses)
    with patch("app.services.parsing.providers.smart_pdf_parser._detect_needs_ocr", return_value=(False, 10)), \
            pytest.raises(Exception) as raised:
        await client.parse(
            file_content=b"%PDF-1.4", record_name="report.pdf", mime_type="application/pdf", extension="pdf",
            provider=ParserProvider.DEFAULT,
        )
    return statuses, raised.value


@pytest.mark.asyncio
async def test_docling_down_and_pdfplumber_failing_is_retried_by_the_indexer() -> None:
    parser, ocr = _default_pdf_provider(DoclingUnavailableError("Docling is not serving", status_code=503))

    statuses, raised = await _indexer_parses(parser)

    assert statuses == [500, 500]  # ParsingClient's two attempts; a 503 with Retry-After would pause every consumer
    assert isinstance(raised, ServiceCallError)
    assert MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TRANSIENT
    ocr.parse.assert_not_called()


@pytest.mark.asyncio
async def test_a_pdf_no_parser_can_read_with_docling_up_still_fails_terminally() -> None:
    parser, ocr = _default_pdf_provider(ParseError(ParseErrorCode.PARSE_FAILED, "Docling answered 422"))

    statuses, raised = await _indexer_parses(parser)

    assert statuses == [422]
    assert isinstance(raised, ParsingClientError)
    assert MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TERMINAL
    ocr.parse.assert_awaited_once()


@pytest.mark.asyncio
async def test_docling_never_receiving_the_file_is_waited_for_by_the_indexer() -> None:
    """One 424, not retried and not a parsing-service failure: the indexer hands the record back to wait for Docling."""
    parser, ocr = _default_pdf_provider(DoclingNotServing("Docling is not serving"))

    statuses, raised = await _indexer_parses(parser)

    assert statuses == [424]
    assert isinstance(raised, DoclingNotServing) and isinstance(raised, RequeueWithoutAttempt)
    assert raised.delay_s == DoclingNotServing.HANDBACK_DELAY_S
    ocr.parse.assert_not_called()


@pytest.mark.asyncio
async def test_docling_outages_do_not_open_the_parsing_breaker() -> None:
    """Open, it would fail every parse of every file type for its cooldown; the parsing service itself is serving."""
    parser, _ = _default_pdf_provider(DoclingNotServing("Docling is not serving"))
    statuses: list[int] = []
    client = _indexer_client(parser, statuses)

    for _ in range(client.circuit_breaker.failure_threshold + 1):
        _, raised = await _indexer_parses(parser, client)
        assert isinstance(raised, DoclingNotServing)

    assert statuses == [424] * (client.circuit_breaker.failure_threshold + 1)
    assert not client.circuit_breaker.is_open


@pytest.mark.parametrize(
    "details",
    [
        {"reason": "cpu_lane"},
        {},
        None,
        {"error_type": "ProviderUnavailableError"},  # a model outage answered by a service from before ``sent``
        *({"sent": sent, "retry_after": 25} for sent in (None, 0, [], "false", True)),
    ],
    ids=["other-reason", "no-reason", "no-details", "no-sent", "sent-null", "sent-zero", "sent-list", "sent-str", "sent"],
)
@pytest.mark.asyncio
async def test_backpressure_for_any_other_reason_stays_a_parsing_client_error(details: dict | None) -> None:
    error = {"code": ParseErrorCode.PARSE_BACKPRESSURE.value, "message": "busy", "details": details}
    client = ParsingClient(
        service_url="http://parsing.test", max_retries=2, retry_delay=0.0, config_service=_SecretsConfigService()
    )
    client._make_client = lambda: AsyncClient(
        transport=MockTransport(lambda _r: Response(424, json={"success": False, "error": error})),
    )

    with pytest.raises(ParsingClientError) as raised:
        await client.parse(file_content=b"%PDF-1.4", record_name="report.pdf", mime_type="application/pdf", extension="pdf")

    assert raised.value.code == ParseErrorCode.PARSE_BACKPRESSURE
    assert not isinstance(raised.value, RequeueWithoutAttempt)
    assert provider_refusal_wait(raised.value) is None  # only a JSON false is a refusal the record may wait for


def test_an_older_indexer_reads_the_docling_outage_answer_as_a_transient_failure() -> None:
    """A client from before the reason reads only the code: retried and counted, as before, never a verdict on the file."""
    older = ParsingClientError(
        code=ParseErrorCode.PARSE_BACKPRESSURE, message="Docling is not serving; retry later",
        details={"reason": DOCLING_UNAVAILABLE_REASON},
    )

    assert MessageErrorClassifier.classify_by_exception(older) == MessageErrorType.TRANSIENT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outage",
    [
        ProviderUnavailableError("p could not serve the call", provider="p"),
        LLMUnavailableError("could not serve"),
        ProviderUnavailableError("p is failing; not calling it", provider="p", retry_after=25.0, sent=False),
    ],
    ids=["gateway_outage", "base_outage_type", "refusal"],
)
async def test_a_model_outage_during_ocr_is_answered_once_and_not_charged_to_the_parsing_breaker(
    outage: LLMUnavailableError,
) -> None:
    """VLM OCR in the parsing service meets a provider that could not serve. As a 500 the client re-sent the whole parse
    (its model calls too) and charged the parsing breaker, which, open, fails every parse of every file type."""
    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=outage)
    statuses: list[int] = []
    client = _indexer_client(parser, statuses)

    for _ in range(client.circuit_breaker.failure_threshold + 1):
        _, raised = await _indexer_parses(parser, client)
        assert isinstance(raised, ParsingClientError) and raised.code == ParseErrorCode.PARSE_BACKPRESSURE
        assert not isinstance(raised, RequeueWithoutAttempt)  # the record handler decides whether it waits (below)
        assert MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TRANSIENT

    assert statuses == [424] * (client.circuit_breaker.failure_threshold + 1)
    assert not client.circuit_breaker.is_open


def _parsing_answers(*answers: Response) -> ParsingClient:
    """A ParsingClient whose transport gives these answers in turn."""
    seen: list[int] = []

    def handler(_request: object) -> Response:
        seen.append(1)
        return answers[min(len(seen), len(answers)) - 1]

    client = ParsingClient(
        service_url="http://parsing.test", max_retries=3, retry_delay=0.0, config_service=_SecretsConfigService()
    )
    client._make_client = lambda: AsyncClient(transport=MockTransport(handler))
    return client


_DOCLING_DOWN = {
    "success": False,
    "error": {"code": ParseErrorCode.PARSE_BACKPRESSURE.value, "message": "Docling is not serving; retry later",
              "details": {"reason": DOCLING_UNAVAILABLE_REASON}},
}


@pytest.mark.asyncio
async def test_a_docling_outage_answer_after_a_5xx_of_the_same_parse_stays_counted() -> None:
    """The 500 may have been Docling failing on this file (a crash, then a restart that refuses the retry)."""
    client = _parsing_answers(Response(500, json={"detail": "boom"}), Response(424, json=_DOCLING_DOWN))

    with pytest.raises(DoclingUnavailableError) as raised:
        await client.parse(file_content=b"%PDF-1.4", record_name="report.pdf", mime_type="application/pdf", extension="pdf")

    assert type(raised.value) is DoclingUnavailableError
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TRANSIENT


@pytest.mark.asyncio
async def test_a_docling_outage_as_the_first_answer_is_waited_for() -> None:
    from app.services.base_client import earlier_attempt_delivered

    client = _parsing_answers(Response(424, json=_DOCLING_DOWN))
    first = await client._request_with_retry("POST", "http://parsing.test/api/v1/parse", operation="parse")

    assert earlier_attempt_delivered(first) is False
    with pytest.raises(DoclingNotServing):
        await client.parse(file_content=b"%PDF-1.4", record_name="report.pdf", mime_type="application/pdf", extension="pdf")


# ---------------------------------------------------------------------------
# A model provider that refused before any request left (its circuit open): the record waits for it, uncounted, as in
# process. Counted, the indexer's retries came inside the breaker's cooldown and used up every delivery in about 25 s.
# ---------------------------------------------------------------------------

_COOLDOWN_S = 25.0


def _model_refusal() -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "p is failing; not calling it until its cooldown ends", provider="p", retry_after=_COOLDOWN_S, sent=False
    )


def _failing_parser(error: Exception) -> MagicMock:
    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=error)
    return parser


async def _handler_outcome(raised: Exception, *, final: bool = False, **record: object) -> tuple[BaseException, Harness]:
    """What the record handler does with the parse error ``raised`` (the service pipeline lets it through unwrapped)."""
    harness = Harness(_record(indexingStatus="QUEUED", **record))
    harness.fail_with = raised
    with pytest.raises(BaseException) as outcome:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    return outcome.value, harness


def _never_failed(harness: Harness) -> bool:
    return all(write.get("indexingStatus") != "FAILED" for write in harness.writes())


def _backpressure(details: dict) -> dict:
    return {"success": False, "error": {"code": ParseErrorCode.PARSE_BACKPRESSURE.value, "message": "x", "details": details}}


async def _client_raises(*answers: Response) -> ParsingClientError:
    with pytest.raises(ParsingClientError) as raised:
        await _parsing_answers(*answers).parse(
            file_content=b"%PDF-1.4", record_name="report.pdf", mime_type="application/pdf", extension="pdf"
        )
    return raised.value


@pytest.mark.asyncio
async def test_a_model_refusal_is_answered_424_with_whether_anything_was_sent_and_the_wait() -> None:
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=_failing_parser(_model_refusal()))

    async with AsyncClient(transport=ASGITransport(app=_build_app(registry)), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/parse",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={"mime_type": "application/pdf", "extension": "pdf", "provider": "default"},
        )

    error = response.json()["error"]
    assert response.status_code == 424 and "Retry-After" not in response.headers
    assert error["code"] == ParseErrorCode.PARSE_BACKPRESSURE.value
    assert (error["details"]["sent"], error["details"]["retry_after"]) == (False, _COOLDOWN_S)
    assert error["details"]["error_type"] == "ProviderUnavailableError" and "reason" not in error["details"]


@pytest.mark.parametrize("final", [False, True], ids=["not-final", "final-attempt"])
@pytest.mark.asyncio
async def test_a_model_refusal_through_the_parse_route_is_handed_back_without_an_attempt(
    final: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    statuses, raised = await _indexer_parses(_failing_parser(_model_refusal()))

    outcome, harness = await _handler_outcome(raised, final=final)

    assert statuses == [424]  # answered once, not re-sent
    assert isinstance(raised, ParsingClientError) and provider_refusal_wait(raised) == _COOLDOWN_S
    assert isinstance(outcome, ProviderRateLimitRequeue)
    assert outcome.delay_s >= 30.0  # the hand-back's first step, past the 25 s the breaker has left
    assert _never_failed(harness)
    assert any(write.get("rateLimitedSinceMs") for write in harness.writes())  # what bounds the wait


@pytest.mark.asyncio
async def test_without_the_deferral_fields_a_model_refusal_waits_on_the_delivery_backstop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "false")
    _, raised = await _indexer_parses(_failing_parser(_model_refusal()))

    outcome, harness = await _handler_outcome(raised, final=True)

    assert isinstance(outcome, ProviderRefusalRequeue) and outcome.counts_toward_backstop is True
    assert _never_failed(harness)


@pytest.mark.asyncio
async def test_a_model_refusal_waited_on_past_the_wall_time_limit_fails_the_record_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    _, raised = await _indexer_parses(_failing_parser(_model_refusal()))

    outcome, _ = await _handler_outcome(raised, rateLimitedSinceMs=1_000)

    assert isinstance(outcome, ProviderRateLimitedTooLongError)
    assert "not available" in str(outcome)


@pytest.mark.asyncio
async def test_a_model_outage_after_a_request_went_out_is_still_counted_by_the_indexer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The document may have caused it, as in process."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    sent = ProviderUnavailableError("503 from the provider", provider="p", retry_after=_COOLDOWN_S, sent=True)
    _, raised = await _indexer_parses(_failing_parser(sent))

    outcome, _ = await _handler_outcome(raised)

    assert provider_refusal_wait(raised) is None
    assert not isinstance(outcome, RequeueWithoutAttempt)
    assert MessageErrorClassifier.classify_by_exception(outcome) == MessageErrorType.TRANSIENT


@pytest.mark.asyncio
async def test_a_throttle_that_named_a_wait_is_handed_back_without_an_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request went out, but only to be told when to come back: waited for as in process, not counted against the file."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    statuses, raised = await _indexer_parses(_failing_parser(RateLimited("slow down", provider="p", retry_after=120.0)))

    outcome, harness = await _handler_outcome(raised, final=True)

    assert statuses == [424]
    assert provider_rate_limit_wait(raised) == 120.0 and provider_refusal_wait(raised) is None
    assert isinstance(outcome, ProviderRateLimitRequeue) and outcome.delay_s >= 120.0
    assert _never_failed(harness)


@pytest.mark.asyncio
async def test_a_throttle_answer_after_a_5xx_of_the_same_parse_stays_counted() -> None:
    throttle = Response(424, json=_backpressure({"sent": True, "rate_limited": True, "retry_after": 120.0}))
    raised = await _client_raises(Response(500, json={"detail": "boom"}), throttle)

    assert provider_rate_limit_wait(raised) is None and raised.code == ParseErrorCode.PARSE_BACKPRESSURE


@pytest.mark.parametrize("details", [{"rate_limited": "true"}, {"rate_limited": True}, {"rate_limited": True, "retry_after": "soon"}])
@pytest.mark.asyncio
async def test_a_throttle_answer_without_a_usable_wait_stays_counted(details: dict) -> None:
    """An older service sends no ``rate_limited`` either: its answer is read as before."""
    raised = await _client_raises(Response(424, json=_backpressure({"sent": True, **details})))

    assert provider_rate_limit_wait(raised) is None and provider_refusal_wait(raised) is None


@pytest.mark.asyncio
async def test_a_verdict_on_the_file_never_waits_whatever_its_details_say(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    body = {"success": False, "error": {"code": ParseErrorCode.PARSE_FAILED.value, "message": "x",
                                        "details": {"sent": False, "retry_after": _COOLDOWN_S}}}
    raised = await _client_raises(Response(422, json=body))

    outcome, _ = await _handler_outcome(raised)

    assert provider_refusal_wait(raised) is None
    assert MessageErrorClassifier.classify_by_exception(outcome) == MessageErrorType.TERMINAL


@pytest.mark.asyncio
async def test_a_model_refusal_answer_after_a_5xx_of_the_same_parse_stays_counted() -> None:
    """The 500 may have sent the file's model calls, as with a Docling outage answer."""
    raised = await _client_raises(
        Response(500, json={"detail": "boom"}), Response(424, json=_backpressure({"sent": False, "retry_after": _COOLDOWN_S}))
    )

    assert provider_refusal_wait(raised) is None
    assert raised.code == ParseErrorCode.PARSE_BACKPRESSURE


@pytest.mark.asyncio
async def test_a_model_refusal_answer_after_a_429_with_retry_after_still_waits() -> None:
    """A 429 with Retry-After is the service declining before any work: nothing of the file was sent."""
    raised = await _client_raises(
        Response(429, headers={"Retry-After": "0"}, json={"success": False}),
        Response(424, json=_backpressure({"sent": False, "retry_after": _COOLDOWN_S})),
    )

    assert provider_refusal_wait(raised) == _COOLDOWN_S


@pytest.mark.parametrize(
    ("retry_after", "wait"),
    [("25", 0.0), ("soon", 0.0), (float("nan"), 0.0), (-3, 0.0), (True, 0.0), (1e12, 3600.0), (None, 0.0)],
    ids=["numeric-str", "str", "nan", "negative", "bool", "huge", "none"],
)
@pytest.mark.asyncio
async def test_an_untrusted_retry_after_in_a_refusal_never_breaks_the_wait(retry_after: object, wait: float) -> None:
    """Ignored unless a finite number, capped at an hour: the hand-back's own backoff then sets the wait."""
    raw = json.dumps(_backpressure({"sent": False, "retry_after": retry_after}))  # NaN as raw JSON: httpx's json= refuses it
    raised = await _client_raises(Response(424, content=raw.encode(), headers={"content-type": "application/json"}))

    assert provider_refusal_wait(raised) == wait
