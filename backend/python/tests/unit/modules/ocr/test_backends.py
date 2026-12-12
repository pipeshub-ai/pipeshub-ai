"""The three backends map what their engine returns onto the contract, and the vision backend stays local."""

from __future__ import annotations

import logging
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.ocr.azure_di import (
    AzureDocumentIntelligenceProvider,
    page_from_analysis,
)
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.provider import OcrBackendError, OcrModelNotLocalError, OcrProvider
from app.modules.ocr.tesseract import TesseractProvider, parse_tsv, render_scale
from app.modules.ocr.vlm import LocalVlmProvider, _PinnedVlmStrategy, markdown_to_lines
from tests.unit.modules.ocr.fakes import AZURE_DI, LOCAL_URL, cloud_vision, vision

LOG = logging.getLogger("test.ocr.backends")
TSV = "\n".join([
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
    "1\t1\t0\t0\t0\t0\t0\t0\t1000\t2000\t-1\t",
    "5\t1\t1\t1\t1\t1\t100\t200\t300\t50\t96.5\tInvoice",
    "5\t1\t1\t1\t1\t2\t420\t200\t100\t50\t91\t0931",
    "5\t1\t1\t1\t2\t1\t100\t300\t200\t50\t-1\tTotal",
    "5\t1\t1\t1\t2\t2\t320\t300\t200\t50\t88\t   ",
])


def test_every_backend_is_an_ocr_provider() -> None:
    for provider in (
        TesseractProvider(OcrLimits()),
        AzureDocumentIntelligenceProvider(AZURE_DI),
        LocalVlmProvider(vision(LOCAL_URL, local=True), MagicMock(), LOG),
    ):
        assert isinstance(provider, OcrProvider)
        assert provider.identity.backend in ("cpu_local", "api", "gpu_local")


def test_tesseract_tsv_becomes_lines_of_words_with_page_relative_boxes() -> None:
    page = parse_tsv(TSV, 3, 1000, 2000, "eng")

    assert (page.page_number, page.text) == (3, "Invoice 0931\nTotal")
    first = page.lines[0].words[0]
    assert first.bbox == pytest.approx((0.1, 0.1, 0.4, 0.125))
    assert (first.confidence, first.language) == (pytest.approx(0.965), "eng")
    assert page.lines[1].words[0].confidence is None


def test_pages_render_at_their_scan_resolution_or_300_dpi_within_bounds_and_the_cap() -> None:
    assert render_scale(595, 842, 9.0) == pytest.approx(300 / 72)
    assert render_scale(595, 842, 9.0, image_dpi=200.0) == pytest.approx(200 / 72)
    assert render_scale(595, 842, 9.0, image_dpi=72.0) == pytest.approx(150 / 72)
    assert render_scale(595, 842, 40.0, image_dpi=2400.0) == pytest.approx(400 / 72)
    poster = render_scale(2384, 3370, 9.0)
    assert (2384 * poster) * (3370 * poster) <= 9.0e6 + 1


def _point(x: float, y: float) -> NS:
    return NS(x=x, y=y)


def _quad(x0: float, y0: float, x1: float, y1: float) -> list[NS]:
    return [_point(x0, y0), _point(x1, y0), _point(x1, y1), _point(x0, y1)]


def _analysed_page() -> NS:
    return NS(
        page_number=2, width=8.5, height=11.0, unit="inch",
        lines=[
            NS(content="Invoice 0931", polygon=_quad(1.0, 1.0, 4.0, 1.5), spans=[NS(offset=0, length=12)]),
            NS(content="Total", polygon=_quad(1.0, 2.0, 2.0, 2.5), spans=[NS(offset=13, length=5)]),
        ],
        words=[
            NS(content="Invoice", polygon=_quad(1.0, 1.0, 2.5, 1.5), confidence=0.99, span=NS(offset=0, length=7)),
            NS(content="0931", polygon=_quad(2.7, 1.0, 4.0, 1.5), confidence=0.95, span=NS(offset=8, length=4)),
            NS(content="Total", polygon=_quad(1.0, 2.0, 2.0, 2.5), confidence=0.9, span=NS(offset=13, length=5)),
        ],
    )


def test_azure_words_go_to_their_lines_with_boxes_relative_to_the_page() -> None:
    page = page_from_analysis(_analysed_page())

    assert page.text == "Invoice 0931\nTotal"
    assert page.lines[0].bbox == pytest.approx((1 / 8.5, 1 / 11, 4 / 8.5, 1.5 / 11))
    assert page.lines[1].words[0].confidence == 0.9


class _FakeAzure:
    def __init__(self, pages: list[Any], fail: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._pages, self._fail = pages, fail

    async def __aenter__(self) -> _FakeAzure:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def begin_analyze_document(self, model: str, **kwargs: object) -> NS:
        self.calls.append({"model": model, **kwargs})
        if self._fail:
            raise self._fail
        return NS(result=AsyncMock(return_value=NS(pages=self._pages)))


async def test_azure_is_sent_only_the_pages_asked_for_and_names_the_ones_it_did_not_return() -> None:
    fake = _FakeAzure([_analysed_page()])
    provider = AzureDocumentIntelligenceProvider(AZURE_DI, client_factory=lambda *_: fake)

    result = await provider.recognize(b"%PDF", [5, 2], timeout_s=10)

    assert fake.calls[0]["pages"] == "2,5"
    assert fake.calls[0]["model"] == "prebuilt-document"
    assert [p.page_number for p in result.pages] == [2]
    assert result.failed_pages == (5,)
    assert result.identity.backend == "api"


@pytest.mark.parametrize(
    ("entry", "fail"),
    [({"provider": "azureDI", "configuration": {"endpoint": "https://x"}}, None), (AZURE_DI, RuntimeError("503"))],
    ids=["no-key", "service-error"],
)
async def test_azure_failures_are_backend_errors(entry: dict[str, Any], fail: Exception | None) -> None:
    provider = AzureDocumentIntelligenceProvider(entry, client_factory=lambda *_: _FakeAzure([], fail))

    with pytest.raises(OcrBackendError):
        await provider.recognize(b"%PDF", [1], timeout_s=10)


def test_a_vision_models_markdown_becomes_plain_lines() -> None:
    markdown = "# Invoice **0931**\n\n{{IMAGE: logo of a company}}\n| Item | Qty |\n|---|---|\n| Gauge | 2 |\n- first point\n1. numbered"

    assert markdown_to_lines(markdown) == ["Invoice 0931", "Item Qty", "Gauge 2", "first point", "numbered"]


async def test_the_pinned_strategy_builds_no_client_for_a_model_that_is_not_local() -> None:
    strategy = _PinnedVlmStrategy(LOG, MagicMock(), vision(LOCAL_URL, local=True))
    with patch("app.modules.parsers.pdf.vlm_ocr_strategy.build_chat_model", new_callable=AsyncMock) as build:
        with pytest.raises(OcrModelNotLocalError):
            await strategy._create_llm_from_config(cloud_vision())
        build.assert_not_called()
        await strategy._get_multimodal_llm()
    assert build.await_args.args[1] == "openAICompatible"


async def test_the_vision_backend_maps_its_pages_back_to_the_documents_numbers() -> None:
    provider = LocalVlmProvider(vision(LOCAL_URL, local=True), MagicMock(), LOG)

    async def fake_load(self: _PinnedVlmStrategy, content: bytes) -> None:
        self.document_analysis_result = {"pages": [{"page_number": 1, "markdown": "# Page seven"}, {"page_number": 2, "markdown": ""}]}

    with patch("app.modules.parsers.parse_pool.submit", new_callable=AsyncMock, return_value=b"%PDF subset"), \
         patch.object(_PinnedVlmStrategy, "load_document", fake_load):
        result = await provider.recognize(b"%PDF", [7, 9], timeout_s=5)

    assert [(p.page_number, p.text, p.box_source) for p in result.pages] == [(7, "Page seven", "estimated"), (9, "", "estimated")]
    assert result.failed_pages == ()


async def test_a_page_the_vision_model_did_not_read_whole_is_listed_with_what_it_gave() -> None:
    """The strategy keeps a page's partial text and lists it as unreadable (an error or a cut-off answer) or refused:
    both keep their text and are named, so the pipeline marks the record partial, never done."""
    provider = LocalVlmProvider(vision(LOCAL_URL, local=True), MagicMock(), LOG)

    async def fake_load(self: _PinnedVlmStrategy, content: bytes) -> None:
        self.document_analysis_result = {
            "pages": [{"page_number": 1, "markdown": "Whole"}, {"page_number": 2, "markdown": "Cut off mid"},
                      {"page_number": 3, "markdown": ""}],
            "unreadable_pages": [2], "refused_pages": [3],
        }

    with patch("app.modules.parsers.parse_pool.submit", new_callable=AsyncMock, return_value=b"%PDF subset"), \
         patch.object(_PinnedVlmStrategy, "load_document", fake_load):
        result = await provider.recognize(b"%PDF", [4, 5, 6], timeout_s=5)

    assert [(p.page_number, p.text) for p in result.pages] == [(4, "Whole"), (5, "Cut off mid"), (6, "")]
    assert result.failed_pages == (5, 6)
    assert result.unread == ((5, "not_read"), (6, "failed"))


def test_tesseract_stops_starting_pages_at_the_document_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eight pages of half a second each on one job, a one-second deadline: the pages still queued at the deadline
    are failed and never started, and the job returns the pages it read (all eight started before)."""
    import time

    from app.modules.ocr import tesseract
    from tests.unit.modules.ocr.samples import scan_pdf

    started: list[int] = []

    def slow_read(png: str, page_number: int, size: tuple[int, int], limits: OcrLimits) -> object:
        started.append(page_number)
        time.sleep(0.5)
        return parse_tsv(TSV, page_number, *size, "eng")

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_read_page", slow_read)

    result = tesseract.tesseract_pages(scan_pdf([["a"]] * 8, dpi=50), list(range(1, 9)), OcrLimits(jobs=1), 1.0)

    assert len(started) < 8 and set(result.failed_pages) == set(range(1, 9)) - set(started)
    assert [p.page_number for p in result.pages] == sorted(started)


def test_a_failed_render_leaves_no_queued_page_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writing a later page fails: the call raises, and the pages still queued are never started. The first page is
    held running (an event, no sleep) until the failure has been raised, so the queue is certainly not drained."""
    import threading

    from app.modules.ocr import tesseract
    from tests.unit.modules.ocr.samples import scan_pdf

    started: list[int] = []
    release = threading.Event()

    def held_read(png: str, page_number: int, size: tuple[int, int], limits: OcrLimits) -> object:
        started.append(page_number)
        release.wait(30)
        return parse_tsv(TSV, page_number, *size, "eng")

    saved: list[int] = []
    real_open = tesseract.io.open

    def failing_open(path: str, mode: str = "r", *args: object, **kwargs: object) -> object:
        saved.append(1)
        if len(saved) == 4:
            release.set()  # the failure is being raised now; the running page may finish
            raise OSError("disk full")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(tesseract, "tesseract_version", lambda: "5.3.0")
    monkeypatch.setattr(tesseract, "_read_page", held_read)
    monkeypatch.setattr(tesseract.io, "open", failing_open)

    try:
        with pytest.raises(OSError, match="disk full"):
            tesseract.tesseract_pages(scan_pdf([["a"]] * 6, dpi=50), list(range(1, 7)), OcrLimits(jobs=1), 60.0)
    finally:
        release.set()

    assert started == [1]  # pages 2 and 3 were queued behind it and cancelled


@pytest.mark.parametrize("backend", ["onnxtr", "rapidocr"])
def test_a_page_the_document_does_not_have_is_unread_not_timed_out(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    """The renderer yields None for page 2 of a one-page PDF at once, with the whole budget left; a late page is a
    ``timed_out`` refusal from the renderer, never inferred from the missing image."""
    from app.modules.ocr import onnxtr_backend, rapidocr_backend
    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.render import RenderRefused
    from app.modules.ocr.result import TIMED_OUT

    module = onnxtr_backend if backend == "onnxtr" else rapidocr_backend
    monkeypatch.setattr(module, "page_images", lambda *_a, **_k: iter([(2, None, 0), (3, RenderRefused(TIMED_OUT), 0)]))
    monkeypatch.setattr(module, "_predictor" if backend == "onnxtr" else "_engine", lambda *_a, **_k: None)
    run = module.onnxtr_pages if backend == "onnxtr" else module.rapidocr_pages

    result = run(b"%PDF", [2, 3], OcrLimits(), 60.0)

    assert result.failed_pages == (2, 3)
    assert dict(result.unread) == {3: TIMED_OUT}
