"""The default ``cpu_local`` engine: OnnxTR (docTR's models on onnxruntime) with a mobile text detector and a Latin
recognizer. Word boxes come straight from the model.

The models are loaded from ``OCR_MODEL_DIR`` after their pinned hashes are checked (``models.py``), once per job,
in a parse worker, and freed with it: no worker keeps a model resident, so the OCR memory stays bounded by the
number of OCR jobs running at once (``limits.OcrLimits.max_concurrent``), about 1 GB each.
"""

from __future__ import annotations

import logging
import time
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from app.modules.ocr.models import (
    ONNXTR_DET,
    ONNXTR_REC,
    ModelUnavailable,
    checked_path,
)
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

ENGINE: Final = "onnxtr"
DET_ARCH: Final = "db_mobilenet_v3_large"
REC_ARCH: Final = "crnn_mobilenet_v3_small"


@cache
def onnxtr_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("onnxtr")
    except Exception:
        return None


def onnxtr_identity(limits: OcrLimits) -> OcrIdentity:
    return OcrIdentity.of(
        "cpu_local", ENGINE, onnxtr_version() or "unknown", det=ONNXTR_DET.sha256[:12], rec=ONNXTR_REC.sha256[:12],
    )


def _predictor(model_dir: str | None, threads: int) -> Any:  # noqa: ANN401 - onnxtr's OCRPredictor
    try:
        import onnxruntime as ort
        from onnxtr.models import (
            EngineConfig,
            crnn_mobilenet_v3_small,
            db_mobilenet_v3_large,
            ocr_predictor,
        )
    except ImportError as exc:
        raise OcrBackendError("OnnxTR is not installed") from exc
    directory = Path(model_dir) if model_dir else None
    try:
        det_path, rec_path = checked_path(ONNXTR_DET, directory), checked_path(ONNXTR_REC, directory)
    except ModelUnavailable as exc:
        raise OcrBackendError("the OnnxTR models are not installed or do not match their pinned hashes") from exc
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, threads)
    options.inter_op_num_threads = 1
    config = EngineConfig(session_options=options)
    return ocr_predictor(
        det_arch=db_mobilenet_v3_large(str(det_path), engine_cfg=config),
        reco_arch=crnn_mobilenet_v3_small(str(rec_path), engine_cfg=config),
        assume_straight_pages=True,
    )


def page_from_document(page: Any, page_number: int) -> OcrPage:  # noqa: ANN401 - onnxtr's Page
    """One OnnxTR page (blocks of lines of words, geometry relative to the page, top-left) as an ``OcrPage``."""
    lines = []
    for block in page.blocks:
        for line in block.lines:
            words = tuple(
                OcrWord(w.value, normalized_box(w.geometry[0][0], w.geometry[0][1], w.geometry[1][0], w.geometry[1][1]),
                        float(w.confidence))
                for w in line.words if w.value.strip()
            )
            if words:
                (x0, y0), (x1, y1) = line.geometry
                lines.append(OcrLine(words, normalized_box(x0, y0, x1, y1)))
    return OcrPage(page_number, tuple(lines))


def onnxtr_pages(
    pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float, model_dir: str | None = None
) -> OcrResult:
    """Read ``page_numbers`` (1-based) of ``pdf`` with OnnxTR. Module level: it runs in a parse worker.

    Raises ``OcrBackendError`` when OnnxTR or its pinned models are not installed; the chain then falls back.
    """
    import numpy as np

    started = time.monotonic()
    pages, failed, lost, late = [], [], [], []
    refused: list[tuple[int, str]] = []
    # The page images and the model live in this worker. Past OCR_MEMORY_MB of resident memory the job stops between
    # pages and names the rest ``memory_limit``; never an address-space limit, which the engine's per-CPU thread
    # reservations exhaust long before its memory (``resident_budget``).
    over_budget = resident_budget(limits.memory_bytes)
    try:
        predictor = _predictor(model_dir, limits.jobs)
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
                    document = predictor([np.asarray(image)])
                except Exception as exc:
                    if is_memory_failure(exc):
                        lost.append(number)
                    else:
                        log_failure(logger, "ocr.page_failed", exc, include_error_text=False, ocr_engine="onnxtr")
                        failed.append(number)
                    continue
                pages.append(page_from_document(document.pages[0], number))
    except MemoryError:
        pass
    done = {p.page_number for p in pages} | set(failed) | set(lost) | set(late) | {n for n, _ in refused}
    lost.extend(n for n in page_numbers if n not in done)
    failed.extend(lost + late + [n for n, _ in refused])
    # A page the job's memory budget stopped says so, rather than "not read".
    return OcrResult(onnxtr_identity(limits), tuple(pages), tuple(sorted(failed)),
        tuple(sorted([(n, MEMORY_LIMIT) for n in lost] + [(n, TIMED_OUT) for n in late] + refused)),
    )
