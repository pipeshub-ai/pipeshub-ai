"""A real layered copy (Tesseract + OCRmyPDF) kept by indexing and served by the stream route's ``textLayer`` variant.

The viewer gets text it can select and search, on pages of exactly the original's geometry, with the words where the
scan draws them, so citation boxes computed on the original still line up.
"""

from __future__ import annotations

import io
import logging
from unittest.mock import AsyncMock, MagicMock

import pdfplumber
import pypdfium2
import pytest
from starlette.responses import Response

from app.modules.ocr import viewing
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.pipeline import add_text_layer
from app.modules.ocr.tesseract import TesseractProvider
from tests.unit.connectors.api.test_stream_record_text_layer import LayerWorld
from tests.unit.modules.ocr.real_tools.scoring import page_texts, recall
from tests.unit.modules.ocr.samples import SCAN_LINES, scan_pdf

pytestmark = pytest.mark.timeout(240)

LOG = logging.getLogger("test.ocr.view")


def _page_boxes(pdf: bytes) -> list[tuple[float, float, int]]:
    document = pypdfium2.PdfDocument(pdf)
    try:
        return [(*document[i].get_size(), document[i].get_rotation()) for i in range(len(document))]
    finally:
        document.close()


async def test_the_viewer_gets_a_real_layered_scan_that_matches_the_original_page_for_page() -> None:
    original = scan_pdf([SCAN_LINES], dpi=200)
    outcome = await add_text_layer(original, TesseractProvider(OcrLimits()), OcrLimits(), LOG)
    assert outcome.status == "done"

    stored: dict[str, bytes] = {}
    blob = MagicMock()

    async def save(org_id, record_id, name, ext, mime, data, *, document_path):  # noqa: ANN202
        stored["doc-1"] = data
        return "doc-1", len(data)

    blob.save_binary_to_storage = AsyncMock(side_effect=save)
    blob.purge_document = AsyncMock()
    graph = MagicMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    await viewing.keep_layer(
        graph, blob, LOG, org_id="org-1", record_id="rec-1", virtual_record_id="vr-1",
        content_rev="rev-2", outcome=outcome, stored=None,
    )
    fields = graph.update_node_fields_if_match.await_args.args[2]

    world = LayerWorld(layer=fields, content_rev="rev-2")
    world.kb.read = AsyncMock(return_value=Response(original, media_type="application/pdf"))
    world.blob.read_binary_from_storage = AsyncMock(side_effect=lambda org, doc: stored[doc])
    served = (await world.open()).body

    assert served == outcome.content
    assert page_texts(original) == [""]
    assert recall("\n".join(SCAN_LINES), page_texts(served)[0]) >= 0.95
    assert _page_boxes(served) == _page_boxes(original)
    with pdfplumber.open(io.BytesIO(served)) as pdf:
        words = {w["text"]: w for w in pdf.pages[0].extract_words()}
    # The scan draws the first line 0.8 inch from the left and top edges.
    assert words["CALIBRATION"]["x0"] == pytest.approx(0.8 * 72, abs=4)
    assert words["CALIBRATION"]["top"] == pytest.approx(0.8 * 72, abs=8)
