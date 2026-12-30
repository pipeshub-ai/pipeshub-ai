"""The service and the in-process route read the pages without a text layer through one implementation."""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.services.parsing.providers.pdfplumber_parser import PdfPlumberParser
from tests.support import page_ocr_fixtures as fx
from tests.support.page_ocr_model import ai_config, fake_vlm

APP = Path(__file__).resolve().parents[4] / "app"


def _page_texts(container: object) -> dict[int, list[str]]:
    texts: dict[int, list[str]] = {}
    for block in container.blocks:
        texts.setdefault(block.citation_metadata.page_number, []).append(str(block.data))
    return texts


async def _in_process(content: bytes) -> object:
    from tests.unit.events.test_processor_deep import _make_processor

    proc = _make_processor()
    proc.config_service = ai_config()
    proc.graph_provider.get_document = AsyncMock(return_value={"_key": "r1"})
    captured = MagicMock()
    proc._convert_record = lambda r: captured
    proc._create_transform_context = MagicMock(return_value=MagicMock())
    with patch("app.events.processor.get_llm_for_role", AsyncMock(side_effect=RuntimeError("none"))), \
         patch("app.events.processor.IndexingPipeline") as pipeline:
        pipeline.return_value.apply = AsyncMock()
        async for _ in proc.process_pdf_with_pdf_plumber("x.pdf", "r1", content, "vr1"):
            pass
    return captured.block_containers


@pytest.mark.asyncio
@pytest.mark.timeout(180)
@pytest.mark.parametrize("make", [fx.small_12, lambda: fx.build([fx.TEXT] * 12)], ids=["small_12", "text_only_12"])
async def test_both_paths_read_the_same_pages_with_the_pdfplumber_provider(make) -> None:
    content = make()
    with fake_vlm():
        in_process = await _in_process(content)
        service = await PdfPlumberParser(PDFPlumberOpenCVProcessor(logger=MagicMock(), config=ai_config())).parse(
            content, "x.pdf", {"skip_table_enrichment": False},
        )
    assert _page_texts(in_process) == _page_texts(service.block_container)


# Every caller of the layout parse, with why it does not read pages without a text layer. A new caller of a PDF
# layout parse is either added here with a reason, or goes through ``parse_document_with_page_ocr``.
PLAIN_LAYOUT_PARSE_CALLERS = {
    "app/modules/parsers/pdf/pdfplumber_opencv_processor.py": "the page OCR method itself, and load_document for chat and agent files",
    "app/agents/actions/util/parse_file.py": "the agent parse tool reads a file on demand and has no record to note",
    "app/api/routes/chatbot.py": "chat attachments send page images to the model when a page needs it",
    "app/events/processor.py": "Docling, Word, PowerPoint and Markdown routes: not PDF text layers",
    "app/modules/parsers/html_parser/docling_html_parser.py": "HTML through Docling",
    "app/modules/parsers/markdown/docling_markdown_parser.py": "Markdown through Docling",
    "app/modules/parsers/pdf/docling_processor.py": "Docling's own parse",
    "app/services/docling/docling_service.py": "the Docling service",
    "app/services/parsing/providers/local_docling_parser.py": "the Docling route, 30 pages or fewer",
}
PAGE_OCR_CALLERS = {"app/events/processor.py", "app/services/parsing/providers/pdfplumber_parser.py"}


def _callers(name: str) -> set[str]:
    found: set[str] = set()
    for path in APP.rglob("*.py"):
        if path.relative_to(APP).parts[0] == "ee":
            continue  # a separately licensed tree: its parse callers sit outside this shared inventory
        source = path.read_text(encoding="utf-8-sig")
        if name not in source:
            continue
        tree = ast.parse(source)
        if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == name for n in ast.walk(tree)):
            found.add(str(path.relative_to(APP.parent)))
    return found


def test_every_plain_layout_parse_caller_is_listed_with_a_reason() -> None:
    assert _callers("parse_document") <= set(PLAIN_LAYOUT_PARSE_CALLERS), sorted(
        _callers("parse_document") - set(PLAIN_LAYOUT_PARSE_CALLERS)
    )
    assert _callers("parse_document_with_page_ocr") == PAGE_OCR_CALLERS
    assert not _callers("ocr_textless_pages"), "there is one implementation"
