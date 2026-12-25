"""Pdfplumber tables when the endpoint is gone at the moment the table model is acquired.

``pdfplumber_opencv_processor.py`` wraps ``indexing_table_model`` in ``except Exception`` ("without an LLM the tables still
index as plain rows"). In a remote record, ``PaidCallsUnavailable`` / ``PaidCallRefused`` from ``table_model`` must leave, not turn every table of the PDF into plain rows. ``test_mid_record_faults`` covers the same case for the library
entry (``indexing_table_model`` alone) but not the pdfplumber caller.
"""

from __future__ import annotations

import io
import logging
from unittest.mock import MagicMock

import pytest
from reportlab.pdfgen import canvas

from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.services.paid_calls.interface import PaidCallsUnavailable
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)


def grid_pdf() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 740, "Quarterly figures for the regions listed in the table below, as reported.")
    x0, y0, cw, rh, cols, rows = 72, 700, 110, 22, 4, 8
    for r in range(rows + 1):
        c.line(x0, y0 - r * rh, x0 + cols * cw, y0 - r * rh)
    for k in range(cols + 1):
        c.line(x0 + k * cw, y0, x0 + k * cw, y0 - rows * rh)
    for r in range(rows):
        for k in range(cols):
            c.drawString(x0 + k * cw + 4, y0 - r * rh - 15, ("Region", "Q1", "Q2", "Q3")[k] if r == 0 else f"{r * 10 + k}")
    c.showPage()
    c.save()
    return buf.getvalue()


async def test_pdfplumber_tables_when_the_endpoint_is_gone_before_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote(page_deadline_s=0.05)
    proc = PDFPlumberOpenCVProcessor(logger=logging.getLogger("qa"), config=MagicMock())
    parsed = await proc.parse_document("t.pdf", grid_pdf())
    remote.fabric._asgi.clear()                       # the endpoint is gone from here on
    with paid_cache(monkeypatch), remote.record():
        with pytest.raises(PaidCallsUnavailable):
            container = await proc.create_blocks(parsed)
            tables = [g for g in container.block_groups if str(getattr(g, "type", "")).endswith("table")]
            pytest.fail(f"completed with {len(tables)} table group(s) as plain rows; provider calls={provider.total}")
