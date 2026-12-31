"""Tests for the POST /api/v1/extract/classify and /entities endpoints."""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import Response

from app.api.middlewares.auth import authMiddleware
from app.api.routes.extraction import router as extraction_router
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.models.blocks import SemanticMetadata
from app.modules.transformers.document_extraction import (
    DocumentClassification,
    ExtractionContentFilteredError,
    ExtractionLLMError,
    ExtractionTooLargeError,
    SubCategories,
    semantic_metadata_from_classification,
)
from app.utils.llm import (
    AI_SETTINGS_UNREADABLE,
    LLMNotConfiguredError,
    LLMUnavailableError,
)
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_text_free, failure_line
from tests.support.provider_errors import MARK, SENTINELS, openai_error, with_cause

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _authenticated_as_indexing(request: Request) -> Request:
    request.state.user = {
        "token_type": "scoped",
        "scopes": ["document:classify"],
        "orgId": "org-123",
    }
    return request


def _build_app(document_extraction) -> FastAPI:
    app = FastAPI()
    app.state.document_extraction = document_extraction
    app.include_router(extraction_router)
    app.dependency_overrides[authMiddleware] = _authenticated_as_indexing
    return app


def _empty_bc_dict() -> dict:
    return {"blocks": [], "block_groups": []}


def _semantic_metadata_dict() -> dict:
    return {
        "departments": ["Engineering"],
        "languages": ["English"],
        "topics": ["Testing"],
        "summary": "A test document.",
        "categories": ["Technical"],
        "sub_category_level_1": "Software",
        "sub_category_level_2": "Python",
        "sub_category_level_3": "Testing",
    }


# ---------------------------------------------------------------------------
# Success path
# ---------------------------------------------------------------------------


def test_classify_success() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(
        return_value=SemanticMetadata(
            departments=["Engineering"],
            languages=["English"],
            topics=["Testing"],
            summary="A test doc.",
            categories=["Technical"],
            sub_category_level_1="Software",
            sub_category_level_2="Python",
            sub_category_level_3="Testing",
        )
    )

    app = _build_app(mock_extraction)
    client = TestClient(app)

    response = client.post(
        "/api/v1/extract/classify",
        json={
            "block_container": _empty_bc_dict(),
            "org_id": "org-123",
            "departments": ["Engineering", "Finance"],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["classification"] is not None
    mock_extraction.classify.assert_awaited_once()


def test_classify_empty_document_returns_none_classification() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)

    app = _build_app(mock_extraction)
    client = TestClient(app)

    response = client.post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["classification"] is None


def test_classify_uses_provided_departments() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)

    app = _build_app(mock_extraction)
    client = TestClient(app)

    client.post(
        "/api/v1/extract/classify",
        json={
            "block_container": _empty_bc_dict(),
            "org_id": "org-123",
            "departments": ["Engineering", "Finance"],
        },
    )

    call_kwargs = mock_extraction.classify.call_args[1]
    assert call_kwargs["departments"] == ["Engineering", "Finance"]


def test_classify_forwards_record_name_and_type() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)

    app = _build_app(mock_extraction)
    client = TestClient(app)

    client.post(
        "/api/v1/extract/classify",
        json={
            "block_container": _empty_bc_dict(),
            "org_id": "org-123",
            "record_name": "Q3 Board Deck.pdf",
            "record_type": "FILE",
        },
    )

    call_kwargs = mock_extraction.classify.call_args[1]
    assert call_kwargs["record_name"] == "Q3 Board Deck.pdf"
    assert call_kwargs["record_type"] == "FILE"


def test_classify_shards_the_prompt_cache_by_the_record_id() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)
    TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123", "record_name": "file.pdf", "record_id": "rec-1"},
    )
    assert mock_extraction.classify.call_args[1]["shard_key"] == "rec-1"


def test_classify_runs_its_model_calls_as_the_callers_stage_job() -> None:
    """The job key in the request is the job the gateway admits the calls as, so the half-open trial of an open breaker
    rotates over the waiting jobs and one job does not carry every trial of a long outage."""
    from app.services.llm_gateway.gateway import current_job_key

    seen: list[str] = []

    async def classify(**_kwargs: object) -> None:
        seen.append(current_job_key())

    mock_extraction = MagicMock()
    mock_extraction.classify = classify
    client = TestClient(_build_app(mock_extraction))
    for body in ({"job_key": "classify:vr-1:rev-a"}, {}):
        response = client.post(
            "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123", **body}
        )
        assert response.status_code == 200
    assert seen == ["classify:vr-1:rev-a", ""]


def test_classify_refuses_an_oversized_job_key() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)
    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123", "job_key": "k" * 1000},
    )
    assert response.status_code == 422
    mock_extraction.classify.assert_not_called()


def test_classify_record_name_and_type_default_to_empty() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(return_value=None)

    app = _build_app(mock_extraction)
    client = TestClient(app)

    client.post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    call_kwargs = mock_extraction.classify.call_args[1]
    assert call_kwargs["record_name"] == ""
    assert call_kwargs["record_type"] == ""


def test_classify_reports_no_language_for_a_record_in_code_and_formats_only() -> None:
    classification = DocumentClassification(
        departments=["Engineering"], category="Technical",
        subcategories=SubCategories(level1="Software", level2="Python", level3="Testing"),
        languages=["Python", "YAML"], topics=["Testing"], summary="A test doc.",
    )
    mock_extraction = MagicMock()
    # DocumentExtraction.classify answers with the stored shape.
    mock_extraction.classify = AsyncMock(return_value=semantic_metadata_from_classification(classification))
    block_container = {
        "blocks": [{
            "index": 0, "type": "text", "format": "txt",
            "data": (
                "apiVersion: v1, kind: Service, metadata.name: payments, metadata.namespace: prod, "
                "metadata.labels.app: payments, spec.selector.app: payments, spec.type: ClusterIP"
            ),
        }],
        "block_groups": [],
    }

    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify",
        json={"block_container": block_container, "org_id": "org-123"},
    )

    assert response.status_code == 200
    assert response.json()["classification"]["languages"] == []


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def test_classify_unexpected_failure_returns_500_without_the_exception_text() -> None:
    """The exception text can quote document content, so the body carries a constant."""
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=RuntimeError("LLM timeout quoting the document"))

    app = _build_app(mock_extraction)
    client = TestClient(app)

    response = client.post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["error"] == "Unexpected error during classification"
    assert "quoting the document" not in response.text


def test_classify_refusal_is_not_answered_as_retryable() -> None:
    """A 5xx makes the extraction client send the whole document again."""
    from app.exceptions.non_retryable import NonRetryableError
    from app.services.base_client import TRANSIENT_STATUS_CODES

    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=NonRetryableError("over budget"))

    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    assert response.status_code == 422
    assert response.status_code not in TRANSIENT_STATUS_CODES
    body = response.json()
    assert {k: body[k] for k in ("success", "classification", "error", "error_code")} == {
        "success": False, "classification": None, "error": "over budget", "error_code": None,
    }
    assert isinstance(body["usage"], dict), "a refused request still says what it spent"


def test_classify_invalid_block_container_returns_422() -> None:
    mock_extraction = MagicMock()

    app = _build_app(mock_extraction)
    client = TestClient(app)

    response = client.post(
        "/api/v1/extract/classify",
        json={"block_container": "not-a-dict", "org_id": "org-123"},
    )

    assert response.status_code in {422, 500}


# ---------------------------------------------------------------------------
# Service-token enforcement (real signed tokens, real auth middleware)
# ---------------------------------------------------------------------------

JWT_SECRET = "session-secret-for-tests"
SCOPED_SECRET = "scoped-secret-for-tests"


class _SecretsConfigService:
    async def get_config(self, key, **kwargs):
        return {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}


def _service_token(scope: str, **claims) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iat": now, "exp": now + 3600, "scopes": [scope], **claims},
        SCOPED_SECRET,
        algorithm="HS256",
    )


def _real_auth_client(document_extraction: MagicMock) -> TestClient:
    app = _build_app(document_extraction)
    app.dependency_overrides.clear()
    app.container = SimpleNamespace(
        logger=lambda: logging.getLogger("test.extraction_routes.auth"),
        config_service=_SecretsConfigService,
    )
    return TestClient(app)


def _classifier() -> MagicMock:
    document_extraction = MagicMock()
    document_extraction.classify = AsyncMock(return_value=None)
    return document_extraction


def _post_classify(client: TestClient, token: str | None, org_id: str | None = None) -> Response:
    body: dict = {"block_container": _empty_bc_dict()}
    if org_id is not None:
        body["org_id"] = org_id
    return client.post(
        "/api/v1/extract/classify",
        json=body,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )


def test_classify_without_token_is_401_and_does_not_classify() -> None:
    document_extraction = _classifier()

    response = _post_classify(_real_auth_client(document_extraction), token=None, org_id="org-123")

    assert response.status_code == 401
    document_extraction.classify.assert_not_awaited()


def test_classify_with_parse_scope_is_403() -> None:
    document_extraction = _classifier()
    token = _service_token("document:parse", orgId="org-123")

    response = _post_classify(_real_auth_client(document_extraction), token, org_id="org-123")

    assert response.status_code == 403
    document_extraction.classify.assert_not_awaited()


def test_classify_uses_token_org_when_body_org_absent() -> None:
    document_extraction = _classifier()
    token = _service_token("document:classify", orgId="org-123")

    response = _post_classify(_real_auth_client(document_extraction), token)

    assert response.status_code == 200
    assert document_extraction.classify.call_args[1]["org_id"] == "org-123"


def test_classify_body_org_mismatch_is_403_and_does_not_classify() -> None:
    document_extraction = _classifier()
    token = _service_token("document:classify", orgId="org-123")

    response = _post_classify(_real_auth_client(document_extraction), token, org_id="org-other")

    assert response.status_code == 403
    assert response.json()["detail"] == "org_id does not match the service token"
    document_extraction.classify.assert_not_awaited()


def test_classify_token_without_org_is_401() -> None:
    document_extraction = _classifier()
    token = _service_token("document:classify")

    response = _post_classify(_real_auth_client(document_extraction), token, org_id="org-123")

    assert response.status_code == 401
    assert response.json()["detail"] == "Token missing orgId"
    document_extraction.classify.assert_not_awaited()


# ---------------------------------------------------------------------------
# POST /api/v1/extract/entities
# ---------------------------------------------------------------------------


_CONFIGURED_MODELS = {"llm": [{"modelKey": "k1", "isDefault": True, "configuration": {"model": "m"}}]}


@pytest.fixture
def entities_app(monkeypatch: pytest.MonkeyPatch):
    from app.modules.named_entities import extractor

    llm = AsyncMock(return_value=(None, None, "fake", "fake-model"))
    extract = AsyncMock(return_value=MagicMock(model_dump=MagicMock(return_value={"entities": []})))
    monkeypatch.setattr(extractor, "indexing_llm", llm)
    monkeypatch.setattr("app.utils.llm.load_ai_models", AsyncMock(return_value=_CONFIGURED_MODELS))
    monkeypatch.setattr(extractor, "NamedEntityExtractor", MagicMock(return_value=MagicMock(extract=extract)))
    app = _build_app(MagicMock())
    app.container = SimpleNamespace(config_service=lambda: None)
    app.state.entity_extraction_semaphore = asyncio.Semaphore(1)
    return app, llm, extract


def _post_entities(app: FastAPI, **body) -> Response:
    return TestClient(app).post(
        "/api/v1/extract/entities", json={"block_container": _empty_bc_dict(), **body},
    )


def test_entities_success_releases_the_slot(entities_app) -> None:
    app, _, extract = entities_app

    response = _post_entities(app, budgets={"max_turns": 3})

    assert response.status_code == 200
    assert extract.await_args.args[0].budgets.max_turns == 3
    assert not app.state.entity_extraction_semaphore.locked()


def test_entities_shard_the_prompt_cache_by_the_record_id(entities_app) -> None:
    app, llm, _ = entities_app

    assert _post_entities(app, record_name="file.pdf", record_id="rec-1").status_code == 200
    assert llm.await_args.kwargs["shard_key"] == "rec-1"


def test_entities_model_calls_run_as_the_caller_named_in_the_service_token(entities_app) -> None:
    from app.services.model_identity.call_context import peek_call_context

    app, llm, extract = entities_app
    seen = {}

    async def as_indexing_with_caller(request: Request) -> Request:
        request.state.user = {
            "token_type": "scoped",
            "scopes": ["document:classify"],
            "orgId": "org-123",
            "pcp": {"v": 1, "kind": "service", "sub": "indexing", "org": "org-123", "wl": "indexing"},
        }
        return request

    async def load_model(*_a: object, **_k: object) -> tuple[None, None, str, str]:
        seen["load"] = peek_call_context()
        return None, None, "fake", "fake-model"

    async def run_extract(*_a: object, **_k: object) -> MagicMock:
        seen["extract"] = peek_call_context()
        return MagicMock(model_dump=MagicMock(return_value={"entities": []}))

    llm.side_effect = load_model
    extract.side_effect = run_extract
    app.dependency_overrides[authMiddleware] = as_indexing_with_caller

    assert _post_entities(app).status_code == 200

    for step in ("load", "extract"):
        assert seen[step] is not None, f"the {step} step ran with no caller bound"
        assert seen[step].principal.service_name == "indexing"
        assert seen[step].principal.org_id == "org-123"


def test_entities_with_no_model_configured_look_only_for_deterministic_kinds(
    entities_app, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.named_entities.domain.kinds import semantic_kinds

    app, llm, extract = entities_app
    monkeypatch.setattr("app.utils.llm.load_ai_models", AsyncMock(return_value={}))

    assert _post_entities(app, enabled_kinds=["person", "currency"]).status_code == 200

    llm.assert_not_awaited()
    kinds = extract.await_args.args[0].enabled
    assert kinds and not semantic_kinds(kinds)


def test_entities_failure_answers_a_constant_and_releases_the_slot(entities_app) -> None:
    app, _, extract = entities_app
    extract.side_effect = RuntimeError("extraction broke")

    response = _post_entities(app)

    assert response.status_code == 500
    assert response.json()["error"] == "Unexpected error during entity extraction"
    assert "RuntimeError" not in response.text and "extraction broke" not in response.text
    assert not app.state.entity_extraction_semaphore.locked()


def test_entities_without_a_model_still_extracts_deterministically(entities_app) -> None:
    """The benchmark finding: a missing indexing model lost even the regex entities."""
    from app.utils.llm import LLMNotConfiguredError

    app, llm, extract = entities_app
    llm.side_effect = LLMNotConfiguredError()

    response = _post_entities(app)

    assert response.status_code == 200
    request = extract.await_args.args[0]
    assert (request.llm, request.transport) == (None, None)
    assert not app.state.entity_extraction_semaphore.locked()


def test_entities_when_busy_is_a_429_the_caller_treats_as_backpressure(entities_app, monkeypatch) -> None:
    from app.api.routes import extraction as route
    from app.services.base_client import parse_retry_after

    monkeypatch.setattr(route, "ENTITY_SLOT_WAIT_SECONDS", 0.01)
    app, llm, _ = entities_app
    app.state.entity_extraction_semaphore = asyncio.Semaphore(0)

    response = _post_entities(app)

    assert response.status_code == 429
    assert parse_retry_after(response.headers.get("Retry-After")) == route.ENTITY_BACKPRESSURE_RETRY_AFTER_SECONDS
    llm.assert_not_awaited()


def test_entities_waits_for_a_slot_freed_while_it_waits(entities_app) -> None:
    app, _, _ = entities_app
    semaphore = asyncio.Semaphore(0)
    app.state.entity_extraction_semaphore = semaphore

    async def free_soon() -> None:
        await asyncio.sleep(0.05)
        semaphore.release()

    original = semaphore.acquire

    async def acquire() -> bool:
        asyncio.get_running_loop().create_task(free_soon())
        return await original()

    semaphore.acquire = acquire  # type: ignore[method-assign]
    response = _post_entities(app)

    assert response.status_code == 200


def test_entities_invalid_budgets_is_422_and_takes_no_slot(entities_app) -> None:
    app, llm, _ = entities_app

    response = _post_entities(app, budgets={"max_turns": "lots"})

    assert response.status_code == 422
    llm.assert_not_awaited()
    assert not app.state.entity_extraction_semaphore.locked()


def test_classify_without_a_configured_llm_returns_422_with_error_code() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(
        side_effect=LLMNotConfiguredError("No LLM is configured for this organization")
    )
    client = TestClient(_build_app(mock_extraction))

    response = client.post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "LLM_NOT_CONFIGURED"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (LLMUnavailableError("connection refused"), "LLM_UNAVAILABLE"),
        (ExtractionLLMError("no usable output"), "LLM_FAILED"),
        (ExtractionContentFilteredError(), "LLM_CONTENT_FILTERED"),
        (ExtractionTooLargeError(), "LLM_REQUEST_TOO_LARGE"),
    ],
)
def test_model_failures_answer_424_with_a_code(error: Exception, code: str) -> None:
    """A dependency failed, not this service: a 5xx would be retried and trip the caller's breaker."""
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=error)
    client = TestClient(_build_app(mock_extraction))

    response = client.post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123"},
    )

    assert response.status_code == 424
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == code


def test_an_open_circuit_tells_the_caller_how_long_to_wait() -> None:
    from app.services.llm_gateway.gateway import ProviderUnavailableError

    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=ProviderUnavailableError("down", provider="p", retry_after=42.4))
    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )
    assert response.status_code == 424
    assert response.headers["Retry-After"] == "43"


def test_an_outage_before_the_circuit_opens_names_no_wait() -> None:
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=LLMUnavailableError("down"))
    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )
    assert response.status_code == 424
    assert "Retry-After" not in response.headers


def test_unreadable_ai_settings_are_a_424_that_sent_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """No model was picked, so nothing was sent: the caller's job waits uncounted. Not a 500, which the client would
    charge to its breaker and the stage count as a retry. Every wake of a paused job meets it, so the line is DEBUG."""
    store_text = "Failed to get key: config store at 10.0.0.7:2379 did not answer"
    error = AISettingsUnavailableError(AI_SETTINGS_UNREADABLE)
    error.__cause__ = ConnectionError(store_text)
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=error)
    caplog.set_level(logging.DEBUG, logger="app.api.routes.extraction")

    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )

    assert response.status_code == 424
    assert "Retry-After" not in response.headers
    body = response.json()
    assert (body["error_code"], body["sent"], body["requests"]) == (LLMUnavailableError.code, False, 0)
    assert body["error"] == AI_SETTINGS_UNREADABLE
    route_lines = [r for r in caplog.records if r.name == "app.api.routes.extraction"]
    assert [r.getMessage() for r in route_lines] == ["document_classify.deferred"]
    fields = failure_line(caplog.records, "document_classify.deferred", "unavailable", logging.DEBUG, "10.0.0.7")
    assert fields["org_id"] == "org-123"
    assert_text_free(caplog.records, "10.0.0.7")


def test_the_424_body_says_whether_a_request_reached_the_provider() -> None:
    from app.services.llm_gateway.gateway import ProviderUnavailableError

    for error, expected in [
        (ProviderUnavailableError("circuit open", provider="p", sent=False), (False, False, False)),
        (ProviderUnavailableError("failed", provider="p", sent=True, chargeable=True), (True, False, True)),
        (ProviderUnavailableError("trial failed", provider="p", sent=True, trial=True), (True, True, False)),
        (LLMUnavailableError("bare"), (True, False, False)),
    ]:
        mock_extraction = MagicMock()
        mock_extraction.classify = AsyncMock(side_effect=error)
        body = TestClient(_build_app(mock_extraction)).post(
            "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
        ).json()
        assert (body["sent"], body["trial"], body["chargeable"]) == expected


def test_an_open_breaker_refusal_is_not_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """While the breaker is open every paused job's wake is refused without a request: logging each at WARNING would
    write one line per job per wake. A request that reached the provider and failed is still a WARNING."""
    from app.services.llm_gateway.gateway import ProviderUnavailableError

    caplog.set_level(logging.DEBUG, logger="app.api.routes.extraction")
    for error in (
        ProviderUnavailableError("circuit open", provider="p", sent=False),
        ProviderUnavailableError("failed", provider="p", sent=True),
        LLMUnavailableError("bare"),
    ):
        mock_extraction = MagicMock()
        mock_extraction.classify = AsyncMock(side_effect=error)
        TestClient(_build_app(mock_extraction)).post(
            "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
        )
    levels = [r.levelno for r in caplog.records if r.getMessage() == "document_classify.failed"]
    assert levels == [logging.DEBUG, logging.WARNING, logging.WARNING]


def test_the_424_body_carries_the_key_digest_size_class_and_requests() -> None:
    """The indexing side needs them to charge, hold and read the key's ledger."""
    from app.services.llm_gateway.gateway import ProviderUnavailableError

    error = ProviderUnavailableError(
        "down", provider="ChatX:m@host", sent=True, chargeable=True, pk="abc123", size_class="l", requests=3
    )
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=error)
    body = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    ).json()
    assert (body["pk"], body["size_class"], body["provider"], body["requests"]) == ("abc123", "l", "ChatX:m@host", 3)


def test_entities_answers_a_provider_outage_with_a_424_and_what_it_spent(entities_app) -> None:
    """An outage of the model provider behind entity extraction is a 424 with the job's spend, not a 500: the caller
    pauses its job and counts the sends, instead of retrying the document until it dead-letters."""
    from app.services.llm_gateway.gateway import current_job_trace
    from app.utils.llm import LLMUnavailableError

    app, _, extract = entities_app

    async def outage(_request: object) -> object:
        trace = current_job_trace()
        assert trace is not None and trace.meter.allowance == 4, "the job's remaining allowance bounds the service's calls"
        trace.meter.failed += 2
        trace.note_attempt("pk-1", "l", "P", chargeable=True, trial=False)
        raise LLMUnavailableError("provider down", pk="pk-1", size_class="l", requests=2, chargeable=True)

    extract.side_effect = outage
    response = _post_entities(app, org_id="org-123", job_key="entities:vr:rev", send_allowance=4)

    assert response.status_code == 424
    body = response.json()
    assert body["error_code"] == "LLM_UNAVAILABLE"
    assert (body["usage"]["failed"], body["usage"]["charged"], body["usage"]["pk"]) == (2, 1, "pk-1")
    assert not app.state.entity_extraction_semaphore.locked()


def test_a_second_delivery_of_a_request_is_refused_without_spending(entities_app, monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller's client sent a request again after losing the reply: the service spends nothing for it and answers
    409 with what the first delivery spent."""
    from app.services.llm_gateway import remote_usage

    app, _, extract = entities_app

    async def already(job_key: str, request_id: str) -> dict:
        return {"failed": 2, "charged": 1}

    monkeypatch.setattr(remote_usage, "claim", already)
    response = _post_entities(app, org_id="org-123", job_key="entities:vr:rev", request_id="req-1")
    assert response.status_code == 409
    assert response.json()["error_code"] == "REPLAYED" and response.json()["usage"] == {"failed": 2, "charged": 1}
    extract.assert_not_awaited()
    assert not app.state.entity_extraction_semaphore.locked()


def test_a_request_records_what_it_spent_whatever_its_outcome(entities_app, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm_gateway import remote_usage

    app, _, extract = entities_app
    recorded: list[tuple[str, str, object]] = []

    async def first(job_key: str, request_id: str) -> bool:
        return True

    async def record(job_key: str, request_id: str, usage: object) -> None:
        recorded.append((job_key, request_id, usage))

    monkeypatch.setattr(remote_usage, "claim", first)
    monkeypatch.setattr(remote_usage, "record", record)
    extract.side_effect = RuntimeError("model blew up")
    response = _post_entities(app, org_id="org-123", job_key="entities:vr:rev", request_id="req-1")
    assert response.status_code == 500
    assert [(k, r) for k, r, _ in recorded] == [("entities:vr:rev", "req-1")]
    assert isinstance(recorded[0][2], dict) and "failed" in recorded[0][2]



def test_a_model_failure_answer_carries_what_the_request_spent() -> None:
    """A 424 for a model failure (and every other refusal) carries ``usage``: the caller retries the document and must
    count the failed sends behind this answer."""
    from app.modules.transformers.document_extraction import ExtractionLLMError
    from app.services.llm_gateway.gateway import current_job_trace

    async def failing(**_kwargs: object) -> None:
        trace = current_job_trace()
        assert trace is not None
        trace.meter.failed += 2
        raise ExtractionLLMError("no usable output")

    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=failing)
    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify",
        json={"block_container": _empty_bc_dict(), "org_id": "org-123", "job_key": "classify:vr:rev"},
    )
    assert response.status_code == 424
    assert response.json()["usage"]["failed"] == 2


@pytest.mark.parametrize(
    ("error", "error_class", "level"),
    [
        (lambda: with_cause(ExtractionLLMError(f"call failed: {MARK}"), openai_error(400)), "bad_request",
         logging.WARNING),
        (lambda: with_cause(LLMUnavailableError(f"p could not serve the call: {MARK}"), openai_error(429)),
         "rate_limited", logging.WARNING),
        (lambda: ExtractionLLMError("Document classification and the fallback summary both failed"), "bad_request",
         logging.WARNING),
    ],
    ids=["model-400", "outage-429", "both-failed"],
)
def test_a_model_failure_is_one_text_free_line_with_the_org(caplog, error, error_class, level) -> None:
    caplog.set_level(logging.DEBUG)
    mock_extraction = MagicMock()
    mock_extraction.classify = AsyncMock(side_effect=error())

    response = TestClient(_build_app(mock_extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )

    assert response.status_code == 424
    fields = failure_line(caplog.records, "document_classify.failed", error_class, level, *SENTINELS)
    assert fields["org_id"] == "org-123"
    assert_text_free(caplog.records, *SENTINELS)


# ---------------------------------------------------------------------------
# A model call refused for budget, through the route and the client (service mode)
# ---------------------------------------------------------------------------


async def test_a_classify_the_gateway_refused_for_budget_reaches_the_stage_as_a_pause() -> None:
    """Route answers EXTRACTION_BUDGET_REFUSED, the client raises ExtractionBudgetRefusedError, and the real ClassifyStage
    pauses the job instead of counting a retry (which dead-letters after three deliveries)."""
    import httpx
    from google.genai import errors as genai_errors

    from app.modules.pipeline.models import StageOutcome
    from app.modules.pipeline.stages.classify import ClassifyStage
    from app.modules.transformers.document_extraction import _call_failed
    from app.services.extraction.client import (
        BUDGET_REFUSED_CODE,
        ExtractionBudgetRefusedError,
        ExtractionClient,
    )
    from tests.support import stage_worker_harness as hs

    refusal = genai_errors.ClientError(402, {"type": "budget_exceeded", "message": "budget exceeded: 1 >= 1 dollars"}, None)
    failure = _call_failed("Document classification", refusal)
    failure.__cause__ = refusal
    extraction = MagicMock()
    extraction.classify = AsyncMock(side_effect=failure)
    wire = TestClient(_build_app(extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )
    assert wire.status_code == 424 and wire.json()["error_code"] == BUDGET_REFUSED_CODE

    # An ordinary failed call keeps its own code.
    extraction.classify = AsyncMock(side_effect=ExtractionLLMError("Document classification call failed: boom"))
    plain = TestClient(_build_app(extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )
    assert plain.json()["error_code"] == ExtractionLLMError.code

    # The client maps the code back to the budget error ...
    client = ExtractionClient(service_url="http://fake-extraction:8093", max_retries=1, config_service=MagicMock())
    client._context_length_ceiling = AsyncMock(return_value=None)  # type: ignore[method-assign]
    reply = httpx.Response(424, json=wire.json())
    from unittest.mock import patch

    from app.models.blocks import BlocksContainer

    with patch.object(client, "_post_for_job", new=AsyncMock(return_value=reply)):
        with pytest.raises(ExtractionBudgetRefusedError):
            await client.classify(BlocksContainer(blocks=[], block_groups=[]), "org-123")

        # ... and the stage built on that client pauses.
        class IO:
            async def current_record_ids(self, job: object) -> list[str]:
                return list(job.record_ids)  # type: ignore[attr-defined]

            async def load_blocks(self, job: object) -> object:
                return BlocksContainer(blocks=[], block_groups=[])

            async def departments(self, org: str) -> list[str]:
                return []

            async def classify(self, blocks: object, org: str, departments: object = None) -> object:
                return await client.classify(blocks, org, departments)

        result = await ClassifyStage.run(object.__new__(ClassifyStage), hs.make_job(), IO())  # type: ignore[arg-type]
    assert result.outcome is StageOutcome.PAUSED and result.waited_for == "model budget"


# ---------------------------------------------------------------------------
# A model call the gateway refused for model access, through the route and the client (service mode)
# ---------------------------------------------------------------------------


async def test_a_classify_refused_for_model_access_in_the_service_fails_the_stage_instead_of_retrying() -> None:
    """The refusal is met in the extraction service, where the worker's watcher cannot see it. The route names it, the
    client tells the watcher, and the worker fails the stage as it does for an in-process refusal."""
    from unittest.mock import patch

    import httpx

    from app.models.blocks import BlocksContainer
    from app.modules.pipeline.models import StageOutcome
    from app.modules.pipeline.stages.classify import ClassifyStage
    from app.modules.pipeline.worker import (
        MODEL_ACCESS_REFUSED,
        _fail_refused_model_access,
    )
    from app.services.extraction.client import ExtractionClient, ExtractionClientError
    from app.services.model_identity.errors import (
        MODEL_ACCESS_DENIED_CODE,
        GatewayPolicyError,
        GatewayPolicyKind,
        record_refusal,
        watch_refusals,
    )
    from tests.support import stage_worker_harness as hs

    async def refused(**_kwargs: object) -> None:
        record_refusal(GatewayPolicyError(GatewayPolicyKind.MODEL_ACCESS, status=403), "background")
        raise ExtractionLLMError("Document classification call failed")

    extraction = MagicMock()
    extraction.classify = AsyncMock(side_effect=refused)
    wire = TestClient(_build_app(extraction)).post(
        "/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"}
    )
    assert wire.status_code == 424 and wire.json()["error_code"] == MODEL_ACCESS_DENIED_CODE

    client = ExtractionClient(service_url="http://fake-extraction:8093", max_retries=1, config_service=MagicMock())
    client._context_length_ceiling = AsyncMock(return_value=None)  # type: ignore[method-assign]

    class IO:
        async def current_record_ids(self, job: object) -> list[str]:
            return list(job.record_ids)  # type: ignore[attr-defined]

        async def load_blocks(self, job: object) -> object:
            return BlocksContainer(blocks=[], block_groups=[])

        async def departments(self, org: str) -> list[str]:
            return []

        async def classify(self, blocks: object, org: str, departments: object = None) -> object:
            return await client.classify(blocks, org, departments)

    for answer, fails in ((wire.json(), True), ({**wire.json(), "error_code": ExtractionLLMError.code}, False)):
        reply = httpx.Response(424, json=answer)
        with patch.object(client, "_post_for_job", new=AsyncMock(return_value=reply)):
            with watch_refusals(), pytest.raises(ExtractionClientError):
                await client.classify(BlocksContainer(blocks=[], block_groups=[]), "org-123")
            # A fresh watcher, so only a refusal the stage itself passes on can fail it.
            with watch_refusals() as seen:
                result = await ClassifyStage.run(object.__new__(ClassifyStage), hs.make_job(), IO())  # type: ignore[arg-type]
        assert result.outcome is StageOutcome.RETRY
        # Any other failed call is still retried.
        final = _fail_refused_model_access(result, seen)
        assert (final.outcome, MODEL_ACCESS_REFUSED in (final.reason or "")) == (
            (StageOutcome.FAILED, True) if fails else (StageOutcome.RETRY, False)
        )


def test_a_refused_key_alerts_once_and_its_repeats_warn(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    async def refused(*_args: object, **_kwargs: object) -> None:
        raise with_cause(ExtractionLLMError(f"call failed: {MARK}"), openai_error(401))

    client = TestClient(_build_app(MagicMock(classify=refused)))
    for _ in range(2):
        client.post("/api/v1/extract/classify", json={"block_container": _empty_bc_dict(), "org_id": "org-123"})

    lines = [r for r in caplog.records if r.getMessage() == "document_classify.failed"]
    assert [(log_record_fields(r)["org_id"], r.levelno) for r in lines] == [
        ("org-123", logging.ERROR), ("org-123", logging.WARNING),
    ]
