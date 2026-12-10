"""In cpu mode, indexing a mixed corpus makes no model call.

Counted at the funnel: every model an indexing module can build (each module's ``get_llm_for_role``, and
``get_llm``), and every request the indexing gateway would send (``LLMGateway.call``). The corpus covers every gated
step: Excel and CSV (in process and in the parsing service), document tables (Docling enrichment, pdfplumber), image
descriptions, classification, named entities, the taxonomy merge, and the text-less page of a PDF too long for Docling
(the layout parser's page OCR, with a multimodal model configured). The same corpus under cloud reaches the funnel,
so the count is not zero by accident (negative control).
"""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ExtensionTypes, ProgressStatus
from app.core.org_context import for_org
from app.modules.parsers.csv.csv_parser import CSVParser
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.pdf import page_ocr
from app.modules.pipeline.models import Priority
from app.services.llm_gateway.gateway import LLMGateway
from app.utils import table_enrichment
from tests.unit.events.test_ai_mode_tables import (
    CSV_BYTES,
    ROWS,
    _drain,
    _processor,
    _xlsx_bytes,
)
from tests.unit.modules.parsers.test_page_ocr import LOCAL_VISION, make_pdf
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate
from tests.unit.modules.pipeline.test_ai_mode_dispatch import _view, _World
from tests.unit.modules.transformers.test_ai_mode_image_description import _described

ORG = "org-1"



class Funnel:
    def __init__(self) -> None:
        self.built = 0
        self.sent = 0

    async def build(self, *_args: object, **_kwargs: object) -> tuple[Any, dict[str, Any]]:
        self.built += 1
        llm = MagicMock()
        llm.ainvoke = AsyncMock(side_effect=self._send)
        return llm, {"contextLength": 8192}

    async def _send(self, *_args: object, **_kwargs: object) -> Any:  # noqa: ANN401
        self.sent += 1
        raise RuntimeError("the model is not reachable in this test")

    async def call(self, *_args: object, **_kwargs: object) -> Any:  # noqa: ANN401
        self.sent += 1
        raise RuntimeError("the model is not reachable in this test")


@pytest.fixture
def funnel(monkeypatch: pytest.MonkeyPatch) -> Funnel:
    counted = Funnel()
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and module is not None and hasattr(module, "get_llm_for_role"):
            monkeypatch.setattr(module, "get_llm_for_role", counted.build)
    monkeypatch.setattr("app.utils.llm.get_llm", counted.build)
    monkeypatch.setattr(LLMGateway, "call", counted.call)
    return counted


# Over the 30 pages Docling takes, so the layout parser and its page OCR read it; page 31 is drawn as outlines.
LONG_PDF_PAGES = ["text"] * 30 + ["outlined"]


async def _index_long_pdf() -> None:
    pdf = make_pdf(LONG_PDF_PAGES)
    pages = [SimpleNamespace(page_number=n, width=612, height=792, regions=[]) for n in range(1, len(LONG_PDF_PAGES) + 1)]
    config = FakeAiConfig(None)
    config.document = {"llm": [LOCAL_VISION], "ocr": []}
    with for_org(ORG, job="test"):
        plan = await page_ocr.plan_page_ocr(pdf, config, logging.getLogger("t"))  # type: ignore[arg-type]
        await plan.apply(pdf, pages)  # type: ignore[arg-type]


async def _index_corpus() -> None:
    proc, _ = _processor({
        ExtensionTypes.XLSX.value: ExcelParser(MagicMock(), MagicMock()),
        ExtensionTypes.CSV.value: CSVParser(config_service=MagicMock()),
    })
    for run in (
        lambda: _drain(proc.process_excel_document("b.xlsx", "rec-1", 1, "upload", ORG, _xlsx_bytes(ROWS), "vr-1")),
        lambda: _drain(proc.process_delimited_document("b.csv", "rec-2", CSV_BYTES, "vr-2")),
        lambda: ExcelParser(MagicMock(), MagicMock()).parse(_xlsx_bytes(ROWS), "b.xlsx", {}),
        lambda: CSVParser(config_service=MagicMock()).parse(CSV_BYTES, "b.csv", {}),
        lambda: table_enrichment.enrich_tables(None, [[["a", "b"], ["1", "2"]]], logger=logging.getLogger("t")),
        _index_long_pdf,
    ):
        try:
            with for_org(ORG, job="test"):
                await run()
        except Exception:
            pass


async def test_cpu_indexing_makes_no_model_call(funnel: Funnel) -> None:
    use_gate(FakeAiConfig("cpu"))
    await _index_corpus()
    world = _World("cpu")
    await world.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="index")
    assert world.producer.sent == []
    assert world.state("classify").status is ProgressStatus.SKIPPED  # type: ignore[union-attr]
    assert await _described("cpu") == 0
    assert (funnel.built, funnel.sent) == (0, 0)


async def test_the_same_corpus_under_cloud_reaches_the_funnel(funnel: Funnel) -> None:
    use_gate(FakeAiConfig("cloud"))
    await _index_corpus()
    assert funnel.built > 0


async def test_the_long_pdf_alone_reaches_the_funnel_under_cloud(funnel: Funnel) -> None:
    """Its text-less page would go to the vision model, so its zero under cpu is not an accident of the fixture."""
    use_gate(FakeAiConfig("cloud"))
    await _index_long_pdf()
    assert funnel.built > 0
