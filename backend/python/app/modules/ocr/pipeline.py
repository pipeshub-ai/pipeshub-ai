"""One document through the generic OCR route: detect, check the caps, read, write the layer.

The answer is always a PDF to parse: the derived one with a text layer, or the original when nothing needed OCR
or a cap stopped it. A cap never fails the record; it is reported in ``OcrOutcome`` (``skipped`` or ``partial``,
with a reason per page). An engine that could not run raises ``OcrBackendError`` (retried), and a model that is
not local raises ``OcrModelNotLocalError`` (terminal) before anything is sent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from app.modules.ocr.detector import NEEDS_OCR, PageVerdict, classify_pages
from app.modules.ocr.preflight import Preflight, preflight
from app.modules.ocr.text_layer import TextLayerError, passes_for, write_text_layer

if TYPE_CHECKING:
    import logging

    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.provider import OcrProvider
    from app.modules.ocr.result import OcrIdentity

Status = Literal["not_needed", "done", "partial", "skipped"]


@dataclass(frozen=True)
class OcrOutcome:
    status: Status
    # The bytes to parse: the derived PDF when a layer was written, else the original.
    content: bytes
    identity: OcrIdentity | None = None
    pages_read: tuple[int, ...] = ()
    # 1-based page -> why it was not read ("page_cap", "image_too_large", "not_read", "timed_out", "failed", ...).
    skipped: dict[int, str] = field(default_factory=dict)
    verdicts: tuple[PageVerdict, ...] = ()

    @property
    def layered(self) -> bool:
        return self.status in ("done", "partial")


async def _in_worker(fn: object, *args: object, label: str, size: int) -> object:
    from app.modules.parsers import parse_pool
    from app.services.resource_governor.kinds import ParseKind

    return await parse_pool.submit(fn, *args, label=label, size=size, kind=ParseKind.INSPECT)  # type: ignore[arg-type]


async def classify(pdf: bytes) -> list[PageVerdict]:
    return await _in_worker(classify_pages, pdf, label="ocr-detect", size=len(pdf))  # type: ignore[return-value]


async def add_text_layer(
    pdf: bytes,
    provider: OcrProvider,
    limits: OcrLimits,
    logger: logging.Logger,
    *,
    verdicts: list[PageVerdict] | None = None,
) -> OcrOutcome:
    """``pdf`` with a text layer on the pages that need one, read by ``provider`` within ``limits``."""
    verdicts = verdicts if verdicts is not None else await classify(pdf)
    need = [v.page_number for v in verdicts if v.kind in NEEDS_OCR]
    if not need:
        return OcrOutcome("not_needed", pdf, verdicts=tuple(verdicts))
    checked: Preflight = await _in_worker(  # type: ignore[assignment]
        preflight, pdf, limits.max_pages, limits.max_page_mpixels, need, label="ocr-preflight", size=len(pdf)
    )
    skipped = dict(checked.skipped)
    if not checked.allowed:
        return _logged(logger, OcrOutcome("skipped", pdf, None, (), skipped, tuple(verdicts)))
    deadline = limits.deadline_for(len(checked.allowed))
    result = await provider.recognize(pdf, checked.allowed, timeout_s=deadline)
    for number in result.failed_pages:
        skipped[number] = "not_read"
    readable = {p.page_number for p in result.pages if p.lines}
    passes = passes_for(verdicts, readable)
    if not passes:
        return _logged(logger, OcrOutcome("skipped", pdf, result.identity, (), skipped, tuple(verdicts)))
    try:
        layered = await asyncio.to_thread(write_text_layer, pdf, result, passes, limits, deadline)
    except TextLayerError as exc:
        for number in readable:
            skipped[number] = exc.reason
        return _logged(logger, OcrOutcome("skipped", pdf, result.identity, (), skipped, tuple(verdicts)))
    read = tuple(sorted(n for p in passes for n in p.pages))
    status: Status = "partial" if skipped else "done"
    return _logged(logger, OcrOutcome(status, layered, result.identity, read, skipped, tuple(verdicts)))


def _logged(logger: logging.Logger, outcome: OcrOutcome) -> OcrOutcome:
    reasons: dict[str, int] = {}
    for reason in outcome.skipped.values():
        reasons[reason] = reasons.get(reason, 0) + 1
    logger.info(
        "ocr.text_layer",
        extra={
            "ocr_status": outcome.status,
            "ocr_backend": outcome.identity.backend if outcome.identity else None,
            "ocr_identity": outcome.identity.digest if outcome.identity else None,
            "pages_read": len(outcome.pages_read),
            "pages_skipped": len(outcome.skipped),
            "skip_reasons": ",".join(f"{k}:{v}" for k, v in sorted(reasons.items())),
        },
    )
    return outcome
