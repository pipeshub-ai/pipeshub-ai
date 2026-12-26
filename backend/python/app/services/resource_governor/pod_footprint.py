"""What one parse adds to a parse pod's working set, above what the pod already holds, per reader.

Every figure is the governor probe's unit (``memory.current`` minus all page cache) and is pinned to the "Parse pod"
table of ``docs/parse-memory-estimate.md`` by ``test_pod_footprint.py``. A reader without a measured row has no
footprint (``None``): the guard does not refuse it and only counts it as running.

A PDF is priced by the route it takes. The parser that will run says which (``SmartPDFParser.pdf_route``: an explicit
Docling provider sends every text PDF to Docling, ``ENABLE_PDFPLUMBER_PROCESSOR`` sends every one to PdfPlumber); without
it, up to ``docling_max_pages()`` pages (or an unknown count) the Docling service, over the page limit the PdfPlumber parse
pool. Docling is the lightest path and the only one such a PDF takes unless Docling
cannot serve it; that fallback is priced when it starts, by ``fallback_pdf_bytes`` (docs/parse-memory-estimate.md, "Parse
pod").
"""
from __future__ import annotations

from typing import Final

from app.config.file_types import Route
from app.services.resource_governor import shape_estimate

MIB: Final = 2**20

PDF_ROUTE_DOCLING: Final = "docling"
PDF_ROUTE_POOL: Final = "pool"


def default_pdf_route(size_bytes: int, pages: int | None) -> str:
    """The route of a text PDF when the default parser may hand it to PdfPlumber: over Docling's limits, the pool."""
    from app.services.docling.client import docling_takes

    return PDF_ROUTE_DOCLING if docling_takes(size_bytes, pages) else PDF_ROUTE_POOL

# The Docling service's growth over its loaded-models reading for one conversion: an intercept and a slope per MiB of
# file (every page batch carries the whole file). Measured at +265 and +427 MiB for a 42 KB and a 4.6 MiB PDF; the
# slope is the upper bound of the image-heavy measurements (+610, +645, +755 MiB at 8.5, 15.2 and 22.9 MiB).
DOCLING_PDF_BASE_MIB: Final = 540.0
DOCLING_PDF_SLOPE: Final = 10.0
# The PdfPlumber parse pool's growth for one PDF in a parse pod (the worker, alive 60 s after its job): +794 MiB
# in-parse with a 166 KB text PDF of 49 pages (+774 to +858 after the parse, one worker reused); the slope is the PDF row
# of docs/parse-memory-estimate.md. One in-parse reading: the row rests on two small files.
LAYOUT_PDF_BASE_MIB: Final = 870.0  # at or above every measured growth (+794 in-parse, +832 and +858 after the parse)
LAYOUT_PDF_SLOPE: Final = 6.324
# The PdfPlumber fallback after Docling failed on a short PDF, as it really runs: Docling keeps what it grew (it is not
# released before the fallback starts: the reading stayed 313 MiB above idle), and the pool parse then grew the pod by
# +936 MiB over that reading for a 42 KB 30-page PDF (one run, 2560 MiB container). Asked of the guard when the fallback starts.
FALLBACK_PDF_BASE_MIB: Final = 940.0
# The highest probe reading seen during any measured parse: a pair of pool parses, one after the other in the pool's single
# worker, in a 3 GiB container with the guard not in front (oom_kill 0; the corpus ran once, arm64).
MEASURED_PEAK_MAX_BYTES: Final = 2618 * 2**20
# What Docling's models hold. Added to the pod's reading while the Docling service is down or has not loaded them.
DOCLING_MODEL_BYTES: Final = 1024 * MIB
# The lowest reading a freshly started parse pod showed with the models loaded was 1118 MiB. NeverFits is decided
# against this, never against a sample taken after residue.
POD_BASE_BYTES: Final = 1024 * MIB
# The highest reading seen with no parse running (after a Docling parse and a DOCX); the NeverFits floor never uses it.
SETTLED_MAX_BYTES: Final = 1589 * MIB

# The largest file size each row was measured at (MiB). Above it the one price is an extrapolation (``measured`` is False);
# XLSX has no pod measurement at all.
MEASURED_MAX_MIB: Final = {"docling": 22.9, "pool": 0.2, "office": 30.0}

# A recycled DOCX or PPTX conversion worker imports the application and docling: the pod grew by 440 to 456 MiB with a 48 KB DOCX.
RECYCLED_OFFICE_MIN_BYTES: Final = 460 * MIB

_ROWS: Final = frozenset({Route.DOCX.value, Route.PPTX.value, Route.XLSX.value})


def prices_recycled_worker(reader: str | None) -> bool:
    """Whether this reader's price includes the recycled conversion worker (``RECYCLED_OFFICE_MIN_BYTES``). Other kinds
    the worker converts (DOC, ODT, RTF, PPT, the OOXML packages) hold no ticket, so the worker asks the guard as it starts."""
    return shape_estimate.table_reader(reader) in (Route.DOCX.value, Route.PPTX.value)


def docling_pdf_bytes(size_bytes: int) -> int:
    return int((DOCLING_PDF_BASE_MIB + DOCLING_PDF_SLOPE * max(0, size_bytes) / MIB) * MIB)


def fallback_pdf_bytes(size_bytes: int) -> int:
    return int((FALLBACK_PDF_BASE_MIB + LAYOUT_PDF_SLOPE * max(0, size_bytes) / MIB) * MIB)


def layout_pdf_bytes(size_bytes: int) -> int:
    return int((LAYOUT_PDF_BASE_MIB + LAYOUT_PDF_SLOPE * max(0, size_bytes) / MIB) * MIB)


class TableFootprint:
    """The one footprint table, as the guard's ``Footprint``."""

    def peak_bytes(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> int | None:
        key = shape_estimate.table_reader(reader)
        if key == Route.PDF.value:
            if (pdf_route or default_pdf_route(size_bytes, pages)) == PDF_ROUTE_DOCLING:
                return docling_pdf_bytes(size_bytes)
            return layout_pdf_bytes(size_bytes)
        if key in _ROWS:
            est = shape_estimate.estimate(key, max(0, size_bytes))
            if est is None:
                return None
            if key in (Route.DOCX.value, Route.PPTX.value):
                return max(est.tree_bytes, RECYCLED_OFFICE_MIN_BYTES)
            return est.tree_bytes
        return None

    def measured(self, reader: str | None, size_bytes: int, pages: int | None, pdf_route: str | None = None) -> bool:
        """Whether this file's price rests on a measurement: its row was measured at this size or larger, and is a pod
        measurement (not the XLSX tree-RSS shape table). A price beyond that is an extrapolation: it protects a pod that
        runs other parses, but never fails a file for good and never holds one back on a pod that runs nothing."""
        key = shape_estimate.table_reader(reader)
        if key == Route.PDF.value:
            route = pdf_route or default_pdf_route(size_bytes, pages)
            return size_bytes <= MEASURED_MAX_MIB[route] * MIB
        if key in (Route.DOCX.value, Route.PPTX.value):
            return size_bytes <= MEASURED_MAX_MIB["office"] * MIB
        return False


def headroom_bytes(limit_bytes: int, fraction: float, floor_bytes: int) -> int:
    return max(floor_bytes, int(limit_bytes * fraction))


def min_limit_bytes(footprint_bytes: int, fraction: float, floor_bytes: int, base_bytes: int = POD_BASE_BYTES) -> int:
    """The smallest limit whose headroom still leaves ``base + footprint``: what NeverFits names."""
    need = base_bytes + footprint_bytes
    return max(need + floor_bytes, int(need / (1.0 - fraction)) + 1)


def documented_minimum_limit_bytes(fraction: float = 0.05, floor_bytes: int = 256 * MIB) -> int:
    """The limit one parse in flight needs, from what was measured: the highest probe reading seen during any parse (the
    pool worker and a Docling parse together) plus the headroom, rounded up to a whole GiB."""
    need = MEASURED_PEAK_MAX_BYTES
    limit = max(need + floor_bytes, int(need / (1.0 - fraction)) + 1)
    gib = 2**30
    return -(-limit // gib) * gib
