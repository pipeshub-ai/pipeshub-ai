"""The ``cpu_local`` backend: Tesseract on pages rendered by pdfium, in a parse worker.

Each page is rendered at up to 300 DPI (capped by ``max_ocr_mpixels``) and read with ``tesseract ... tsv`` in a
process of its own with a time-out and an address-space limit. A page that times out is listed in ``failed_pages``
and the others are kept. Nothing here needs Ghostscript.
"""

from __future__ import annotations

import io
import math
import os
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from functools import cache
from typing import TYPE_CHECKING, Final

from app.modules.ocr.limits import OcrLimits, with_memory_limit
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.result import (
    OcrIdentity,
    OcrPage,
    OcrResult,
    OcrWord,
    line_of,
    normalized_box,
)
from app.modules.parsers.pdf.pdfium_lock import PDFIUM_LOCK

if TYPE_CHECKING:
    from collections.abc import Sequence

TESSERACT: Final = "tesseract"
RENDER_DPI: Final = 300
MIN_DPI: Final = 150
MAX_DPI: Final = 400
_TSV_COLUMNS: Final = 12
_WORD_LEVEL: Final = "5"


@cache
def tesseract_version() -> str | None:
    """Tesseract's version, or None when it is not installed."""
    path = shutil.which(TESSERACT)
    if path is None:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    first = (out.stdout or out.stderr).splitlines()[:1]
    return first[0].split()[-1] if first else None


def render_scale(width_pt: float, height_pt: float, max_mpixels: float, image_dpi: float | None = None) -> float:
    """pdfium's scale for a page: the resolution of its largest picture (a scan is read at the resolution it was
    scanned at; resampling it costs Tesseract words), else 300 DPI. Within 150..400 DPI, and lower when the raster
    would pass ``max_mpixels``."""
    dpi = RENDER_DPI if image_dpi is None else min(MAX_DPI, max(MIN_DPI, image_dpi))
    area = max(width_pt, 1.0) * max(height_pt, 1.0)
    cap = math.sqrt(max_mpixels * 1_000_000 / area)
    return min(dpi / 72.0, cap)


def image_dpi(page: object) -> float | None:
    """The resolution of the page's largest picture, from its pixel size over its drawn size; None without one."""
    import pypdfium2.raw as pdfium_c

    best: tuple[int, float] | None = None
    for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=4):  # type: ignore[attr-defined]
        width_px, height_px = obj.get_px_size()
        left, _, right, _ = obj.get_bounds()
        if right - left <= 0 or width_px <= 0:
            continue
        pixels = int(width_px) * int(height_px)
        if best is None or pixels > best[0]:
            best = (pixels, width_px / (right - left) * 72.0)
    return best[1] if best else None


def parse_tsv(tsv: str, page_number: int, width: int, height: int, language: str) -> OcrPage:
    """Tesseract's TSV for one page image of ``width`` x ``height`` pixels as an ``OcrPage``."""
    lines: dict[tuple[str, str, str], list[OcrWord]] = {}
    for row in tsv.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < _TSV_COLUMNS or cells[0] != _WORD_LEVEL:
            continue
        text = cells[11].strip()
        if not text:
            continue
        left, top, w, h = (int(c) for c in cells[6:10])
        conf = float(cells[10])
        word = OcrWord(
            text,
            normalized_box(left / width, top / height, (left + w) / width, (top + h) / height),
            None if conf < 0 else conf / 100.0,
            language,
        )
        lines.setdefault((cells[2], cells[3], cells[4]), []).append(word)
    return OcrPage(page_number, tuple(line_of(words, language) for words in lines.values()), "native", language)


def _read_page(png: str, page_number: int, size: tuple[int, int], limits: OcrLimits) -> OcrPage | None:
    command = with_memory_limit(
        [TESSERACT, png, "stdout", "-l", limits.languages, "--psm", "3", "tsv"], limits.memory_bytes
    )
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=limits.page_timeout_s, check=False,
            env={"PATH": os.environ.get("PATH", ""), "OMP_THREAD_LIMIT": "1", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    primary = limits.languages.split("+")[0]
    return parse_tsv(done.stdout, page_number, size[0], size[1], primary)


def tesseract_pages(pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float) -> OcrResult:
    """Read ``page_numbers`` (1-based) of ``pdf`` with Tesseract. Module level: it runs in a parse worker.

    Raises ``OcrBackendError`` when Tesseract is not installed or pdfium cannot open the file.
    """
    import pypdfium2

    version = tesseract_version()
    if version is None:
        raise OcrBackendError("Tesseract is not installed")
    identity = tesseract_identity(version, limits)
    started = time.monotonic()
    try:
        with PDFIUM_LOCK:
            document = pypdfium2.PdfDocument(pdf)
    except Exception as exc:
        raise OcrBackendError("pdfium could not open the PDF for OCR") from exc
    pages: list[OcrPage] = []
    failed: list[int] = []
    pending: list[tuple[int, Future[OcrPage | None]]] = []
    with tempfile.TemporaryDirectory(prefix="ocr-") as workdir, ThreadPoolExecutor(limits.jobs) as pool:
        try:
            for number in page_numbers:
                # pdfium is not thread safe: pages are rendered here, one at a time under the process-wide lock, and
                # only Tesseract runs in the pool.
                with PDFIUM_LOCK:
                    if time.monotonic() - started > deadline_s or not 1 <= number <= len(document):
                        failed.append(number)
                        continue
                    page = document[number - 1]
                    try:
                        width_pt, height_pt = page.get_size()
                        scale = render_scale(width_pt, height_pt, limits.max_ocr_mpixels, image_dpi(page))
                        # One expression: the bitmap is freed (a pdfium call) here, under the lock.
                        pil = page.render(scale=scale, grayscale=True).to_pil()
                    finally:
                        page.close()
                png = os.path.join(workdir, f"{number}.png")
                with io.open(png, "wb") as fh:
                    pil.save(fh, format="PNG", dpi=(round(scale * 72), round(scale * 72)))
                if time.monotonic() - started > deadline_s:  # the render ran past the deadline: never started
                    failed.append(number)
                    continue
                pending.append((number, pool.submit(_read_page, png, number, pil.size, limits)))
                del pil
        except BaseException:
            # The call raises: the pool does not wait on the way out for pages still queued.
            for _, queued in pending:
                queued.cancel()
            raise
        finally:
            with PDFIUM_LOCK:
                document.close()
        for index, (number, future) in enumerate(pending):
            wait([future], timeout=max(0.0, deadline_s - (time.monotonic() - started)))
            if time.monotonic() - started >= deadline_s:
                # Past the document's deadline the pages still queued are not started (they are failed), and the pool
                # does not wait for them on the way out. A page already running ends at its own time-out.
                for _, queued in pending[index:]:
                    queued.cancel()
            if future.cancelled():
                failed.append(number)
                continue
            try:
                result = future.result(timeout=limits.page_timeout_s)
            except Exception:
                result = None
            if result is None:
                failed.append(number)
            else:
                pages.append(result)
    return OcrResult(identity, tuple(sorted(pages, key=lambda p: p.page_number)), tuple(sorted(failed)))


def tesseract_identity(version: str, limits: OcrLimits) -> OcrIdentity:
    return OcrIdentity.of("cpu_local", "tesseract", version, languages=limits.languages, psm=3, dpi="native")


class TesseractProvider:
    """``OcrProvider`` for ``cpu_local``: the work runs on the parse pool, so a stuck page cannot stall the loop."""

    def __init__(self, limits: OcrLimits) -> None:
        self._limits = limits

    @property
    def identity(self) -> OcrIdentity:
        return tesseract_identity(tesseract_version() or "unknown", self._limits)

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        from app.modules.parsers import parse_pool
        from app.services.resource_governor.kinds import ParseKind

        return await parse_pool.submit(
            tesseract_pages, pdf, list(page_numbers), self._limits, timeout_s,
            label="ocr-tesseract", size=len(pdf), timeout=timeout_s + self._limits.page_timeout_s + 30.0,
            kind=ParseKind.RENDER,
        )
