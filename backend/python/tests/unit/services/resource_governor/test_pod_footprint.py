"""The footprint table, and its pin to ``docs/parse-memory-estimate.md`` ("Parse pod")."""
from __future__ import annotations

import pathlib
import re

import pytest

from app.services.resource_governor import pod_footprint as pf
from app.services.resource_governor import shape_estimate
from app.services.resource_governor.pod_footprint import (
    MIB,
    TableFootprint,
    documented_minimum_limit_bytes,
)

DOC = pathlib.Path(__file__).resolve().parents[6] / "docs" / "parse-memory-estimate.md"


@pytest.mark.parametrize("size_mib", [0.1, 4.6, 8.5, 22.9, 30])
def test_a_pdf_of_up_to_the_page_limit_is_priced_by_docling_alone(size_mib: float) -> None:
    # Docling is the lightest path and the one a short PDF takes; its PdfPlumber fallback is not added to the price
    size = int(size_mib * MIB)
    assert TableFootprint().peak_bytes("pdf", size, 10) == pf.docling_pdf_bytes(size)
    assert abs(TableFootprint().peak_bytes("pdf", size, 10) - (540 + 10 * size_mib) * MIB) < 64


def test_a_long_pdf_takes_the_pool_row_measured_in_a_pod() -> None:
    size = 157_000
    assert TableFootprint().peak_bytes("pdf", size, 49) == pf.layout_pdf_bytes(size)
    # +794 MiB in-parse (166 KB, 49 pages) and +774 to +858 after the parse: the 870 intercept is at or above all of them
    assert 774 * MIB <= pf.layout_pdf_bytes(size) <= 890 * MIB


def test_a_corpus_of_157_kb_pdfs_prices_below_what_a_2560_pod_holds_idle() -> None:
    # 157 KB text PDFs of 10, 30, 31 and 49 pages: the settled reading and the idle headroom (160 MiB) fit 2560 MiB
    for pages in (10, 30, 31, 49):
        got = TableFootprint().peak_bytes("pdf", 157_000, pages)
        assert 1442 * MIB + got + 160 * MIB <= 2560 * MIB, pages


def test_an_unknown_page_count_is_priced_as_a_short_pdf() -> None:
    assert TableFootprint().peak_bytes("pdf", 70_000, None) == TableFootprint().peak_bytes("pdf", 70_000, 10)


def test_rows_never_fall_with_size() -> None:
    sizes = [int(x * MIB) for x in (0.01, 1, 5, 20, 30, 60)]
    for reader in ("pdf", "docx", "pptx", "xlsx"):
        got = [TableFootprint().peak_bytes(reader, s, 5) for s in sizes]
        assert got == sorted(got)


@pytest.mark.parametrize("reader", ["docx", "pptx", "xlsx"])
def test_office_rows_are_the_shape_estimate_tree(reader: str) -> None:
    tree = shape_estimate.estimate(reader, 3 * MIB).tree_bytes
    # DOCX and PPTX run in a recycled worker that imports the application and docling: not less than 460 MiB (440 to 456 measured)
    floor = pf.RECYCLED_OFFICE_MIN_BYTES if reader in ("docx", "pptx") else 0
    assert TableFootprint().peak_bytes(reader, 3 * MIB, None) == max(tree, floor)


@pytest.mark.parametrize("reader", ["csv", "json", "md", "txt", "html", "png", "code", None, "unknown"])
def test_unmeasured_kinds_are_unguarded(reader: str | None) -> None:
    assert TableFootprint().peak_bytes(reader, 5 * MIB, None) is None


def _doc_table() -> dict[str, float]:
    text = DOC.read_text()
    section = text[text.index("## Parse pod"):]
    rows = re.findall(r"^\| ([^|]+) \| ([\d.]+) \|$", section, flags=re.M)
    return {name.strip(): float(value) for name, value in rows}


def test_the_table_matches_the_doc() -> None:
    doc = _doc_table()
    assert doc["Docling PDF intercept (MiB)"] == pf.DOCLING_PDF_BASE_MIB
    assert doc["Docling PDF slope (MiB per MiB of file)"] == pf.DOCLING_PDF_SLOPE
    assert doc["Docling models (MiB), added while Docling is down or has not loaded them"] == pf.DOCLING_MODEL_BYTES // MIB
    assert doc["Pool PDF intercept (MiB), a PDF over the page limit"] == pf.LAYOUT_PDF_BASE_MIB
    assert doc["Pool PDF slope (MiB per MiB of file)"] == pf.LAYOUT_PDF_SLOPE
    assert doc["Fallback after Docling fails, intercept (MiB), one measurement"] == pf.FALLBACK_PDF_BASE_MIB
    assert doc["Pod base (MiB), the NeverFits floor"] == pf.POD_BASE_BYTES // MIB
    assert doc["Highest settled reading (MiB)"] == pf.SETTLED_MAX_BYTES // MIB
    assert doc["Highest in-parse reading of any measured parse (MiB)"] == pf.MEASURED_PEAK_MAX_BYTES // MIB
    assert doc["Headroom floor (MiB)"] == 256
    assert doc["Headroom (percent of the limit)"] == 5
    assert doc["Documented minimum limit (GiB)"] == documented_minimum_limit_bytes() // 2**30


def test_the_minimum_covers_the_highest_measured_reading_plus_headroom_and_no_more_than_a_gib_beyond() -> None:
    need = pf.MEASURED_PEAK_MAX_BYTES + 256 * MIB
    assert documented_minimum_limit_bytes() >= need
    assert documented_minimum_limit_bytes() - need < 2**30


def test_min_limit_names_what_the_pod_base_needs() -> None:
    foot = TableFootprint().peak_bytes("pdf", 1 * MIB, 10)
    need = pf.min_limit_bytes(foot, 0.05, 256 * MIB)
    assert need - max(256 * MIB, int(need * 0.05)) >= pf.POD_BASE_BYTES + foot


@pytest.mark.parametrize(
    ("reader", "size", "pages", "expected"),
    [
        ("pdf", 157_000, 30, True),  # a short PDF, inside the sizes the Docling row was measured at
        ("pdf", 30 * MIB, 30, False),  # beyond the largest measured Docling size: an extrapolation
        ("pdf", 157_000, 49, True),
        ("pdf", 5 * MIB, 49, False),  # the pool row was measured on files of 0.2 MiB
        ("docx", 20 * MIB, None, True),
        ("docx", 40 * MIB, None, False),
        ("xlsx", 1 * MIB, None, False),  # a tree-RSS shape table, not a pod measurement
    ],
)
def test_a_price_is_measured_only_inside_the_sizes_it_was_measured_at(reader: str, size: int, pages: int | None, expected: bool) -> None:
    assert pf.TableFootprint().measured(reader, size, pages) is expected
