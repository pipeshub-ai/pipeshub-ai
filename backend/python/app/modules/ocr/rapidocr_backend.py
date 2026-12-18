"""The ``cpu_local`` engine for pages that are not in a Latin script: RapidOCR with PP-OCRv6 small (Apache-2.0).

Its detector and recognizer ship inside the hash-locked ``rapidocr`` wheel and are loaded by path, so nothing is
downloaded. One recognizer covers Chinese, Japanese, English and about fifty Latin languages. Lines come with word
boxes (``return_word_box``); a line without them gets its words spread along its box. Loaded once per job in a
parse worker, like OnnxTR.
"""

from __future__ import annotations

import logging
import time
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from app.modules.ocr.models import RAPIDOCR_BUNDLED
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.render import RenderRefused, page_images
from app.modules.ocr.result import (
    MEMORY_LIMIT,
    TIMED_OUT,
    OcrIdentity,
    OcrLine,
    OcrPage,
    OcrResult,
    OcrWord,
    normalized_box,
)
from app.utils.error_class import log_failure
from app.utils.process_hardening import is_memory_failure, resident_budget

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.ocr.limits import OcrLimits

logger = logging.getLogger(__name__)

ENGINE: Final = "rapidocr"
DET_FILE, REC_FILE = RAPIDOCR_BUNDLED


@cache
def rapidocr_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("rapidocr")
    except Exception:
        return None


def rapidocr_identity() -> OcrIdentity:
    return OcrIdentity.of("cpu_local", ENGINE, rapidocr_version() or "unknown", det=DET_FILE, rec=REC_FILE)


def _engine(threads: int) -> Any:  # noqa: ANN401 - rapidocr.RapidOCR
    try:
        import rapidocr
        from rapidocr import ModelType, OCRVersion, RapidOCR
    except ImportError as exc:
        raise OcrBackendError("RapidOCR is not installed") from exc
    bundled = Path(rapidocr.__file__).with_name("models")
    det, rec = bundled / DET_FILE, bundled / REC_FILE
    if not det.is_file() or not rec.is_file():
        raise OcrBackendError("RapidOCR's bundled PP-OCRv6 small models are missing")
    return RapidOCR(params={
        "Global.use_cls": False,
        "Global.return_word_box": True,
        "Global.log_level": "error",
        "Det.model_type": ModelType.SMALL, "Rec.model_type": ModelType.SMALL,
        "Det.ocr_version": OCRVersion.PPOCRV6, "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_path": str(det), "Rec.model_path": str(rec),
        "EngineConfig.onnxruntime.intra_op_num_threads": max(1, threads),
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })


def _box(quad: Any, width: int, height: int) -> tuple[float, float, float, float]:  # noqa: ANN401 - a 4x2 array
    xs = [float(p[0]) for p in quad]
    ys = [float(p[1]) for p in quad]
    return normalized_box(min(xs) / width, min(ys) / height, max(xs) / width, max(ys) / height)


def _spread(text: str, box: tuple[float, float, float, float], confidence: float | None) -> list[OcrWord]:
    tokens = text.split()
    total = sum(len(t) + 1 for t in tokens) - 1
    words, cursor = [], 0
    for token in tokens:
        a = box[0] + (box[2] - box[0]) * cursor / max(1, total)
        b = box[0] + (box[2] - box[0]) * (cursor + len(token)) / max(1, total)
        words.append(OcrWord(token, normalized_box(a, box[1], b, box[3]), confidence))
        cursor += len(token) + 1
    return words


def page_from_output(output: Any, page_number: int, width: int, height: int) -> OcrPage:  # noqa: ANN401
    """RapidOCR's output for one page image as an ``OcrPage``."""
    lines = []
    for i, text in enumerate(output.txts or ()):
        box = _box(output.boxes[i], width, height)
        score = float(output.scores[i]) if output.scores is not None else None
        found = output.word_results[i] if output.word_results and i < len(output.word_results) else None
        words = [OcrWord(w, _box(q, width, height), float(s)) for w, s, q in found if w.strip()] if found else []
        words = words or _spread(text, box, score)
        if words:
            lines.append(OcrLine(tuple(words), box))
    return OcrPage(page_number, tuple(lines))


def rapidocr_pages(pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float) -> OcrResult:
    """Read ``page_numbers`` (1-based) of ``pdf`` with RapidOCR. Module level: it runs in a parse worker."""
    import numpy as np

    started = time.monotonic()
    pages, failed, lost, late = [], [], [], []
    refused: list[tuple[int, str]] = []
    # The page images and the model live in this worker. Past OCR_MEMORY_MB of resident memory the job stops between
    # pages and names the rest ``memory_limit``; never an address-space limit, which the engine's per-CPU thread
    # reservations exhaust long before its memory (``resident_budget``).
    over_budget = resident_budget(limits.memory_bytes)
    try:
        engine = _engine(limits.jobs)
        from app.modules.ocr.pipeline import engine_in_memory

        # In memory for this job (built now or kept): its document owes nothing for it until the block ends, which is
        # while the model is still held, before it is freed.
        with engine_in_memory():
            renders = page_images(pdf, page_numbers, limits, deadline_s)
            # The budget is checked before the next page is rendered: past it, none is, and the rest are named below.
            while not over_budget() and (item := next(renders, None)) is not None:
                number, image, _dpi = item
                if isinstance(image, RenderRefused):
                    refused.append((number, image.reason))
                    continue
                if image is None:  # a page the document does not have: unread, not timed out
                    failed.append(number)
                    continue
                if time.monotonic() - started > deadline_s:
                    late.append(number)  # read past the job's deadline (the renderer refuses later pages as timed_out)
                    continue
                try:
                    output = engine(np.asarray(image), return_word_box=True)
                except Exception as exc:
                    if is_memory_failure(exc):
                        lost.append(number)
                    else:
                        log_failure(logger, "ocr.page_failed", exc, include_error_text=False, ocr_engine="rapidocr")
                        failed.append(number)
                    continue
                pages.append(page_from_output(output, number, *image.size))
    except MemoryError:
        pass
    done = {p.page_number for p in pages} | set(failed) | set(lost) | set(late) | {n for n, _ in refused}
    lost.extend(n for n in page_numbers if n not in done)
    failed.extend(lost + late + [n for n, _ in refused])
    # A page the job's memory budget stopped says so, rather than "not read".
    return OcrResult(rapidocr_identity(), tuple(pages), tuple(sorted(failed)),
        tuple(sorted([(n, MEMORY_LIMIT) for n in lost] + [(n, TIMED_OUT) for n in late] + refused)),
    )
