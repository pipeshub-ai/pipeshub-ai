# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""The parse side of a remote record: it executes core's plan and reads no AI setting."""

from __future__ import annotations

import base64
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError
from app.models.blocks import BlocksContainer
from app.modules.parsers.pdf.vlm_ocr_strategy import VlmOutputTruncated
from app.services.paid_calls.caps import AiMode, OcrRoute
from app.services.paid_calls.context import RemoteRecord, bound_remote_record
from app.services.paid_calls.interface import PageRef, PathKind, RunRef, VlmMarkdown
from app.services.parsing.providers.ocr_parser import (
    OCRParser,
    OcrRefusedInPrivateModeError,
)
from tests.unit.services.paid_calls.support import caps

RUN = RunRef("org1", "rec1", "rev1", PathKind.REMOTE, "tok", "j1")


class FakePaid:
    kind = "remote"

    def __init__(self, plan, answer=None) -> None:
        self._plan, self.answer, self.calls = plan, answer, []

    def plan(self) -> Any:
        return self._plan

    async def ocr_page(self, run, image, media_type, page) -> Any:
        self.calls.append((run, image, media_type, page))
        return self.answer or VlmMarkdown(page.page_number, "md")


def parser(handler=None, resolver=None) -> tuple[OCRParser, MagicMock]:
    handler = handler or MagicMock(provider="vlmOCR")
    handler.process_document = AsyncMock(return_value={"pages": [], "markdown": "", "total_pages": 0})
    md = MagicMock()
    md.parse_string = AsyncMock()
    return OCRParser(handler, md, resolver), handler


@pytest.mark.parametrize(
    "plan",
    [caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL), caps(route=OcrRoute.REFUSED), caps(route=OcrRoute.GPU_LOCAL),
     caps(mode=AiMode.PRIVATE, route=OcrRoute.VLM)],
)
async def test_a_private_plan_is_refused_before_anything_is_sent(plan) -> None:
    ocr, handler = parser()
    with bound_remote_record(RemoteRecord(FakePaid(plan), RUN)), pytest.raises(OcrRefusedInPrivateModeError):
        await ocr._read_in_core(RemoteRecord(FakePaid(plan), RUN), b"%PDF")
    handler.process_document.assert_not_called()


async def test_a_plan_with_no_ocr_is_the_text_layer_fallbacks_reason() -> None:
    ocr, handler = parser()
    plan = caps(route=OcrRoute.NONE)
    with pytest.raises(MultimodalModelNotConfiguredError):
        await ocr._read_in_core(RemoteRecord(FakePaid(plan), RUN), b"%PDF")
    handler.process_document.assert_not_called()


async def test_parse_reads_no_ai_mode_for_a_remote_record() -> None:
    """With a resolver that explodes, a remote record's parse still reads the pages: the plan is the grant's."""
    resolver = MagicMock()
    resolver.resolve_for_indexing = AsyncMock(side_effect=AssertionError("the AI mode was read by the parsing process"))
    ocr, handler = parser(resolver=resolver)
    handler.process_document.return_value = {"pages": [], "markdown": "", "total_pages": 0, "unreadable_pages": []}
    ocr._process_vlm_ocr_result = AsyncMock(return_value=BlocksContainer(blocks=[], block_groups=[]))
    with bound_remote_record(RemoteRecord(FakePaid(caps()), RUN)):
        await ocr.parse(b"%PDF", "a.pdf", {})
    resolver.resolve_for_indexing.assert_not_called()
    assert callable(handler.process_document.call_args.kwargs["remote_pages"])


async def test_a_legacy_record_still_checks_the_mode_in_this_process() -> None:
    """With the route's org bound, a legacy record reads the org's AI mode here and is refused for a private org: the
    refusal comes from the mode, not from the missing-org guard."""
    from app.core import org_context

    resolver = MagicMock()
    resolver.resolve_for_indexing = AsyncMock(return_value=MagicMock(private=True))
    ocr, handler = parser(resolver=resolver)
    with org_context.bind(org_context.OrgContext("org1", None, "service", "test", "-")), \
            pytest.raises(OcrRefusedInPrivateModeError):
        await ocr.parse(b"%PDF", "a.pdf", {})
    resolver.resolve_for_indexing.assert_awaited_once_with("org1")
    handler.process_document.assert_not_called()


async def test_the_page_reader_sends_the_decoded_image_and_maps_resend_and_cut_off() -> None:
    from app.services.paid_calls.remote_vlm import remote_page_reader

    raw = b"\x89PNG\r\n-image"
    url = "data:image/png;base64," + base64.b64encode(raw).decode()
    paid = FakePaid(caps(), VlmMarkdown(4, "text"))
    read = remote_page_reader(RemoteRecord(paid, RUN))
    assert await read(url, 4, False) == ("text", False)
    await read(url, 4, True)
    assert [(c[1], c[2], c[3]) for c in paid.calls] == [
        (raw, "image/png", PageRef(4, 0)), (raw, "image/png", PageRef(4, 1)),
    ]
    paid.answer = VlmMarkdown(4, "partial", truncated=True, resend_possible=True)
    with pytest.raises(VlmOutputTruncated) as cut:
        await read(url, 4, False)
    assert cut.value.partial == "partial" and cut.value.resend_possible is True
    with pytest.raises(ValueError):
        await read("not a data url", 4, False)
