"""The layout regions of every page of a PDF, read in a parse worker.

pdfminer's layout analysis is pure Python and holds the GIL for every page, so
``PDFPlumberOpenCVProcessor`` runs this in a ``parse_pool`` worker process,
which imports this module by name: keep its imports to the PDF libraries and
the layout analyser.
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass

import pdfplumber

from app.modules.parsers.pdf.opencv_layout_analyzer import (
    MODEL_DPI,
    MODEL_RASTER_WINDOW_PAGES,
    DocumentRasterCache,
    LayoutRegion,
    LayoutRegionType,
    extract_layout_regions,
)


@dataclass
class ParsedPageData:
    page_number: int
    width: float
    height: float
    regions: list[LayoutRegion]


# pdfplumber's text for a glyph with no Unicode mapping: not text, so never indexed.
_UNMAPPED_GLYPH_RE = re.compile(r"\(cid:\d+\)")


_cv2_cap = {"applied": False}


def _cap_cv2_threads() -> None:
    """Size OpenCV to the lane once per process: it otherwise uses every visible CPU.

    ``PIPESHUB_LANE_CV2_THREADS`` overrides the lane value; ``0`` leaves OpenCV alone.
    """
    if _cv2_cap["applied"]:
        return
    _cv2_cap["applied"] = True
    raw = os.environ.get("PIPESHUB_LANE_CV2_THREADS")
    if raw is None:
        raw = os.environ.get("PIPESHUB_LANE_THREADS", "")
    if raw.isdigit() and int(raw) > 0:
        import cv2

        cv2.setNumThreads(int(raw))


def _release_freed_memory() -> None:
    """Hand memory freed by a parse back to the OS.

    glibc keeps freed heap for reuse, so a long-lived worker grew from ~1.2 GB to
    ~4 GB over a run of long PDFs although each one peaks under 2 GB on its own.
    """
    with contextlib.suppress(OSError, AttributeError):  # not glibc (macOS, musl)
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def _drop_unmapped_glyphs(regions: list[LayoutRegion]) -> list[LayoutRegion]:
    """Remove "(cid:N)" glyph codes and the text regions left empty by it.

    Pages made mostly of them are routed to OCR (OCRStrategy.has_unreadable_text);
    this handles the rest, e.g. one unmapped font on an otherwise readable page.
    """
    kept = []
    for r in regions:
        r.text = _UNMAPPED_GLYPH_RE.sub("", r.text or "").strip()
        r.list_items = [t for t in (_UNMAPPED_GLYPH_RE.sub("", i).strip() for i in r.list_items) if t]
        if r.table_grid:
            r.table_grid = [
                [_UNMAPPED_GLYPH_RE.sub("", c) if isinstance(c, str) else c for c in row]
                for row in r.table_grid
            ]
        if r.type in (LayoutRegionType.TABLE, LayoutRegionType.IMAGE) or r.text or r.list_items:
            kept.append(r)
    return kept


def _table_collector(spool_dir: str | None, pdf_path: str):  # noqa: ANN202
    """The job collector of the structure-model shadow run, or ``None``. Failing to make one is not a parse failure."""
    if not spool_dir:
        return None
    try:
        from app.modules.parsers.pdf.table_hybrid_flow import (
            TableJobCollector,
            shadow_active,
        )

        return TableJobCollector(spool_dir, pdf_path) if shadow_active() else None
    except Exception as e:
        from app.utils.error_class import log_failure

        # an error opening the spool can name the document's path
        log_failure(logging.getLogger(__name__), "table_hybrid.no_collector", e, level=logging.WARNING, include_error_text=False)
        return None


def _table_emitter(model_cfg, pdf_path: str):  # noqa: ANN001, ANN202
    """The table emitter of ``PDF_TABLE_EXTRACTION=hybrid``, or ``None`` (any other mode, no configuration, or a failure to
    make one: the mode is then ``evidence``)."""
    if model_cfg is None:
        return None
    try:
        from app.modules.parsers.pdf.table_hybrid_emit import (
            TableEmitter,
            hybrid_active,
        )

        return TableEmitter(model_cfg, pdf_path) if hybrid_active() else None
    except Exception:
        logging.getLogger(__name__).warning("table hybrid emit: no emitter", exc_info=True)
        return None


def _layout_of(pdf_path: str, collector=None, emitter=None) -> list[ParsedPageData]:  # noqa: ANN001
    pages: list[ParsedPageData] = []
    with pdfplumber.open(pdf_path) as pdf:
        raster_cache = DocumentRasterCache(pdf_path, num_pages=len(pdf.pages))
        model_rasters = DocumentRasterCache(
            pdf_path, dpi=MODEL_DPI, num_pages=len(pdf.pages), window=MODEL_RASTER_WINDOW_PAGES
        )
        if emitter is not None:
            emitter.begin(len(pdf.pages))
        for page_index, page in enumerate(pdf.pages):
            started = time.monotonic()
            regions = _drop_unmapped_glyphs(
                extract_layout_regions(
                    page, pdf_path=pdf_path, raster_cache=raster_cache, model_raster_cache=model_rasters,
                    **({"table_collector": collector, "page_index": page_index} if collector is not None else {}),
                    **({"table_emitter": emitter, "page_index": page_index} if emitter is not None else {}),
                )
            )
            if emitter is not None:
                emitter.note_page(time.monotonic() - started)
            # pdf.pages keeps every Page, and each caches its parsed chars and
            # layout: ~5 MB a page until the PDF is closed.
            page.close()
            pages.append(
                ParsedPageData(
                    page_number=page_index + 1,
                    width=float(page.width),
                    height=float(page.height),
                    regions=regions,
                )
            )
    return pages


def _layout_with_tables(pdf_path: str, spool_dir: str | None, model_cfg) -> list[ParsedPageData]:  # noqa: ANN001
    collector = _table_collector(spool_dir, pdf_path)
    emitter = _table_emitter(model_cfg, pdf_path)
    try:
        return _layout_of(pdf_path, collector, emitter)
    finally:
        if emitter is not None:
            emitter.finish()
        # The collector holds the rendered document open: close it on a failed parse too (the worker outlives it).
        if collector is not None:
            collector.close()


def parse_pdf_layout(pdf_bytes: bytes, spool_dir: str | None = None, model_cfg=None) -> list[ParsedPageData]:  # noqa: ANN001
    """The pages' layout regions. With *spool_dir*, also spool the table jobs of the structure-model shadow run there;
    that never changes the result and never raises. With *model_cfg* (``table_hybrid_emit.ModelCfg``) and
    ``PDF_TABLE_EXTRACTION=hybrid``, the table grids of the layout model's boxes come from the table-structure service."""
    _cap_cv2_threads()
    # The rasteriser reads the file by path.
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf", prefix="pipeshub_pdf_") as tmp:
            tmp_path = tmp.name
            tmp.write(pdf_bytes)
            tmp.flush()
        return _layout_with_tables(tmp_path, spool_dir, model_cfg)
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        # The worker outlives the parse: hand its pages, chars and rasters back.
        _release_freed_memory()


def parse_pdf_layout_file(pdf_path: str, spool_dir: str | None = None, model_cfg=None) -> list[ParsedPageData]:  # noqa: ANN001
    """``parse_pdf_layout`` of a file that is already on disk (a record's spool file): the job carries the path, the
    worker opens the file read-only and never writes or removes it. *spool_dir* and *model_cfg* as there."""
    _cap_cv2_threads()
    try:
        return _layout_with_tables(pdf_path, spool_dir, model_cfg)
    finally:
        _release_freed_memory()
