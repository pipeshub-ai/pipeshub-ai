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
import logging
import threading
import time
import weakref
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeVar

from app.modules.ocr.detector import NEEDS_OCR, PageVerdict, classify_pages
from app.modules.ocr.preflight import Preflight, preflight
from app.modules.ocr.result import OcrResult
from app.modules.ocr.text_layer import (
    LayerPass,
    TextLayerError,
    layered_pages,
    passes_for,
    write_text_layer,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Sequence

    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.provider import OcrProvider
    from app.modules.ocr.result import OcrIdentity
    from app.services.resource_governor.shared_slots import SharedSlots

_log = logging.getLogger(__name__)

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


async def classify(pdf: bytes, limits: OcrLimits | None = None) -> list[PageVerdict]:
    """The verdict of every page, in a parse worker and the pdfium process, within ``limits`` (the environment's by
    default): within the document's OCR slot (classify is part of the memory one document's OCR takes)."""
    from app.modules.ocr.limits import limits_from_env

    limits = limits or limits_from_env()
    async with _document_slot(limits):
        return await _in_worker(  # type: ignore[return-value]
            classify_pages, pdf, None, limits, label="ocr-detect", size=len(pdf),
        )


async def add_text_layer(
    pdf: bytes,
    provider: OcrProvider,
    limits: OcrLimits,
    logger: logging.Logger,
    *,
    verdicts: list[PageVerdict] | None = None,
) -> OcrOutcome:
    """``pdf`` with a text layer on the pages that need one, read by ``provider`` within ``limits``. A document's
    whole OCR (classify, the pre-flight, the engine and the layer, with their workers and pdfium processes) holds one
    of the slots ``ocr_concurrency`` allows, and its engine runs only once the container has the memory free for it
    (``_admitted``)."""
    async with _document_slot(limits) as slot:
        return await _add_text_layer(pdf, provider, limits, logger, verdicts, slot=slot)


async def _add_text_layer(
    pdf: bytes, provider: OcrProvider, limits: OcrLimits, logger: logging.Logger, verdicts: list[PageVerdict] | None,
    *, slot: _Slot,
) -> OcrOutcome:
    verdicts = verdicts if verdicts is not None else await classify(pdf, limits)
    need = [v.page_number for v in verdicts if v.kind in NEEDS_OCR]
    if not need:
        return OcrOutcome("not_needed", pdf, verdicts=tuple(verdicts))
    checked: Preflight = await _in_worker(  # type: ignore[assignment]
        preflight, pdf, limits.max_pages, limits.max_page_mpixels, need, limits, label="ocr-preflight", size=len(pdf)
    )
    skipped = dict(checked.skipped)
    if not checked.allowed:
        return _logged(logger, OcrOutcome("skipped", pdf, None, (), skipped, tuple(verdicts)))
    if not await slot.admit():
        # The memory one document's OCR takes was not free in time (or the container cannot hold it at all): named,
        # never left for the kernel to kill a worker.
        for number in checked.allowed:
            skipped[number] = "memory_limit"
        return _logged(logger, OcrOutcome("skipped", pdf, None, (), skipped, tuple(verdicts)))
    deadline = limits.deadline_for(len(checked.allowed))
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
    failed: dict[int, str] = {}
    # OCRmyPDF reads every page of the file it is given, also those it does not layer: a page left out for its
    # memory is left out of OCRmyPDF's file too (``_write_layer``).
    apart = {n for n, reason in skipped.items() if reason in _MEMORY_REASONS}
    layer_started = time.monotonic()
    unlayered: set[int] = set()
    marked = _unlayered.set(unlayered)
    try:
        try:
            layered = await _held_until_done(_write_layer, pdf, result, passes, limits, deadline, apart, checked.page_count)
        except TextLayerError as exc:
            layered, failed = None, dict.fromkeys(readable, exc.reason)
            if exc.reason == "failed" and sum(len(p.pages) for p in passes) > 1:
                # One page OCRmyPDF cannot take (a malformed image) fails its whole run: each page alone, so only that
                # page is lost.
                # Within the one layer deadline: the time the whole run took is not given again.
                left = max(0.0, deadline - (time.monotonic() - layer_started))
                layered, failed = await _held_until_done(
                    _layer_page_by_page, pdf, result, passes, limits, left, apart, checked.page_count,
                )
    finally:
        _unlayered.reset(marked)
    # A page OCRmyPDF skipped (it judged it too big or blank) has no layer: listed, not read.
    failed.update({n: "image_too_large" for n in unlayered if n not in failed and layered is not None})
    skipped.update(failed)
    read = tuple(sorted(n for p in passes for n in p.pages if n not in failed))
    if layered is None or not read:  # no page got a layer: the original, not a copy without text
        return _logged(logger, OcrOutcome("skipped", pdf, result.identity, (), skipped, tuple(verdicts)))
    status: Status = "partial" if skipped else "done"
    return _logged(logger, OcrOutcome(status, layered, result.identity, read, skipped, tuple(verdicts)))


# Why a page was left out because reading it would take more memory than there is.
_MEMORY_REASONS = frozenset({"image_too_large", "memory_limit"})


# The pages OCRmyPDF was asked to layer and wrote no layer for (``_noting_unlayered``), for the document being layered.
_unlayered: contextvars.ContextVar[set[int] | None] = contextvars.ContextVar("ocr_unlayered", default=None)


def _noting_unlayered(
    write: Callable[..., bytes], asked: set[int], index: dict[int, int] | None, pdf: bytes, result: OcrResult,
    passes: Sequence[LayerPass], limits: OcrLimits, deadline_s: float,
) -> bytes:
    """``write`` (``write_text_layer``), and the pages of ``asked`` OCRmyPDF skipped (too big, blank) noted in
    ``_unlayered`` when the document is tracking them. ``index`` maps a page to its number in the copy written."""
    noted = _unlayered.get()
    if noted is None:
        return write(pdf, result, passes, limits, deadline_s)
    wrote: set[int] = set()
    token = layered_pages.set(wrote)
    try:
        layered = write(pdf, result, passes, limits, deadline_s)
    finally:
        layered_pages.reset(token)
    if 0 in wrote:  # a writer that reports no pages (a stand-in) says nothing about them
        noted.update(n for n in asked if (index[n] if index else n) not in wrote)
    return layered


def _write_layer(
    pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline_s: float, apart: set[int],
    page_count: int | None = None, *, subset: bool = False,
) -> bytes:
    """``write_text_layer``, and when pages are ``apart`` (a page that inflates when it loads would take OCRmyPDF
    gigabytes) or ``subset`` is asked for, on a copy holding only the pages to layer, whose layers then go onto the
    original pages. Copying pages with pikepdf decodes nothing."""
    asked = {n for layer_pass in passes for n in layer_pass.pages}
    if not apart and not subset:
        return _noting_unlayered(write_text_layer, asked, None, pdf, result, passes, limits, deadline_s)
    import pikepdf

    pages = sorted({n for layer_pass in passes for n in layer_pass.pages})
    index = {n: i for i, n in enumerate(pages, start=1)}
    try:
        return _layered_in_place(pdf, result, passes, limits, deadline_s, pages, index, page_count)
    except pikepdf.PdfError as exc:  # pdfium opened it, pikepdf cannot: the layer is not written, page by page after
        raise TextLayerError("pikepdf could not copy the pages to layer", reason="failed") from exc


def _layered_in_place(
    pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline_s: float,
    pages: list[int], index: dict[int, int], page_count: int | None,
) -> bytes:
    import dataclasses
    import io

    import pikepdf

    started = time.monotonic()
    with pikepdf.open(io.BytesIO(pdf)) as source:
        if page_count is not None and len(source.pages) != page_count:
            # pdfium, which numbered the pages read, and pikepdf read the page tree differently: page N of one is not
            # page N of the other, so no text is put on a page by number.
            raise TextLayerError("pdfium and pikepdf number the pages differently", reason="failed")
        part = pikepdf.new()
        for number in pages:
            part.pages.append(source.pages[number - 1])
        buffer = io.BytesIO()
        part.save(buffer)
        moved = OcrResult(result.identity, tuple(
            dataclasses.replace(page, page_number=index[page.page_number])
            for page in result.pages if page.page_number in index
        ))
        left = deadline_s - (time.monotonic() - started)  # the copy was made within the layer's time
        if left <= 0:
            raise TextLayerError("The text layer was not written in time", reason="timed_out")
        layered = _noting_unlayered(
            write_text_layer, set(pages), index, buffer.getvalue(), moved,
            [LayerPass(p.mode, tuple(index[n] for n in p.pages)) for p in passes], limits, left)
        if time.monotonic() - started >= deadline_s:  # OCRmyPDF answered past the deadline: nothing is grafted
            raise TextLayerError("The text layer was not written in time", reason="timed_out")
        with pikepdf.open(io.BytesIO(layered)) as written:
            for number in pages:
                # The layer goes onto the original page object, so bookmarks and links to the page still reach it.
                page, done = source.pages[number - 1].obj, written.pages[index[number] - 1].obj
                for key in ("/Contents", "/Resources", "/MediaBox", "/CropBox"):
                    if key in done:
                        value = done[key] if done[key].is_indirect else written.make_indirect(done[key])
                        page[key] = source.copy_foreign(value)
                # The written page's geometry goes with its content: a force pass writes it upright, at its read size.
                if "/CropBox" not in done and "/CropBox" in page:
                    del page["/CropBox"]
                page["/Rotate"] = int(done.get("/Rotate", 0))
                # OCRmyPDF moves a link's rectangle (and quadrilaterals) with a page it redraws upright and leaves
                # other annotations (comments) behind: the original links (their targets in this document) take the
                # geometry it wrote, links matched to links in the same order.
                mine = [a for a in page.get("/Annots") or [] if str(a.get("/Subtype")) == "/Link"]
                theirs = [a for a in done.get("/Annots") or [] if str(a.get("/Subtype")) == "/Link"]
                if len(mine) == len(theirs):
                    for annot, written_annot in zip(mine, theirs):
                        if "/Rect" in written_annot:
                            annot["/Rect"] = pikepdf.Array([float(v) for v in written_annot["/Rect"]])
                        if "/QuadPoints" in written_annot:
                            annot["/QuadPoints"] = pikepdf.Array([float(v) for v in written_annot["/QuadPoints"]])
                        elif "/QuadPoints" in annot:
                            del annot["/QuadPoints"]
            out = io.BytesIO()
            source.save(out)
    if time.monotonic() - started >= deadline_s:  # grafting and saving ran past it: no late success (the page is retried)
        raise TextLayerError("The text layer was not written in time", reason="timed_out")
    return out.getvalue()


def _layer_page_by_page(
    pdf: bytes, result: OcrResult, passes: Sequence[LayerPass], limits: OcrLimits, deadline_s: float,
    apart: set[int] = frozenset(),  # type: ignore[assignment]
    page_count: int | None = None,
) -> tuple[bytes | None, dict[int, str]]:
    """The layer written one page at a time: the copy (None when no page could be written) and the pages that were
    not, with why."""
    started = time.monotonic()
    current: bytes | None = None
    failed: dict[int, str] = {}
    for layer_pass in passes:
        for number in layer_pass.pages:
            left = deadline_s - (time.monotonic() - started)
            if left <= 0:
                failed[number] = "timed_out"
                continue
            try:
                # Each page from a copy holding it alone: OCRmyPDF judges some modes by the whole document (``redo``
                # is refused for a document with a form), which one page's copy does not carry.
                current = _write_layer(
                    current or pdf, result, [LayerPass(layer_pass.mode, (number,))], limits, left, apart, page_count,
                    subset=True,
                )
            except TextLayerError as exc:
                failed[number] = exc.reason
    return current, failed


# What one OCR engine job holds at its peak beside this process, its pdfium process rendering a scan included
# (measured: OnnxTR's worker 0.98 GB after three pages, the pdfium process 0.03-0.05 GB for a 200 dpi page; a larger
# page is held to what is free).
OCR_JOB_BYTES = 1 << 30


def ocr_concurrency(setting: int) -> int:
    """How many documents may be OCR'd at once here at most: ``OCR_MAX_CONCURRENT``, but no more than the container's
    memory limit holds beside this process, (limit - this process's resident memory) / ``OCR_JOB_BYTES``.
    A bound from the limit, which does not change: whether a document may start now is read from the memory free at
    that moment (``_admitted``). 0 only when the limit cannot hold one document, said once."""
    known = _concurrency.get(setting)
    if known is not None:
        return known
    from app.modules.ocr.render import memory_total
    from app.utils.process_hardening import resident_bytes

    total, held = memory_total(), resident_bytes() or 0
    fit = setting if total is None else max(0, (total - held) // OCR_JOB_BYTES)
    jobs = min(max(1, setting), fit)
    fields = {"ocr_max_concurrent": setting, "ocr_jobs": jobs, "memory_mb": (total or 0) >> 20,
              "service_mb": held >> 20, "job_mb": OCR_JOB_BYTES >> 20, "needed_mb": (held + OCR_JOB_BYTES) >> 20}
    if jobs == 0:
        from app.utils.logging_fields import log_once

        if log_once("ocr.pipeline.container_too_small"):
            _log.warning("ocr.not_enough_memory", extra=fields)
        return 0  # never kept: a limit raised later is seen
    _concurrency[setting] = jobs
    _log.info("ocr.concurrency", extra=fields)
    return jobs


# How long a document waits for the memory its OCR takes to be free, and how often it looks.
ADMISSION_WAIT_S = 120.0
_ADMISSION_POLL_S = 2.0


# An admitted document's charge: [when it was admitted, on the system-wide monotonic clock, which names it; the bytes
# its engine takes that free memory does not show; the idle parse-worker memory it counts on; 1 while an engine of
# its holds its lease (``engine_in_memory``), else 0; the process the idle workers it counts on belong to]. It owes
# both unless an engine of its is in memory: that engine is then in the free memory read, and its worker is busy,
# idle to no one. A worker frees its model when the job ends and lets go of the lease then, and the charge is owed
# again for the document's next engine job.
Owed = list[float]


class NoteRef(NamedTuple):
    """Where an admitted document's charge is kept in the container-wide job slots; its engine's lease is the file
    ``_lease_path`` names beside them."""

    directory: str
    capacity: int
    index: int
    made: float


def _owed_in(note: bytes) -> Owed | None:
    try:
        made, owed, credit, owner = note.split()
        return [float(made), int(owed), int(credit), 0, int(owner)]
    except ValueError:  # an empty or foreign note: nothing owed
        return None


def _note(entry: Owed) -> bytes:
    return f"{entry[0]:.6f} {int(entry[1])} {int(entry[2])} {int(entry[4])}".encode()


def _lease_path(directory: str, index: int, made: float) -> str:
    """The file an engine of the document admitted in slot ``index`` at ``made`` holds a lock on while it is in
    memory: a lock, not a note, so a process that dies or a write that fails can never leave the charge paid."""
    import os

    return os.path.join(directory, f"lease-{index}-{made:.6f}")


def _leased(path: str) -> bool:
    """Whether an engine holds the lease at ``path`` now. A shared lock taken without waiting and put straight back,
    so a probe never keeps a worker from its lease for longer than the probe, and never takes it."""
    import fcntl
    import os

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False  # never leased, or the slot was given back
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _open_charge(entries: Sequence[Owed]) -> tuple[int, int]:
    """What ``entries`` owe of free memory, and of this process's idle parse-worker memory, their engines not in
    memory. Idle-worker memory is a process's own: another process's document counts on its workers, not these."""
    import os

    waiting = [e for e in entries if not e[3]]
    me = os.getpid()
    return sum(int(e[1]) for e in waiting), sum(int(e[2]) for e in waiting if int(e[4]) == me)


def _read_view() -> tuple[int | None, int]:
    """The container's free memory (None when it cannot be read) and this process's idle parse-worker memory, read
    together, under the lock the charges are read under. A ``/proc`` that cannot be listed counts no idle worker."""
    from app.modules.ocr.render import memory_headroom

    free = memory_headroom()
    if free is None:
        return None, 0
    try:
        return free, _parse_workers_resident()
    except OSError:
        return free, 0


class _Claims:
    """This process's documents' charges, where the container-wide job slots cannot be used and each process counts
    its own (``_take_job``). An engine running in another process cannot reach them, so they are owed until the
    document ends; one running in this process marks its own. A document's entry ends with the document, and only
    its own."""

    def __init__(self) -> None:
        self._open: list[Owed] = []
        self._lock = threading.Lock()

    def admit(self, decide: Callable[[list[Owed], int | None, int], Owed | None]) -> Owed | None:
        with self._lock:
            entry = decide(self._open, *_read_view())
            if entry is not None:
                self._open.append(entry)
            return entry

    def set_loaded(self, entry: Owed, loaded: bool) -> None:  # noqa: FBT001
        with self._lock:
            entry[3] = 1 if loaded else 0

    def release(self, entry: Owed) -> None:
        with self._lock:
            self._open = [e for e in self._open if e is not entry]


_claims = _Claims()
_job_slots: dict[int, SharedSlots | None] = {}  # capacity -> SharedSlots (or None: not usable), opened once per process
# The admitted document's charge, for the engine jobs it sends (``engine_job``): in the shared slots, or in ``_claims``.
_debt: contextvars.ContextVar[NoteRef | Owed | None] = contextvars.ContextVar("ocr_debt", default=None)
# The engine job running in this context (a parse worker's, or an executor thread's): [its charge, the lease it holds
# for ``engine_loaded``, if any].
_job: contextvars.ContextVar[list[object] | None] = contextvars.ContextVar("ocr_engine_job", default=None)
# Engine jobs running in this process, by the charge they run for: a document's slot is given back only once they
# have stopped (an executor thread keeps running when its caller is cancelled).
_running: dict[float, int] = {}
_running_changed = threading.Condition()


def current_debt() -> NoteRef | Owed | None:
    """Where the current document's charge is kept, for the engine jobs it sends (``engine_job``)."""
    return _debt.get()


def _charge_name(debt: NoteRef | Owed | None) -> float | None:
    if isinstance(debt, NoteRef):
        return debt.made
    if isinstance(debt, list):
        return float(debt[0])
    return None


def _take_job(
    setting: int, limit: int, decide: Callable[[list[Owed], int | None, int], Owed | None],
) -> tuple[Callable[[], None], NoteRef | Owed] | None:
    """One of ``limit`` container-wide OCR job slots, and with it the document's charge: ``decide`` is given the
    container's admitted charges (each paid while its engine holds its lease), its free memory and this process's
    idle parse-worker memory (``_read_view``), all read under one lock, the slots' mutex
    (``SharedSlots.try_acquire_noted``), so two documents cannot both count on the same memory; it returns this
    document's charge, or None when its memory is not there. The charge ends with the slot, given back with it or
    dropped with the lock of a process that died. Where the slots cannot be opened (no POSIX locks, no private
    directory) each process counts its own (``_claims``). Returns what gives the slot back (once this process's
    engine jobs for it have stopped) and where the charge is kept, or None when no slot or no memory is free, or the
    slots' files could not be read or written (logged; the caller tries again within its wait)."""
    from app.services.resource_governor.shared_slots import (
        open_shared_slots,
        shared_slots_directory,
    )

    capacity = min(64, max(1, setting))
    if capacity not in _job_slots:
        directory = shared_slots_directory(f"ocr-jobs-{capacity}")
        _job_slots[capacity] = open_shared_slots(directory, capacity) if directory is not None else None
    slots = _job_slots[capacity]
    if slots is None:
        entry = _claims.admit(decide)
        if entry is None:
            return None
        return (lambda: (_wait_for_jobs(float(entry[0])), _claims.release(entry))[1]), entry

    folder = str(slots.directory)
    made = [0.0]

    def note_for(notes: dict[int, bytes]) -> bytes | None:
        entries = []
        for index, note in notes.items():
            entry = _owed_in(note)
            if entry is not None:
                entry[3] = 1 if _leased(_lease_path(folder, index, entry[0])) else 0
                entries.append(entry)
        entry = decide(entries, *_read_view())
        if entry is None:
            return None
        made[0] = entry[0]
        return _note(entry)

    try:
        hold = slots.try_acquire_noted(limit, note_for)
    except OSError as exc:  # the slots' files: no slot this time, never one counted on unseen charges
        from app.utils.logging_fields import log_once

        if log_once("ocr.pipeline.job_slot_io", interval_s=60.0):
            _log.warning("ocr.job_slot_unreadable", extra={"error_class": type(exc).__name__})
        return None
    if hold is None:
        return None
    ref = NoteRef(folder, capacity, hold.indices[0], made[0])

    def give_back() -> None:
        import os

        _wait_for_jobs(ref.made)
        hold.release()
        with contextlib.suppress(OSError):
            os.unlink(_lease_path(ref.directory, ref.index, ref.made))

    return give_back, ref


def _wait_for_jobs(name: float) -> None:
    """Until this process's engine jobs for the charge named ``name`` have stopped."""
    with _running_changed:
        _running_changed.wait_for(lambda: not _running.get(name))


def engine_job(debt: NoteRef | Owed | None, fn: Callable[..., T], *args: object) -> T:
    """``fn(*args)`` for the document charged ``debt``, in a parse worker or an executor thread: while the engine ``fn``
    holds in memory (``engine_in_memory``) the document owes nothing. Each job has its own marker, so two jobs running
    at once never mark each other's document, and the document's slot waits for it (``_wait_for_jobs``)."""
    name = _charge_name(debt)
    job: list[object] = [debt, None]
    token = _job.set(job)
    if name is not None:
        with _running_changed:
            _running[name] = _running.get(name, 0) + 1
    try:
        return fn(*args)
    finally:
        try:
            _end_lease(job)
        finally:
            _job.reset(token)
            if name is not None:
                with _running_changed:
                    _running[name] -= 1
                    if not _running[name]:
                        del _running[name]
                    _running_changed.notify_all()


@contextlib.contextmanager
def engine_in_memory() -> Iterator[None]:
    """The block an engine's model is held in, for the current engine job (or document): its document owes nothing for
    it inside. The engine holds a lease meanwhile (a lock, ``_lease_path``), let go of on the way out, while the model
    is still held, or with the process if it dies: no write can leave the charge paid after the model is freed."""
    job = _job.get()
    debt = job[0] if job is not None else _debt.get()
    lease = _take_lease(debt)  # type: ignore[arg-type]
    try:
        yield
    finally:
        _let_go(debt, lease)  # type: ignore[arg-type]


def engine_loaded() -> None:
    """An engine of the current job (or document) is in memory until ``engine_unloaded`` or the job's end."""
    holder = _holder()
    if holder is not None and holder[1] is None:
        holder[1] = (_take_lease(holder[0]),)  # type: ignore[arg-type]


def engine_unloaded() -> None:
    """The engine ``engine_loaded`` marked is out of memory: its document owes again."""
    holder = _holder()
    if holder is not None:
        _end_lease(holder)


# ``engine_loaded`` outside an engine job (an engine run by the document's own code, as in tests), by charge:
# [charge, lease].
_loose: dict[float, list[object]] = {}


def _holder() -> list[object] | None:
    job = _job.get()
    if job is not None:
        return job
    debt = _debt.get()
    name = _charge_name(debt)
    return None if name is None else _loose.setdefault(name, [debt, None])


def _end_lease(holder: list[object]) -> None:
    if holder[1] is not None:
        (lease,) = holder[1]  # type: ignore[misc]
        holder[1] = None
        _let_go(holder[0], lease)  # type: ignore[arg-type]


def _take_lease(debt: NoteRef | Owed | None) -> int | None:
    """Mark ``debt``'s engine in memory: a lock held on its lease file (shared slots) or the flag in ``_claims``. A lease
    that cannot be taken leaves the charge owed (refusals come early, never an early admission) and the OCR goes on."""
    if isinstance(debt, list):
        _claims.set_loaded(debt, True)
        return None
    if not isinstance(debt, NoteRef):
        return None
    import fcntl
    import os

    try:
        fd = os.open(_lease_path(debt.directory, debt.index, debt.made), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        _log.warning("ocr.engine_lease_failed", extra={"error_class": type(exc).__name__})
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # waits out a probe holding it shared, never fails for one
    except OSError as exc:
        os.close(fd)
        _log.warning("ocr.engine_lease_failed", extra={"error_class": type(exc).__name__})
        return None
    return fd


def _let_go(debt: NoteRef | Owed | None, lease: int | None) -> None:
    if isinstance(debt, list):
        _claims.set_loaded(debt, False)
    if lease is not None:
        import os

        os.close(lease)  # the lock goes with the descriptor


async def _admitted(
    wait_s: float, setting: int = 1, limit: int = 1,
) -> tuple[bool, Callable[[], None] | None, NoteRef | Owed | None]:
    """Whether the memory one document's OCR takes (``OCR_JOB_BYTES``) is there now, waiting up to ``wait_s`` for it,
    and what the caller gives back when the document is done: its container-wide job slot and where its charge is
    kept (``_take_job``). What is there is what the container has free, every process in it counted
    (``render.memory_headroom``), less what the admitted documents owe while their engines are not in memory, plus
    what this process's idle parse workers hold that no such document counts on (a document's jobs run in and reuse
    them; a worker busy with a job is not idle). It is read in one view, under the lock the charges are read under.
    Where the free memory cannot be read, a free job slot alone admits. A document waits as long for a container-wide
    job slot held by other processes' documents. A refusal names what was needed and what was there, at most once a
    minute."""
    import os

    deadline = time.monotonic() + wait_s
    while True:
        seen = {"free": 0, "there": 0, "sampled": 0}

        def decide(entries: list[Owed], free: int | None, idle: int, seen: dict[str, int] = seen) -> Owed | None:
            seen["sampled"] = 1
            if free is None:  # nothing to compare: the job slot alone bounds it
                return [time.monotonic(), OCR_JOB_BYTES, 0, 0, os.getpid()]
            owed, counted = _open_charge(entries)
            ours, reusable = max(0, free - owed), max(0, idle - counted)
            seen["free"], seen["there"] = free, ours + reusable
            if ours + reusable < OCR_JOB_BYTES:
                return None
            taken = min(reusable, max(0, OCR_JOB_BYTES - ours))
            return [time.monotonic(), OCR_JOB_BYTES - taken, taken, 0, os.getpid()]

        taken_job = _take_job(setting, limit, decide)
        if taken_job is not None:
            give_back, debt = taken_job
            return True, give_back, debt
        if time.monotonic() >= deadline:
            from app.utils.logging_fields import log_once

            if not seen["sampled"]:  # every job slot held all along: no memory was measured
                if log_once("ocr.pipeline.job_slots_full", interval_s=60.0):
                    _log.warning("ocr.job_slots_full", extra={"slots": limit, "waited_s": round(wait_s)})
            elif log_once("ocr.pipeline.not_enough_free", interval_s=60.0):
                _log.warning("ocr.not_enough_memory", extra={
                    "needed_mb": OCR_JOB_BYTES >> 20, "free_mb": seen["free"] >> 20,
                    "available_mb": seen["there"] >> 20, "waited_s": round(wait_s)})
            return False, None, None
        await asyncio.sleep(_ADMISSION_POLL_S)


def _parse_workers_resident() -> int:
    """The resident memory of this process's idle parse workers (``parse_worker``), read from /proc: a worker running
    a job keeps its memory for that job."""
    import os

    from app.modules.parsers.parse_pool import busy_worker_pids

    busy = {str(pid) for pid in busy_worker_pids()}
    me, total, page = str(os.getpid()), 0, os.sysconf("SC_PAGE_SIZE")
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid in busy:
            continue
        try:
            with open(f"/proc/{pid}/stat") as stat:
                if stat.read().rsplit(")", 1)[1].split()[1] != me:
                    continue
            with open(f"/proc/{pid}/cmdline", "rb") as cmdline:
                if b"app.modules.parsers.parse_worker" not in cmdline.read():
                    continue
            with open(f"/proc/{pid}/statm") as statm:
                total += int(statm.read().split()[1]) * page
        except (OSError, IndexError, ValueError):
            continue
    return total


_concurrency: dict[int, int] = {}


T = TypeVar("T")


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


_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


class _Slot:
    """A document's OCR slot. ``admit`` says whether its engine may run, waiting once, when a page is to be read, for
    the memory the engine takes (``_admitted``): a document whose pages need no engine never waits for it."""

    def __init__(self, *, admitted: bool | None) -> None:
        self._admitted = admitted  # None: not asked yet
        self.give_back: Callable[[], None] | None = None  # its job slot and its debt, given back when done
        self.debt: NoteRef | Owed | None = None  # where its debt is kept, for its engine jobs (``engine_job``)
        self.setting = self.limit = 1

    async def admit(self) -> bool:
        if self._admitted is None:
            self._admitted, self.give_back, self.debt = await _admitted(
                ADMISSION_WAIT_S, self.setting, self.limit)
            _debt.set(self.debt)
        return self._admitted


@contextlib.asynccontextmanager
async def _document_slot(limits: OcrLimits) -> AsyncIterator[_Slot]:
    """One of the OCR slots for this document, held once however deep the calls go (``classify`` inside
    ``add_text_layer``). With no slot the container can give (its limit too small), the work before the engine runs
    and its pages are refused (``admit`` is False)."""
    if _slot_held.get():
        yield _Slot(admitted=True)  # the outer slot decides the engine's memory
        return
    async with _ocr_slot(limits.max_concurrent) as held:
        if not held:
            yield _Slot(admitted=False)
            return
        token = _slot_held.set(True)
        slot = _Slot(admitted=None)
        slot.setting, slot.limit = limits.max_concurrent, ocr_concurrency(limits.max_concurrent)
        try:
            yield slot
        finally:  # also when the wait for memory was cancelled: no slot marker or worker credit is left behind
            try:
                if slot.give_back is not None:  # off the event loop: it waits for this process's engine jobs to stop
                    await _held_until_done(slot.give_back)
            finally:
                _debt.set(None)
                _slot_held.reset(token)


_slot_held: contextvars.ContextVar[bool] = contextvars.ContextVar("ocr_slot_held", default=False)


@contextlib.asynccontextmanager
async def _ocr_slot(setting: int) -> AsyncIterator[bool]:
    """At most ``ocr_concurrency(setting)`` documents or pictures read by an OCR engine or having their text layer
    written at once in this process (one semaphore per event loop, whichever caller makes it): each engine job holds
    its model, about 1 GB for OnnxTR, while it reads. False, holding nothing, while the container cannot hold one:
    the caller refuses its work, and no semaphore is made until the limit holds one (a raised limit is seen then)."""
    jobs = ocr_concurrency(setting)
    if jobs == 0:
        yield False
        return
    loop = asyncio.get_running_loop()
    slot = _slots.get(loop)
    if slot is None:
        slot = _slots[loop] = asyncio.Semaphore(jobs)
    async with slot:
        yield True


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
