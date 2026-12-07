"""The table model's page render (opencv_layout_analyzer._detect_model_boxes)."""
import logging
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import app.modules.parsers.pdf.opencv_layout_analyzer as ola
from app.modules.parsers.pdf import table_detector

BOXES = {"table": [((0.1, 0.2, 0.9, 0.5), 0.9)], "picture": [], "caption": []}


def _page() -> MagicMock:
    page = MagicMock()
    page.to_image.side_effect = AssertionError("pdfium must not render in the parse thread")
    return page


def test_renders_through_the_raster_pool_at_72_dpi() -> None:
    img = np.zeros((792, 612, 3), np.uint8)
    with patch.object(ola, "_rasterize_page", return_value=(img, 1.0)) as raster, \
            patch.object(table_detector, "detect_layout_boxes", return_value=BOXES) as detect:
        assert ola._detect_model_boxes(_page(), "/tmp/doc.pdf") == BOXES
    assert raster.call_args.args[1] == 72
    assert raster.call_args.kwargs == {"pdf_path": "/tmp/doc.pdf", "raster_cache": None}
    assert detect.call_args.args[0] is img


class _Rasters:
    """A windowed model raster cache that records the pages asked of it."""

    def __init__(self, num_pages: int) -> None:
        self._num_pages = num_pages
        self.asked: list[int] = []

    def get(self, n: int) -> tuple[np.ndarray, float]:
        self.asked.append(n)
        return np.full((792, 612, 3), n, np.uint8), 1.0


def _numbered_page(n: int) -> MagicMock:
    page = _page()
    page.page_number = n
    return page


def test_uses_the_documents_model_raster_cache_a_batch_at_a_time() -> None:
    """Rendering page by page reopens the whole PDF each time: quadratic in its length.
    The cached pages go to the model MODEL_BATCH_PAGES at a time, in page order."""
    cache = _Rasters(num_pages=ola.MODEL_BATCH_PAGES + 2)

    def detect(imgs: list[np.ndarray]) -> list[dict]:
        return [{"table": [], "picture": [], "caption": [int(i[0, 0, 0])]} for i in imgs]

    with patch.object(ola, "_rasterize_page") as raster, \
            patch.object(table_detector, "detect_layout_boxes_batch", side_effect=detect) as batch:
        got = [ola._detect_model_boxes(_numbered_page(n), "/tmp/doc.pdf", cache)["caption"]
               for n in range(1, cache._num_pages + 1)]
    raster.assert_not_called()
    assert got == [[n] for n in range(1, cache._num_pages + 1)]
    assert [len(c.args[0]) for c in batch.call_args_list] == [ola.MODEL_BATCH_PAGES, 2]
    assert cache.asked == list(range(1, cache._num_pages + 1))
    assert ola.MODEL_RASTER_WINDOW_PAGES % ola.MODEL_BATCH_PAGES == 0


def test_a_failed_batch_falls_back_to_rule_tables(caplog: pytest.LogCaptureFixture) -> None:
    cache = _Rasters(num_pages=3)
    with patch.object(table_detector, "detect_layout_boxes_batch", side_effect=RuntimeError("render failed")), \
            caplog.at_level(logging.WARNING, logger=ola.__name__):
        assert ola._detect_model_boxes(_numbered_page(1), "/tmp/doc.pdf", cache) is None
    assert "render failed" in caplog.text


def test_a_failed_render_falls_back_to_rule_tables_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    error = RuntimeError("Failed to load document (PDFium: Data format error).")
    with patch.object(ola, "_rasterize_page", side_effect=error), \
            patch.object(table_detector, "detect_layout_boxes") as detect, \
            caplog.at_level(logging.WARNING, logger=ola.__name__):
        assert ola._detect_model_boxes(_page(), "/tmp/doc.pdf") is None
    detect.assert_not_called()
    assert "Data format error" in caplog.text


def test_a_gate_icon_inside_a_rule_figure_does_not_replace_it() -> None:
    figure = ola.LayoutRegion(type=ola.LayoutRegionType.IMAGE, bbox=(100.0, 100.0, 500.0, 400.0))
    inside = ((0.2, 0.15, 0.24, 0.18), 0.8)  # (122, 119)-(147, 143) on a 612x792 page
    half_in = ((0.155, 0.2, 0.175, 0.22), 0.8)  # x 94.9-107.1: about 58% inside the figure's left edge
    margin = ((0.02, 0.6, 0.06, 0.63), 0.8)

    kept = ola._gate_pictures_outside([inside, half_in, margin], [figure], 612.0, 792.0)

    assert kept == [margin]


def test_a_look_ahead_render_failure_keeps_the_requested_page() -> None:
    class Cache:
        _num_pages = 20

        def get(self, n: int) -> tuple:
            if n == 17:
                raise RuntimeError("render failed")
            return (np.full((792, 612, 3), n, np.uint8), None)

    cache = Cache()
    seen: list[int] = []

    def batch(imgs: list) -> list:
        seen.append(len(imgs))
        return [{"table": [], "picture": [], "caption": [], "page": int(i[0, 0, 0])} for i in imgs]

    with patch.object(table_detector, "detect_layout_boxes_batch", batch):
        assert ola._batched_model_boxes(14, cache)["page"] == 14
        assert ola._batched_model_boxes(16, cache)["page"] == 16
        assert seen == [3]  # pages 14-16; 17 failed and ended the batch
        with pytest.raises(RuntimeError):
            ola._batched_model_boxes(17, cache)
