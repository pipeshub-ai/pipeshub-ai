# ruff: noqa: ANN401
"""The page OCR of a text PDF (pdfplumber route) in a remote record.

Every record opens remote. A text PDF has ``needs_ocr=False`` and a VLM plan, so it opens
remote. ``parse_document_with_page_ocr`` then reads the AI mode and ``aiModels`` in the pod and builds a local VLM handler
without ``remote_pages``. Expected: the textless page is read through ``PaidCalls.ocr_page`` and
nothing reaches a paid entry point outside ``PaidCalls``; the pod reads no AI setting.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.services.paid_calls.caps import OcrRoute
from tests.support.paid_cache import CountingModel
from tests.unit.modules.parsers.test_page_ocr import make_pdf
from tests.unit.services.paid_calls.support import (
    Fabric,
    caps,
    grant_context,
    make_world,
    remote_for,
)
from tests.unit.services.paid_calls.table_support import Remote
from tests.unit.services.paid_calls.test_reachability_under_tripwire import (  # noqa: F401
    CoreLifted,
    armed,
    open_armed_remote,
)


class Config:
    def __init__(self) -> None:
        self.reads: list[str] = []

    async def get_config(self, key: str, *_a: Any, **_k: Any) -> Any:
        self.reads.append(key)
        if "aiModels" in key or key.endswith("ai_models") or "ai" in key.lower():
            return {"llm": [{"provider": "openAI", "isMultimodal": True, "isDefault": True,
                             "configuration": {"model": "gpt-4o", "apiKey": "x"}}], "ocr": []}
        return {}


async def test_a_text_pdf_with_a_textless_page_in_a_remote_record(monkeypatch: pytest.MonkeyPatch, armed: list[str]) -> None:  # noqa: F811
    modes: list[str] = []

    async def mode() -> Any:
        modes.append("indexing_mode read in the pod")
        return MagicMock(private=False)

    monkeypatch.setattr("app.modules.pipeline.ai_mode.indexing_mode", mode)
    remote = await open_armed_remote()
    config = Config()
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("qa"), config=config)
    outcome: Any
    with remote.record():
        try:
            read = await proc.parse_document_with_page_ocr("x.pdf", make_pdf(["text", "outlined", "text"]))
            outcome = ("completed", read.ocr_pages, read.unread_pages)
        except Exception as exc:
            outcome = ("raised", type(exc).__name__, str(exc)[:200])
    report = {
        "outcome": outcome, "tripwire": armed, "pod_mode_reads": modes, "pod_config_reads": config.reads,
        "core_page_reads": len(remote.world.reader.calls) if hasattr(remote.world.reader, "calls") else "n/a",
    }
    assert armed == [] and not modes and not config.reads and outcome[0] == "completed", report
    # core really served the textless page: the page is read and not left unread, and the reader ran once, in core
    assert outcome[1] == [2] and outcome[2] == [], report
    assert len(remote.world.reader.calls) == 1, report


# --- the plan's OCR route decides ---------------------------------------------------------

class NoModels:
    """An org whose AI settings hold a text-only LLM and no OCR entry (the in-process control)."""

    async def get_config(self, key: str, *_a: Any, **_k: Any) -> Any:
        if "aiModels" in key:
            return {"llm": [{"provider": "openAI", "isMultimodal": False, "isDefault": True,
                             "configuration": {"model": "gpt-4o-mini", "apiKey": "x"}}], "ocr": []}
        return {}


async def _remote(route: OcrRoute) -> Remote:
    plan = caps(route=route)
    world = make_world(plan=plan)
    fabric = Fabric({"core": CoreLifted(world.app)})
    paid = remote_for(fabric, page_deadline_s=0.05)
    run = await paid.open_run(grant_context(jti=f"jti-{route.value}", plan=plan), orphan={})
    return Remote(world, fabric, paid, run, CountingModel("indexing"))


async def test_in_process_control_no_multimodal_model_completes_with_the_page_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.paid_calls.tripwire import in_process_paid_calls

    async def cloud() -> bool:
        return False

    monkeypatch.setattr("app.modules.parsers.pdf.page_ocr.mode_is_private", cloud)
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("qa"), config=NoModels())
    with in_process_paid_calls():
        read = await proc.parse_document_with_page_ocr("x.pdf", make_pdf(["text", "outlined", "text"]))
    assert read.ocr_pages == [] and read.unread_pages == [2]


@pytest.mark.parametrize("route", [OcrRoute.NONE, OcrRoute.REFUSED])
async def test_a_remote_record_whose_plan_is_not_vlm_completes_like_in_process(armed: list[str], route: OcrRoute) -> None:  # noqa: F811
    remote = await _remote(route)
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("qa"), config=NoModels())
    with remote.record():
        try:
            read = await proc.parse_document_with_page_ocr("x.pdf", make_pdf(["text", "outlined", "text"]))
        except Exception as exc:
            pytest.fail(f"route={route.value}: the record failed with {type(exc).__name__}: {str(exc)[:160]}")
    assert armed == []
    assert read.unread_pages == [2], (read.ocr_pages, read.unread_pages)
