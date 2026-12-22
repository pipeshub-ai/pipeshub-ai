"""The ``cpu_local`` backend: Tesseract on pages rendered by pdfium, in a parse worker.

Each page is rendered at up to 300 DPI (capped by ``max_ocr_mpixels``) and read with ``tesseract ... tsv`` in a
process of its own with a time-out and an address-space limit. A page that times out is listed in ``failed_pages``
and the others are kept. Nothing here needs Ghostscript.

``devanagari_pages`` is the CPU chain's Hindi reader: the same, with the pinned Hindi model and English
(``hin+eng``), so a bilingual line reads whole.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING, Final, NamedTuple

from app.modules.ocr.limits import OcrLimits, with_memory_limit
from app.modules.ocr.models import tesseract_env
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.render import (  # noqa: F401 - MAX_DPI, MIN_DPI, RENDER_DPI, image_dpi and render_scale re-exported
    MAX_DPI,
    MIN_DPI,
    RENDER_DPI,
    ContainedPages,
    image_dpi,
    render_scale,
)
from app.modules.ocr.result import (
    OcrIdentity,
    OcrPage,
    OcrResult,
    OcrWord,
    line_of,
    normalized_box,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

TESSERACT: Final = "tesseract"
# Hindi first: Tesseract takes the first language as the page's; English so the English words of a line read too.
HINDI_LANGUAGES: Final = "hin+eng"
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
    from app.modules.ocr.render import RenderRefused, page_images

    version = tesseract_version()
    if version is None:
        raise OcrBackendError("Tesseract is not installed")
    identity = tesseract_identity(version, limits)
    started = time.monotonic()
    pages: list[OcrPage] = []
    failed: list[int] = []
    refused: list[tuple[int, str]] = []
    pending: list[tuple[int, Future[OcrPage | None]]] = []
    with tempfile.TemporaryDirectory(prefix="ocr-") as workdir, ThreadPoolExecutor(limits.jobs) as pool:
        try:
            # Rendered in a process of their own (render.page_images), one at a time; only Tesseract runs in the pool.
            for number, pil, dpi in page_images(pdf, page_numbers, limits, deadline_s, grayscale=True):
                if isinstance(pil, RenderRefused):
                    failed.append(number)
                    refused.append((number, pil.reason))
                    continue
                if pil is None:
                    failed.append(number)
                    continue
                png = os.path.join(workdir, f"{number}.png")
                with io.open(png, "wb") as fh:
                    pil.save(fh, format="PNG", dpi=(dpi, dpi))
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
    return OcrResult(identity, tuple(sorted(pages, key=lambda p: p.page_number)), tuple(sorted(failed)), tuple(refused))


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


class DevanagariCheck(NamedTuple):
    """What ``devanagari_found`` saw: the pages to send to the Hindi read, and those among them sent unchecked
    (``reason``: how many pages for each reason, ``deadline:1,memory_limit:1``; a reason is ``timeout``,
    ``tesseract_failed``, ``deadline``, ``page_too_large``, or why the pdfium process did not crop a page:
    ``image_too_large``, ``memory_limit``, ``timed_out``, ``unreadable_page``)."""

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
    if tesseract_version() is None:
        raise OcrBackendError("Tesseract is not installed")
    if problem := _hindi_problem():
        raise OcrBackendError(problem)
    started = time.monotonic()
    found: list[int] = []
    why: dict[int, str] = {}
    if deadline_s <= 0:  # no time left: every candidate goes on unchecked, and the pdfium process is not started
        late = sorted({n for n in page_numbers if lines.get(n)})
        return DevanagariCheck(late, list(late), f"deadline:{len(late)}" if late else None)
    # The crops are rendered by the pdfium process, held to the memory budget as every page image is.
    with ContainedPages(pdf, "crops", limits) as pages:
        numbers = [n for n in page_numbers if 1 <= n <= pages.page_count and lines.get(n)]
        for at in range(0, len(numbers), CHECK_BATCH_PAGES):
            batch = numbers[at:at + CHECK_BATCH_PAGES]
            left = deadline_s - (time.monotonic() - started)
            refused: list[tuple[int, str]] = []
            result = _check_batch(pages, batch, lines, limits, started + deadline_s, refused) if left > 0 else "deadline"
            why.update(refused)  # a page's own refusal stands when the run fails after it
            if isinstance(result, str):
                why.update({n: result for n in batch if n not in why})
            else:
                found += result
    counts = Counter(why.values())
    reason = ",".join(f"{r}:{counts[r]}" for r in sorted(counts)) or None
    return DevanagariCheck(sorted({*found, *why}), list(why), reason)


def _check_batch(
    pages: ContainedPages, numbers: Sequence[int], lines: dict[int, list[tuple[float, float, float, float]]],
    limits: OcrLimits, ends_at: float, refused: list[tuple[int, str]],
) -> list[int] | str:
    """The pages of ``numbers`` whose crops hold Devanagari, from one Tesseract run, or why the run gave nothing. The
    pages not cropped go into ``refused`` with why (``deadline``, ``page_too_large``, or the render's refusal)."""
    from PIL import Image

    crops: list[tuple[int, Image.Image]] = []
    for number in numbers:
        if time.monotonic() >= ends_at:  # past the deadline: the pages left are sent on unchecked
            refused.extend((n, "deadline") for n in numbers[numbers.index(number):])
            break
        page_crops = pages.crops(number, lines[number][:CHECK_LINES], line_px=CHECK_LINE_PX,
                                 min_line_px=CHECK_MIN_LINE_PX)
        if isinstance(page_crops, str):
            refused.append((number, page_crops))
            continue
        crops += [(number, c.crop((0, 0, min(c.width, CHECK_WIDTH_PX), c.height))) for c in page_crops]
    if not crops:
        return []
    if time.monotonic() >= ends_at:
        return "deadline"  # the crops took the time left: Tesseract is not started past it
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
    return pages_with_devanagari(done.stdout, spans)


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
