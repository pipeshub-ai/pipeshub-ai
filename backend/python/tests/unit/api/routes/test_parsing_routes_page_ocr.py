"""``POST /api/v1/parse`` reads the pages of a text PDF that have no text layer, and answers a wait for a parse slot with a 429."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes import parsing
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.modules.parsers.parse_pool import ParseAbandonedError
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.services.docling.client import DoclingNotServing, DoclingUnavailableError
from app.services.messaging.consumer_concurrency import (
    ParseAdmissionTimeout,
    RequeueWithoutAttempt,
)
from app.services.parsing.interface import ParseError, ParseErrorCode
from app.services.parsing.providers.pdfplumber_parser import PdfPlumberParser
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from app.services.parsing.registry import ParserRegistry
from app.utils.llm import LLMUnavailableError
from tests.support import page_ocr_fixtures as fx
from tests.support.page_ocr_model import PHRASE, ai_config, fake_vlm
from tests.unit.api.routes.test_parsing_routes import _build_app

FORM = {"mime_type": "application/pdf", "extension": "pdf", "provider": "default"}


def _post(parser: object, content: bytes = b"%PDF-1.4 x") -> object:
    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    client = TestClient(_build_app(registry), raise_server_exceptions=False)
    return client.post("/api/v1/parse", files={"file": ("scan.pdf", content, "application/pdf")}, data=FORM)


def _raising(error: Exception) -> MagicMock:
    parser = MagicMock()
    parser.parse = AsyncMock(side_effect=error)
    return parser


def test_the_parse_route_reads_outlined_pages() -> None:
    ocr = MagicMock()
    ocr.parse = AsyncMock()
    plumber = PdfPlumberParser(PDFPlumberOpenCVProcessor(logger=MagicMock(), config=ai_config()))
    smart = SmartPDFParser(MagicMock(), ocr, large_pdf_parser=plumber)
    with fake_vlm(), patch("app.services.parsing.providers.smart_pdf_parser._detect_needs_ocr", return_value=(False, 40)), \
         patch("app.services.parsing.providers.smart_pdf_parser.docling_takes", return_value=False):
        response = _post(smart, fx.outlined_40())
    assert response.status_code == 200, response.text
    metadata = response.json()["data"]["metadata"] if "data" in response.json() else response.json()["metadata"]
    assert metadata["ocr_pages"] == list(range(21, 29))
    assert "ocr_provider" not in metadata
    assert PHRASE in response.text
    ocr.parse.assert_not_awaited()


def test_unreadable_ai_settings_answer_424_before_any_parse() -> None:
    processor = PDFPlumberOpenCVProcessor(logger=MagicMock(), config=ai_config(error=ConnectionError("down")))
    with patch.object(PDFPlumberOpenCVProcessor, "parse_document", AsyncMock()) as layout:
        response = _post(PdfPlumberParser(processor), fx.outlined_40())
    assert response.status_code == 424
    layout.assert_not_awaited()


def test_a_provider_outage_during_page_ocr_answers_424() -> None:
    from app.services.llm_gateway.gateway import ProviderUnavailableError

    outage = ProviderUnavailableError("down", provider="p", retry_after=30.0, sent=True)
    plumber = PdfPlumberParser(PDFPlumberOpenCVProcessor(logger=MagicMock(), config=ai_config()))
    with fake_vlm(dict.fromkeys(range(1, 9), outage)):
        response = _post(plumber, fx.outlined_40())
    assert response.status_code == 424


def _smart(layout_error: Exception, docling_error: Exception | None) -> tuple[SmartPDFParser, MagicMock]:
    docling, layout, ocr = MagicMock(), MagicMock(), MagicMock()
    docling.parse = AsyncMock(side_effect=docling_error)
    layout.parse = AsyncMock(side_effect=layout_error)
    ocr.parse = AsyncMock()
    return SmartPDFParser(docling, ocr, large_pdf_parser=layout), ocr


def _post_smart(parser: SmartPDFParser, *, docling_takes: bool = False) -> object:
    with patch("app.services.parsing.providers.smart_pdf_parser._detect_needs_ocr", return_value=(False, 10)), \
         patch("app.services.parsing.providers.smart_pdf_parser.docling_takes", return_value=docling_takes):
        return _post(parser)


@pytest.mark.parametrize(
    "docling_down",
    [lambda: DoclingNotServing("Docling is not serving"), lambda: DoclingUnavailableError("Docling failed", status_code=503)],
    ids=["not-serving", "plain-unavailable"],
)
@pytest.mark.parametrize("wait", [lambda: ParseAdmissionTimeout("parsing", 30.0), lambda: ParseAbandonedError("gone")], ids=["admission", "abandoned"])
def test_pool_waits_answer_backpressure_and_keep_doclings_verdict_when_it_is_down(wait, docling_down) -> None:
    # Primary route (the layout parser is primary): 429 with the reason, counted, and OCR never starts.
    smart, ocr = _smart(wait(), None)
    before = parsing.parse_admission_stats()
    response = _post_smart(smart)
    assert response.status_code == 429
    assert response.headers["Retry-After"]
    error = response.json()["error"]
    assert error["code"] == ParseErrorCode.PARSE_BACKPRESSURE.value and error["details"]["reason"] == "parse_pool"
    ocr.parse.assert_not_awaited()
    assert parsing.parse_admission_stats() != before, "the rejection is counted"

    # Docling is primary and down: the pool wait answers what Docling's error answers when the local parser fails, so
    # the record is counted as Docling's error says (a wait when Docling never took the file, an attempt when it did).
    error = docling_down()
    smart, ocr = _smart(wait(), error)
    response = _post_smart(smart, docling_takes=True)
    failed, _ = _smart(ParseError(ParseErrorCode.PARSE_FAILED, "layout parse failed"), docling_down())
    expected = _post_smart(failed, docling_takes=True)
    assert response.status_code == expected.status_code
    assert response.status_code == (424 if isinstance(error, DoclingNotServing) else 500)
    # Not the 429 of the primary route.
    ocr.parse.assert_not_awaited()


def test_a_docling_that_is_not_serving_keeps_its_424_and_a_bare_requeue_is_not_a_pool_wait() -> None:
    response = _post(_raising(DoclingNotServing("Docling is not serving")))
    assert response.status_code == 424
    bare = _post(_raising(RequeueWithoutAttempt("wait")))
    assert bare.status_code != 429


@pytest.mark.parametrize(
    "error",
    [AISettingsUnavailableError("store down"), LLMUnavailableError("down")],
    ids=["settings", "model"],
)
def test_other_waits_answer_the_same_when_docling_is_down(error: Exception) -> None:
    primary, _ = _smart(error, None)
    answered = _post_smart(primary)
    down, _ = _smart(error, DoclingNotServing("Docling is not serving"))
    also = _post_smart(down, docling_takes=True)
    assert answered.status_code == also.status_code == 424


def test_a_layout_parse_error_still_falls_back_as_before() -> None:
    smart, ocr = _smart(ParseError(ParseErrorCode.PARSE_FAILED, "bad"), None)
    ocr.parse = AsyncMock(side_effect=ParseError(ParseErrorCode.PARSE_FAILED, "ocr bad"))
    response = _post_smart(smart)
    assert response.status_code != 429
    ocr.parse.assert_awaited()


def _app_with_real_auth(parser: object) -> object:
    from fastapi import FastAPI

    from tests.support.parsing_app import _governor

    registry = MagicMock(spec=ParserRegistry)
    registry.resolve = MagicMock(return_value=parser)
    app = FastAPI()
    app.state.parser_registry = registry
    app.state.governor = _governor()
    app.container = MagicMock()
    app.include_router(parsing.router)
    return app


def test_page_ocr_reads_settings_inside_the_authenticated_request() -> None:
    """The AI settings read runs in the request's own org context, bound by the real ``authMiddleware`` from the verified
    token; a read from a detached context sees none (a client-supplied org never reaches it)."""
    from app.core.org_context import current_or_system

    seen: list[str | None] = []

    async def get_config(*_a: object, **_k: object) -> dict:
        context = current_or_system()
        seen.append(getattr(context, "org_id", None))
        return {"llm": [], "ocr": []}

    config = MagicMock()
    config.get_config = AsyncMock(side_effect=get_config)
    plumber = PdfPlumberParser(PDFPlumberOpenCVProcessor(logger=MagicMock(), config=config))
    payload = {"token_type": "scoped", "scopes": ["document:parse"], "orgId": "org-from-token"}
    with patch("app.api.middlewares.auth.isJwtTokenValid", AsyncMock(return_value=dict(payload))), \
         patch("app.api.middlewares.auth.resolve_request_role", AsyncMock(return_value="member")):
        client = TestClient(_app_with_real_auth(plumber), raise_server_exceptions=False)
        forged = client.post(
            "/api/v1/parse", files={"file": ("scan.pdf", fx.outlined_40(), "application/pdf")},
            data={**FORM, "org_id": "org-claimed-by-the-client"},
        )
        assert forged.status_code == 403 and not seen, "an org the token does not carry reads nothing"
        response = client.post(
            "/api/v1/parse", files={"file": ("scan.pdf", fx.outlined_40(), "application/pdf")},
            data={**FORM, "org_id": "org-from-token"},
        )
    assert response.status_code == 200, response.text
    assert seen == ["org-from-token"]
    # Control: outside a request nothing is bound, and the read fails closed.
    import asyncio

    from app.core.org_context import MissingOrgContext

    with pytest.raises(MissingOrgContext):
        asyncio.run(get_config())
