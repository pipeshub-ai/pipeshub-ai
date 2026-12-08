"""A failure in the structure-model shadow run is logged once, without its text: a parser, render or spool error can
quote the page or name the document's path."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Never
from unittest.mock import patch

from app.modules.parsers.pdf import layout_pages
from app.modules.parsers.pdf import opencv_layout_analyzer as ola
from app.modules.parsers.pdf import table_hybrid_flow as flow
from app.modules.parsers.pdf import table_reconcile as tr
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from tests.support.log_capture import failure_line
from tests.support.table_shadow import PAGE_H, PAGE_W, FakeDecision, grid_words

SECRET = "Item1 secret cell text"
PATH = "/srv/spool/Quarterly-salaries.pdf"
BOX = (40.0, 20.0, 300.0, 120.0)


def test_a_defect_report_failure_is_one_text_free_line(caplog) -> None:
    region = ola.LayoutRegion(type=ola.LayoutRegionType.TABLE, bbox=BOX, table_grid=[["a", "b"]])
    with caplog.at_level(logging.WARNING, logger=tr.logger.name), \
            patch.object(tr, "legacy_candidate", side_effect=RuntimeError(SECRET)):
        tr.shadow_hybrid(None, PAGE_W, PAGE_H, [region], [])
    assert region.table_hybrid is None
    failure_line(caplog.records, "table_hybrid.report_failed", "internal", logging.WARNING, SECRET)


def test_a_job_collection_failure_is_one_text_free_line_per_document(caplog, tmp_path) -> None:
    def broken(_page_index) -> Never:
        raise RuntimeError(f"{SECRET} on {PATH}")

    col = flow.TableJobCollector(str(tmp_path), PATH, renderer=broken)
    boxes = (BOX, (40.0, 220.0, 300.0, 320.0))
    with caplog.at_level(logging.WARNING, logger=flow.logger.name):
        col.collect_page(0, PAGE_W, PAGE_H, [FakeDecision(b) for b in boxes], [], None, [w for b in boxes for w in grid_words(b)])
    assert col.errors == 2
    failure_line(caplog.records, "table_hybrid.collect_failed", "internal", logging.WARNING, SECRET, PATH)


def test_a_collector_that_cannot_be_made_is_one_text_free_line(caplog, tmp_path) -> None:
    with caplog.at_level(logging.WARNING, logger=layout_pages.__name__), \
            patch.object(flow, "shadow_active", side_effect=OSError(f"cannot open {PATH}")):
        assert layout_pages._table_collector(str(tmp_path), PATH) is None
    failure_line(caplog.records, "table_hybrid.no_collector", "internal", logging.WARNING, PATH)


def test_a_shadow_run_that_cannot_start_is_one_text_free_line(caplog) -> None:
    owner = SimpleNamespace(logger=logging.getLogger("tests.table_hybrid.processor"))
    with caplog.at_level(logging.WARNING, logger=owner.logger.name), \
            patch.object(flow, "shadow_active", side_effect=OSError(f"cannot admit {PATH}")):
        assert PDFPlumberOpenCVProcessor._shadow_admit(owner, "r1", table_model=True) == (None, None, None)
    failure_line(caplog.records, "table_hybrid.not_started", "internal", logging.WARNING, PATH)
