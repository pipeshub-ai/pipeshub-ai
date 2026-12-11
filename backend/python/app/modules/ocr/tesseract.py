"""The ``cpu_local`` backend: Tesseract on pages rendered by pdfium, in a parse worker.

Each page is rendered at up to 300 DPI (capped by ``max_ocr_mpixels``) and read with ``tesseract ... tsv`` in a
process of its own with a time-out and an address-space limit. A page that times out is listed in ``failed_pages``
and the others are kept. Nothing here needs Ghostscript.

``devanagari_pages`` is the CPU chain's Hindi reader: the same, with the pinned Hindi model and English
(``hin+eng``), so a bilingual line reads whole.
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
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, Final, NamedTuple

from app.modules.ocr.limits import OcrLimits, with_memory_limit
from app.modules.ocr.models import tesseract_env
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
# Hindi first: Tesseract takes the first language as the page's; English so the English words of a line read too.
HINDI_LANGUAGES: Final = "hin+eng"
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
            env=tesseract_env(),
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


def _hindi_problem() -> str | None:
    """Why Tesseract cannot read Hindi here, or None. Only a model found is kept: a probe that failed (``tesseract
    --list-langs`` timing out once) is tried again by the next job."""
    if _hindi_found:
        return None
    from app.modules.ocr.models import hindi_problem

    problem = hindi_problem()
    if problem is None:
        _hindi_found.append(True)
    return problem


_hindi_found: list[bool] = []


def devanagari_pages(pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float) -> OcrResult:
    """Read ``page_numbers`` of ``pdf`` with Tesseract in Hindi and English. Module level: it runs in a parse worker.

    Raises ``OcrBackendError`` when Tesseract or its pinned Hindi model is not installed."""
    if tesseract_version() is not None and (problem := _hindi_problem()):
        raise OcrBackendError(problem)
    return tesseract_pages(pdf, page_numbers, replace(limits, languages=HINDI_LANGUAGES), deadline_s)


# Which unsure pages get the Hindi read is decided by Tesseract itself, never by the letters of OnnxTR's misreads:
# up to CHECK_LINES of a page's unsure lines (the largest) are cropped, scaled to CHECK_LINE_PX high and cut to
# CHECK_WIDTH_PX, stacked with the other pages' into one image per CHECK_BATCH_PAGES pages (about 3 Mpx at most) and
# read by one Tesseract run with the Hindi model alone (a third of the time of Hindi and English). A page is sent when its crops hold CHECK_MIN_LETTERS Devanagari
# letters read at CHECK_CONFIDENCE or more. Measured on 615 scans: OnnxTR was unsure of 197 of 508 Latin and CJK pages
# (degraded, f-rich, illegible), whose crops read 0 such letters, and of all 68 Hindi and bilingual pages, whose crops
# read at least 3 (a one-word page) and mostly over 10.
CHECK_LINES: Final = 3
CHECK_BATCH_PAGES: Final = 16
CHECK_LINE_PX: Final = 36
CHECK_MIN_LINE_PX: Final = 16
CHECK_WIDTH_PX: Final = 720
CHECK_LANGUAGES: Final = "hin"
CHECK_CONFIDENCE: Final = 80.0
CHECK_MIN_LETTERS: Final = 3


def _devanagari_letters(text: str) -> int:
    return sum(c.isalpha() and "\u0900" <= c <= "\u097f" for c in text)


def pages_with_devanagari(tsv: str, spans: Sequence[tuple[int, int, int]]) -> list[int]:
    """The pages whose crops hold Devanagari in Tesseract's TSV of the stacked crops. ``spans``: each crop's top and
    bottom row in the image and its page."""
    devanagari: dict[int, int] = {}
    for row in tsv.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < _TSV_COLUMNS or cells[0] != _WORD_LEVEL or not cells[11].strip():
            continue
        middle = int(cells[7]) + int(cells[9]) / 2
        page = next((number for top, bottom, number in spans if top <= middle <= bottom), None)
        if page is None:
            continue
        if float(cells[10]) >= CHECK_CONFIDENCE:
            devanagari[page] = devanagari.get(page, 0) + _devanagari_letters(cells[11])
    return sorted(page for page, found in devanagari.items() if found >= CHECK_MIN_LETTERS)


class _TooLarge(Exception):
    """The crop cannot be rendered under the page pixel cap with its line still readable."""


def _line_crop(page: object, box: tuple[float, float, float, float], max_mpixels: float) -> object:
    """``box`` (normalized, top-left origin) of ``page`` rendered so the line is about ``CHECK_LINE_PX`` high, within
    ``max_mpixels`` (the cap pre-flight puts on a page). Raises ``_TooLarge`` when the cap would leave the line under
    ``CHECK_MIN_LINE_PX``: a huge rotated page is never rendered whole for one line."""
    width, height = page.get_size()  # type: ignore[attr-defined]
    x0, y0, x1, y1 = box
    line_pt = max(1.0, (y1 - y0) * height)
    scale = min(CHECK_LINE_PX / line_pt, MAX_DPI / 72.0)
    pad = 0.2 * line_pt
    rotated = bool(page.get_rotation())  # type: ignore[attr-defined]
    # A rotated page is rendered whole (margins are in the unrotated page's units); otherwise only the box is.
    area_pt = width * height if rotated else max(1.0, (x1 - x0) * width + 2 * pad) * (line_pt + 2 * pad)
    scale = min(scale, math.sqrt(max_mpixels * 1_000_000 / max(area_pt, 1.0)))
    if line_pt * scale < CHECK_MIN_LINE_PX:
        raise _TooLarge
    if rotated:
        image = page.render(scale=scale, grayscale=True).to_pil()  # type: ignore[attr-defined]
        return image.crop((
            max(0, int((x0 * width - pad) * scale)), max(0, int((y0 * height - pad) * scale)),
            int((x1 * width + pad) * scale), int((y1 * height + pad) * scale),
        ))
    crop = (max(0.0, x0 * width - pad), max(0.0, (1 - y1) * height - pad),
            max(0.0, (1 - x1) * width - pad), max(0.0, y0 * height - pad))
    return page.render(scale=scale, crop=crop, grayscale=True).to_pil()  # type: ignore[attr-defined]


class DevanagariCheck(NamedTuple):
    """What ``devanagari_found`` saw: the pages to send to the Hindi read, and those among them sent unchecked
    (``reason``: ``timeout``, ``tesseract_failed``, ``deadline`` or ``page_too_large``)."""

    found: list[int]
    unchecked: list[int]
    reason: str | None


def devanagari_found(
    pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float,
    lines: dict[int, list[tuple[float, float, float, float]]],
) -> DevanagariCheck:
    """The pages of ``page_numbers`` whose ``lines`` (normalized boxes, the largest unsure lines) Tesseract reads as
    Devanagari (see ``CHECK_LINES``), ``CHECK_BATCH_PAGES`` pages per Tesseract run so the image stays small on a long
    scan. Module level: it runs in a parse worker. Pages the check cannot read (a time-out, Tesseract failing, the
    deadline) are found too, and listed as unchecked: the Hindi read then decides, so no Hindi page is left unread.

    Raises ``OcrBackendError`` when Tesseract or its pinned Hindi model is not installed."""
    import pypdfium2

    if tesseract_version() is None:
        raise OcrBackendError("Tesseract is not installed")
    if problem := _hindi_problem():
        raise OcrBackendError(problem)
    started = time.monotonic()
    try:
        with PDFIUM_LOCK:
            document = pypdfium2.PdfDocument(pdf)
            total = len(document)
    except Exception as exc:
        raise OcrBackendError("pdfium could not open the PDF for OCR") from exc
    numbers = [n for n in page_numbers if 1 <= n <= total and lines.get(n)]
    found: list[int] = []
    unchecked: list[int] = []
    reason: str | None = None
    try:
        for at in range(0, len(numbers), CHECK_BATCH_PAGES):
            batch = numbers[at:at + CHECK_BATCH_PAGES]
            left = deadline_s - (time.monotonic() - started)
            result = _check_batch(document, batch, lines, limits, started + deadline_s) if left > 0 else "deadline"
            if isinstance(result, str):
                unchecked += batch
                reason = reason or result
            else:
                found += result[0]
                if result[1]:
                    unchecked += result[1]
                    reason = reason or "page_too_large"
    finally:
        with PDFIUM_LOCK:
            document.close()
    return DevanagariCheck(sorted({*found, *unchecked}), unchecked, reason)


def _check_batch(
    document: object, numbers: Sequence[int], lines: dict[int, list[tuple[float, float, float, float]]],
    limits: OcrLimits, ends_at: float,
) -> tuple[list[int], list[int]] | str:
    """The pages of ``numbers`` whose crops hold Devanagari, from one Tesseract run, and the pages too large to crop
    (``_TooLarge``); or why the run gave nothing (``deadline`` when the crops took the time left, ``ends_at`` on the
    monotonic clock: no page is cropped and Tesseract is not started past it)."""
    from PIL import Image

    crops: list[tuple[int, Image.Image]] = []
    too_large: list[int] = []
    for number in numbers:
        if time.monotonic() >= ends_at:
            return "deadline"
        # pdfium is not thread safe: each page is cropped under the process-wide lock, and Tesseract runs without it.
        with PDFIUM_LOCK:
            if time.monotonic() >= ends_at:  # the lock was held by another job until past the deadline
                return "deadline"
            page = document[number - 1]  # type: ignore[index]
            try:
                page_crops = [_line_crop(page, box, limits.max_ocr_mpixels) for box in lines[number][:CHECK_LINES]]
            except _TooLarge:
                too_large.append(number)
                continue
            finally:
                page.close()
        crops += [(number, c.crop((0, 0, min(c.width, CHECK_WIDTH_PX), c.height))) for c in page_crops]
    if not crops:
        return [], too_large
    if time.monotonic() >= ends_at:
        return "deadline"
    gap = CHECK_LINE_PX // 2
    sheet = Image.new("L", (max(c.width for _, c in crops) + 2 * gap, sum(c.height + gap for _, c in crops) + gap), 255)
    spans: list[tuple[int, int, int]] = []
    top = gap
    for number, crop in crops:
        sheet.paste(crop, (gap, top))
        spans.append((top, top + crop.height, number))
        top += crop.height + gap
    with tempfile.TemporaryDirectory(prefix="ocr-") as workdir:
        png = os.path.join(workdir, "lines.png")
        try:
            sheet.save(png, format="PNG", dpi=(300, 300))
        except OSError:
            return "tesseract_failed"  # a full disk: the pages go on unchecked, OnnxTR's read is kept
        command = with_memory_limit(
            [TESSERACT, png, "stdout", "-l", CHECK_LANGUAGES, "--psm", "6", "tsv"], limits.memory_bytes
        )
        try:
            done = subprocess.run(
                command, capture_output=True, text=True,
                timeout=max(1.0, min(limits.page_timeout_s, ends_at - time.monotonic())),
                check=False, env=tesseract_env(),
            )
        except subprocess.TimeoutExpired:
            return "timeout"
    if done.returncode != 0 or not done.stdout.startswith("level\tpage_num"):
        return "tesseract_failed"  # an exit 0 with something other than a TSV is a failure too, never "no Devanagari"
    return pages_with_devanagari(done.stdout, spans), too_large


def devanagari_identity(limits: OcrLimits) -> OcrIdentity:
    return tesseract_identity(tesseract_version() or "unknown", replace(limits, languages=HINDI_LANGUAGES))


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
