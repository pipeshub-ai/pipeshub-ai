"""One document through the generic OCR route: detect, check the caps, read, write the layer.

The answer is always a PDF to parse: the derived one with a text layer, or the original when nothing needed OCR
or a cap stopped it. A cap never fails the record; it is reported in ``OcrOutcome`` (``skipped`` or ``partial``,
with a reason per page). An engine that could not run raises ``OcrBackendError`` (retried), and a model that is
not local raises ``OcrModelNotLocalError`` (terminal) before anything is sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import weakref
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, TypeVar

from app.modules.ocr.detector import NEEDS_OCR, PageVerdict, classify_pages
from app.modules.ocr.preflight import Preflight, preflight
from app.modules.ocr.text_layer import TextLayerError, passes_for, write_text_layer

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncIterator, Callable, Sequence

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
    # 1-based page -> why it was not read, or not read whole ("page_cap", "image_too_large", "not_read", "unsupported_script",
    # "low_confidence", "timed_out", "failed", ...).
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
    # The layer write holds the slot too: OCRmyPDF holds the document and a process of its own while it writes.
    async with _ocr_slot(limits.max_concurrent):
        result = await provider.recognize(pdf, checked.allowed, timeout_s=deadline, script=document_script(verdicts))
        reasons = dict(result.unread)
        for number in result.failed_pages:
            skipped[number] = reasons.get(number, "not_read")
        # A page read in part (a line in a script no engine reads) is layered and still listed: the record is partial.
        for number, reason in result.unread:
            skipped.setdefault(number, reason)
        readable = {p.page_number for p in result.pages if p.lines}
        passes = passes_for(verdicts, readable)
        if not passes:
            return _logged(logger, OcrOutcome("skipped", pdf, result.identity, (), skipped, tuple(verdicts)))
        try:
            layered = await _held_until_done(write_text_layer, pdf, result, passes, limits, deadline)
        except TextLayerError as exc:
            for number in readable:
                skipped[number] = exc.reason
            return _logged(logger, OcrOutcome("skipped", pdf, result.identity, (), skipped, tuple(verdicts)))
    read = tuple(sorted(n for p in passes for n in p.pages))
    status: Status = "partial" if skipped else "done"
    return _logged(logger, OcrOutcome(status, layered, result.identity, read, skipped, tuple(verdicts)))


async def _held_until_done(fn: Callable[..., T], *args: object) -> T:
    """``fn(*args)`` on a worker thread. A caller cancelled meanwhile (a lost record lease) still waits for the thread,
    so the OCR slot it holds is given back only once the writer and its OCRmyPDF process have stopped; the writer is
    bounded by its own deadline."""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, contextvars.copy_context().run, fn, *args)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        await asyncio.wait([future])
        raise


def document_script(verdicts: Sequence[PageVerdict]) -> str | None:
    """The script most of the document's text-layer pages are in, or None when it has none."""
    scripts = Counter(v.script for v in verdicts if v.script)
    return scripts.most_common(1)[0][0] if scripts else None


T = TypeVar("T")

_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


@contextlib.asynccontextmanager
async def _ocr_slot(limit: int) -> AsyncIterator[None]:
    """At most ``limit`` documents read by an OCR engine or having their text layer written at once in this process
    (one semaphore per event loop): each engine job holds its model, about 1 GB for OnnxTR, while it reads."""
    loop = asyncio.get_running_loop()
    slot = _slots.get(loop)
    if slot is None:
        slot = _slots[loop] = asyncio.Semaphore(max(1, limit))
    async with slot:
        yield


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
