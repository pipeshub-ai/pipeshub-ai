"""The parsing service never runs its VLM OCR for an org in a private AI mode: it refuses before anything is sent,
and the record ends with the text layer it has or with that reason. Cloud keeps today's OCR."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request  # noqa: TC002 - FastAPI reads the dependency's annotation at runtime

from app.api.middlewares.auth import _bind_org_context, authMiddleware
from app.core import org_context
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.services.parsing.interface import ParseResult, ParserProvider
from app.services.parsing.providers.ocr_parser import (
    OCRParser,
    OcrRefusedInPrivateModeError,
)
from app.services.parsing.providers.smart_pdf_parser import SmartPDFParser
from tests.support.pdf_samples import blank_pdf
from tests.unit.modules.ocr.fakes import FakeConfig, cloud_vision, models, resolver
from tests.unit.services.parsing.test_parse_route_file_path import _client_and_parser

if TYPE_CHECKING:
    from contextlib import AbstractContextManager



def _as_org(org_id: str) -> AbstractContextManager[org_context.OrgContext]:  # what the parse route's auth binds from the verified service token
    return org_context.bind(org_context.OrgContext(
        org_id=org_id, user_id=None, kind="service", source="scoped_jwt", request_id="test",
    ))


def _ocr_parser(document: dict[str, Any] | None, *, with_resolver: bool = True) -> tuple[OCRParser, MagicMock]:
    handler = MagicMock(provider="vlmOCR")
    handler.process_document = AsyncMock(return_value={"pages": []})
    config = FakeConfig(document)
    return OCRParser(handler, MagicMock(), resolver(config) if with_resolver else None), handler


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
async def test_a_private_org_is_refused_before_the_handler_runs(mode: str) -> None:
    parser, handler = _ocr_parser(models(mode, llm=[cloud_vision()]))

    with pytest.raises(OcrRefusedInPrivateModeError):
        with _as_org("org-1"):
            await parser.parse(b"%PDF", "scan.pdf", {})

    handler.process_document.assert_not_called()


# A client-supplied org is never trusted: without the token's bound org nothing is sent.
@pytest.mark.parametrize("config", [None, {}, {"org_id": "org-1"}], ids=["none", "no-org", "client-org"])
async def test_without_a_verified_org_nothing_is_sent(config: dict[str, Any] | None) -> None:
    parser, handler = _ocr_parser(models("cloud"))

    with pytest.raises(OcrRefusedInPrivateModeError):
        await parser.parse(b"%PDF", "scan.pdf", config)

    handler.process_document.assert_not_called()


@pytest.mark.parametrize(("document", "with_resolver"), [(models("cloud"), True), (models(), True), (None, False)],
                         ids=["cloud", "no-mode", "no-resolver"])
async def test_cloud_keeps_todays_ocr(document: dict[str, Any] | None, with_resolver: bool) -> None:
    parser, handler = _ocr_parser(document, with_resolver=with_resolver)

    with _as_org("org-1"):
        await parser.parse(b"%PDF", "scan.pdf", {})

    handler.process_document.assert_awaited_once()


def _primary(text: str) -> MagicMock:
    blocks = [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data=text)] if text else []
    primary = MagicMock()
    primary.parse = AsyncMock(return_value=ParseResult(
        block_container=BlocksContainer(blocks=blocks, block_groups=[]), provider_used=ParserProvider.DEFAULT,
    ))
    return primary


async def test_a_private_scan_with_some_text_is_read_as_text_and_says_why_ocr_was_skipped() -> None:
    ocr, handler = _ocr_parser(models("cpu"))
    smart = SmartPDFParser(_primary("Cover page text"), ocr)

    with _as_org("org-1"):
        result = await smart.parse(blank_pdf(pages=2), "scan.pdf", {})

    assert result.metadata["ocr_skipped"] == "private AI mode"
    handler.process_document.assert_not_called()


async def test_a_private_scan_with_no_text_ends_with_the_refusal() -> None:
    ocr, handler = _ocr_parser(models("cpu"))
    smart = SmartPDFParser(_primary(""), ocr)

    with pytest.raises(OcrRefusedInPrivateModeError, match="private AI mode"):
        with _as_org("org-1"):
            await smart.parse(blank_pdf(pages=2), "scan.pdf", {})
    handler.process_document.assert_not_called()


def test_the_route_hands_the_parser_the_org_of_the_verified_token() -> None:
    client, parser = _client_and_parser()

    async def _real_binding(request: Request) -> Request:  # the stub's claims, bound as authMiddleware binds them
        request.state.user = {"token_type": "scoped", "scopes": ["document:parse"], "orgId": "org-123"}
        _bind_org_context(request, request.state.user)
        return request

    client.app.dependency_overrides[authMiddleware] = _real_binding
    bound: list[str | None] = []
    result = parser.parse.return_value

    async def _record(*_args: object, **_kwargs: object) -> ParseResult:
        bound.append(org_context.bound_org_id())
        return result

    parser.parse.side_effect = _record
    with patch("app.api.routes.parsing.acquire_gate_with_backpressure", AsyncMock(return_value=True)):
        response = client.post(
            "/api/v1/parse",
            files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
            data={"record_name": "a.pdf", "extension": "pdf", "provider": "default"},
        )

    assert response.status_code == 200
    assert parser.parse.await_args.args[2]["org_id"] == "org-123"
    assert bound == ["org-123"]  # what OCRParser reads


def test_the_parsing_service_builds_its_ocr_parsers_with_a_resolver_and_the_settings() -> None:
    """Read as syntax (importing the entry module starts the service's container in this process): both OCR parsers
    get the AI mode resolver (private-mode refusal) and the config service (the org's OCR provider, per request)."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[4] / "app" / "parsing_main.py").read_text(encoding="utf-8")
    calls = [
        n for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "OCRParser"
    ]
    assert len(calls) == 2
    for call in calls:
        passed = [a.id for a in call.args if isinstance(a, ast.Name)] + [k.arg for k in call.keywords]
        assert "ai_mode_resolver" in passed
        assert "config_service" in passed


async def test_a_workspace_that_turns_private_while_its_ocr_settings_load_sends_nothing() -> None:
    """The settings read before the send can be slow: the mode is read again after it, so the switch is seen."""
    parser, handler = _ocr_parser(models("cloud"))

    async def _load_while_the_admin_switches() -> MagicMock:
        parser._ai_mode_resolver = resolver(FakeConfig(models("cpu")))
        return handler

    with patch.object(parser, "_handler_for_org", _load_while_the_admin_switches), \
            pytest.raises(OcrRefusedInPrivateModeError), _as_org("org-1"):
        await parser.parse(b"%PDF", "scan.pdf", {})

    handler.process_document.assert_not_called()
