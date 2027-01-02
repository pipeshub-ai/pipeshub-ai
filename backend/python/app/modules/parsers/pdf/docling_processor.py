import asyncio
import contextlib
import contextvars
import errno
import logging
import multiprocessing
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from docling_core.types.doc.document import DoclingDocument

if TYPE_CHECKING:
    from docling.datamodel.document import ConversionResult
    from docling.datamodel.pipeline_options import TableFormerMode
    from docling.document_converter import DocumentConverter

    from app.services.resource_governor import ResourceGovernor

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.models.blocks import BlocksContainer
from app.modules.parsers.pdf import docling_models
from app.services.resource_governor.lanes import (
    DOCLING_OTHER_WEIGHT,
    DOCLING_WORKERS_ENV,
    LanePlan,
    docling_auto,
    docling_auto_width,
    docling_pdf_weight,
    explicit_setting,
    parse_lanes_mode,
)
from app.utils.converters.docling_doc_to_blocks import DoclingDocToBlocksConverter
from app.utils.env_config import env_choice
from app.utils.error_class import log_failure
from app.utils.lazy_heavy import ensure_docling, require_off_loop
from app.utils.pdf_utils import PAGE_BATCH_SIZE, get_pdf_page_count  # noqa: F401 - re-exported
from app.utils.pool_worker import run_and_release, start_housekeeping
from app.utils.spool import SpoolHandle
from app.utils.worker_scaling import scaled

SUCCESS_STATUS = "success"

# The Docling service's PDF_PARSING_TIMEOUT_SECONDS. It gives up on a request
# then, but a conversion runs in a thread that cannot be cancelled: without
# Docling stopping itself it kept converting, holding its memory, while the
# freed gate admitted the next.
DOCUMENT_TIMEOUT_SECONDS = 40 * 60

# The module imports nothing from ``docling`` at load (see ``app.utils.lazy_heavy``): the
# library is imported by ``ensure_docling()`` before the first conversion, and the
# functions below import what they need from it when they run.


def docling_routed_formats() -> tuple:
    """The only formats callers hand to DoclingProcessor (see LocalDoclingParser)."""
    from docling.datamodel.base_models import InputFormat

    return (InputFormat.PDF, InputFormat.DOCX, InputFormat.PPTX, InputFormat.MD)


# Wired by each service's lifespan (see parsing_main.py/indexing_main.py/
# docling_main.py) once a ResourceGovernor is constructed for that process —
# mirrors pdf_rasterizer.py's identical singleton and for the same reason:
# this module is a leaf shared across services with no DI path to whichever
# governor its caller's process owns.
_resource_governor: "ResourceGovernor | None" = None


def set_resource_governor(governor: "ResourceGovernor") -> None:
    """Wire an initialized ResourceGovernor so a worker OOM-kill can trigger
    its fast incident path instead of waiting for the next periodic sample."""
    globals()["_resource_governor"] = governor

DEFAULT_PAGE_BATCH_SIZE = 10


def _get_page_batch_size() -> int:
    raw = os.getenv("DOCLING_PAGE_BATCH_SIZE")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_PAGE_BATCH_SIZE


PAGE_BATCH_SIZE = _get_page_batch_size()


def _get_local_parse_worker_count() -> int:
    raw_value = os.getenv("LOCAL_DOCLING_PARSE_WORKERS")
    if raw_value:
        try:
            return max(1, int(raw_value))
        except ValueError:
            return 1

    return 1


LOCAL_DOCLING_PARSE_WORKERS = _get_local_parse_worker_count()


def _get_table_mode(mode_enum: type["TableFormerMode"]) -> "TableFormerMode":
    """TableFormer mode from ``PDF_DOCLING_TABLE_MODE`` (``accurate`` | ``fast``).

    ``accurate`` is Docling's own default and keeps multi-line cells in one row,
    where ``fast`` can split them into extra rows. ``fast`` is about 1.8x quicker
    per table at the median. ``mode_enum`` is ``TableFormerMode``, passed in because
    docling is imported lazily.
    """
    return mode_enum(env_choice("PDF_DOCLING_TABLE_MODE", "accurate", ("accurate", "fast")))


@lru_cache(maxsize=1)
def _get_process_pool() -> ProcessPoolExecutor:
    return ProcessPoolExecutor(
        max_workers=scaled(LOCAL_DOCLING_PARSE_WORKERS),
        mp_context=multiprocessing.get_context("spawn"),
        initializer=start_housekeeping,
        initargs=(os.getpid(),),
    )



# The shared converter. It is built, and dropped when Docling rejects the models in the image, under one lock, so a
# converter another thread was building when the models were rejected cannot be stored over the rebuilt one.
_converter_lock = threading.RLock()
_converter: "DocumentConverter | None" = None
# What ``_baked_choice`` said when ``_converter`` was built: the source the converter really reads, which the first-PDF
# log line reports (the files may have changed since).
_converter_choice: tuple[str | None, str, str | None] | None = None


def _get_converter() -> "DocumentConverter":
    global _converter  # noqa: PLW0603
    with _converter_lock:
        if _converter is None:
            _converter = _build_converter()
        return _converter


def _reset_converter() -> None:
    global _converter, _converter_choice
    with _converter_lock:
        _converter, _converter_choice = None, None


_get_converter.cache_clear = _reset_converter  # type: ignore[attr-defined]  # the name callers and tests know it by


def _build_converter(choice: tuple[str | None, str, str | None] | None = None) -> "DocumentConverter":
    """The shared converter's build. ``choice`` (a ``_baked_choice`` result) replaces the parser's own: the load check
    (``docling_models.load``) builds one for a given directory."""
    global _converter_choice  # noqa: PLW0603
    from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        TableFormerMode,
        TableStructureOptions,
        ThreadedPdfPipelineOptions,
    )
    from docling.document_converter import (
        DocumentConverter,
        MarkdownFormatOption,
        PdfFormatOption,
        WordFormatOption,
    )

    from app.modules.parsers.pdf.line_joining import CodeKeepingPdfPipeline
    from app.modules.parsers.pptx.chart_smartart import pptx_format_option
    from app.modules.parsers.word_charts import ChartTextWordBackend

    # Stage batch sizes and queue depth are held far below docling's defaults (4 / 100)
    # to cap how many pages the threaded pipeline keeps in flight, trading throughput
    # for a lower CPU and RAM ceiling on low-resource deployments.
    table_mode = _get_table_mode(TableFormerMode)
    if choice is None:
        choice = _baked_choice(table_mode.value)
        _converter_choice = choice
    pipeline_options = ThreadedPdfPipelineOptions(
        do_ocr=False,
        table_structure_options=TableStructureOptions(
            mode=table_mode,
        ),
        artifacts_path=choice[0],
        generate_picture_images=True,
        layout_batch_size=1,
        table_batch_size=1,
        queue_max_size=10,
        document_timeout=DOCUMENT_TIMEOUT_SECONDS,
    )
    # Docling picks the backend from the bytes before the file name, so without this
    # list a record routed here as PDF/DOCX/PPTX/MD could reach the JSON, METS, HTML
    # or LaTeX backends just by looking like one of those formats.
    return DocumentConverter(
        allowed_formats=list(docling_routed_formats()),
        format_options={
            InputFormat.PDF: PdfFormatOption(
                pipeline_cls=CodeKeepingPdfPipeline, pipeline_options=pipeline_options, backend=PyPdfiumDocumentBackend,
            ),
            InputFormat.DOCX: WordFormatOption(backend=ChartTextWordBackend),
            InputFormat.MD: MarkdownFormatOption(),
            InputFormat.PPTX: pptx_format_option(),
        },
    )

# -- the models in the image ----------------------------------------------------------

_log = logging.getLogger(__name__)
_baked_lock = threading.Lock()
_baked_verified: dict[str, bool] = {}
# Set once Docling has rejected the models in the image: from then on the Hub is used, as it was before they were baked.
_baked_disabled = False
_pdf_probe_lock = threading.Lock()
_pdf_probe_done = False


def _table_mode_name() -> str:
    return env_choice("PDF_DOCLING_TABLE_MODE", "accurate", ("accurate", "fast"))


def _baked_choice(mode: str, *, remember: bool = True) -> tuple[str | None, str, str | None]:
    """``(directory, source, reason)``: where Docling reads its PDF models for table *mode*. ``directory`` is the
    ``artifacts_path`` to pass (``None`` leaves Docling to the Hub, or to ``DOCLING_ARTIFACTS_PATH``).

    ``remember=False`` (a check, not the converter): a directory the operator named is hashed now and the verdict is
    not kept, so the converter still hashes what it loads, and a directory repaired after a failed check is taken."""
    if docling_models.operator_artifacts_path():
        return None, "operator", None
    if _baked_disabled:
        return None, "hub", "rejected"
    setting = docling_models.models_dir_setting()
    if docling_models.is_off(setting):
        return None, "hub", "off"
    directory = setting or docling_models.DEFAULT_DIR
    if not docling_models.complete(directory, mode):
        return None, "hub", "incomplete"
    if setting and setting != docling_models.DEFAULT_DIR:
        # A directory the operator named is hashed once per process: a same-size file with other bytes passes the size check.
        with _baked_lock:
            verified = _baked_verified.get(directory)
            if verified is None:
                problems = docling_models.verify(directory)
                verified = not problems
                if remember:
                    _baked_verified[directory] = verified
                if problems:
                    _log.error("docling.models.verify_failed problem_count=%d first=%s", len(problems), problems[0])
        if not verified:
            return None, "hub", "verify_failed"
    return directory, "image", None


def _baked_artifacts_path(mode: str) -> str | None:
    """The directory holding the PDF models for table *mode*, or ``None`` to leave Docling to the Hub."""
    return _baked_choice(mode)[0]


_ALLOCATION_FAILURE_TEXT = ("can't allocate memory", "defaultcpuallocator", "out of memory")


def _is_out_of_memory(error: BaseException | None) -> bool:
    """Whether *error*, or what it was raised from, is a lack of memory: ``MemoryError``, ``ENOMEM``, or the
    ``RuntimeError`` torch raises when an allocation fails. That says nothing about the models, so it is never a reason
    to give up the directory for good."""
    depth = 0
    while error is not None and depth < 8:
        if isinstance(error, MemoryError) or (isinstance(error, OSError) and error.errno == errno.ENOMEM):
            return True
        if isinstance(error, RuntimeError) and any(t in str(error).lower() for t in _ALLOCATION_FAILURE_TEXT):
            return True
        error, depth = error.__cause__ or error.__context__, depth + 1
    return False


def _pdf_converter() -> "DocumentConverter":
    """The shared converter, with its PDF pipeline checked once per process when it reads the models in the image.

    A directory Docling rejects must not turn every PDF into a PdfPlumber fallback: it is logged, and the converter is
    rebuilt to fetch the models from the Hub."""
    global _baked_disabled, _pdf_probe_done  # noqa: PLW0603
    if _pdf_probe_done:
        return _get_converter()
    with _pdf_probe_lock:
        if _pdf_probe_done:
            return _get_converter()
        converter = _get_converter()
        directory, source, reason = _converter_choice or _baked_choice(_table_mode_name())
        failure: Exception | None = None
        if directory is not None:
            from docling.datamodel.base_models import InputFormat

            try:
                converter.initialize_pipeline(InputFormat.PDF)
            except Exception as error:  # any failure but a lack of memory means the directory is not usable
                if _is_out_of_memory(error):
                    raise
                source, reason, failure = "hub", "rejected", error
            if source == "hub":
                # One lock for the flag, the clear and the rebuild, and for every build: a converter another thread
                # started before the flag was set is stored before this runs, and is cleared with the rest.
                with _converter_lock:
                    _baked_disabled = True
                    _get_converter.cache_clear()
                    converter = _get_converter()
        if failure is not None:
            # The model's own error text is content: the line carries the class, not the text.
            log_failure(
                _log, f"docling.models.source source={source} reason={reason}", failure, level=logging.ERROR,
                include_error_text=False,
            )
        elif source == "hub":
            _log.warning("docling.models.source source=%s reason=%s", source, reason)
        else:
            _log.info("docling.models.source source=%s", source)
        _pdf_probe_done = True
        return converter


RECYCLED_ENV = "LOCAL_DOCLING_RECYCLED"


def recycled_local_docling() -> bool:
    """The ``LOCAL_DOCLING_RECYCLED`` setting: the parsing role converts DOCX, PPTX, Markdown and OCR text in a worker
    process that exits when idle (and when the pod's memory guard asks for it), so that the parsing process does not import
    ``docling`` for them and the pod gets the memory back."""
    return os.environ.get(RECYCLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


# Set by the parsing service at start, so every ``DoclingProcessor`` in that process converts the same way whichever parser
# calls it. The Docling service never sets it: its conversions stay in its own process, where its models are.
_recycled_default: list[bool] = [False]


def enable_recycled_conversions(on: bool) -> None:  # noqa: FBT001
    _recycled_default[0] = on


def recycled_conversions_enabled() -> bool:
    return _recycled_default[0]


PRELOAD_ENV = "DOCLING_PRELOAD_MODELS"
PRELOAD_SECONDS_ENV = "DOCLING_PRELOAD_SECONDS"
# Below the process monitor's 120 s start limit, so a slow load never ends the container.
DEFAULT_PRELOAD_SECONDS = 90.0


def preload_enabled() -> bool:
    return os.environ.get(PRELOAD_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def preload_seconds() -> float:
    try:
        value = float(os.environ.get(PRELOAD_SECONDS_ENV, ""))
    except ValueError:
        return DEFAULT_PRELOAD_SECONDS
    return value if value > 0 else DEFAULT_PRELOAD_SECONDS


def pdfs_convert_in_worker_processes() -> bool:
    """Whether this process sends its PDF conversions to the spawned pool (``LOCAL_DOCLING_PARSE_WORKERS`` above 1). Each
    pool worker builds its own converter, so PDF models loaded here would serve no conversion."""
    return LOCAL_DOCLING_PARSE_WORKERS > 1


def docling_worker_count() -> int:
    try:
        return max(1, int(os.environ.get("DOCLING_UVICORN_WORKERS", "1")))
    except ValueError:
        return 1


is_out_of_memory = _is_out_of_memory
_START_ID = uuid.uuid4().hex
_models_ready = threading.Event()


def models_state() -> dict[str, object]:
    """What the Docling service says about itself to the parsing service's memory guard: whether the PDF models are in
    memory, and which start of the service this is (a restart changes it)."""
    return {"models_loaded": _models_ready.is_set() or _pdf_pipeline_initialized(), "start_id": _START_ID}


def _pdf_pipeline_initialized() -> bool:
    """True once any path (the preload, or a conversion that loaded them lazily) has built a pipeline that holds models:
    the converter keeps one pipeline per class, and the simple one (DOCX, Markdown) holds none."""
    with _converter_lock:
        converter = _converter
    if converter is None:
        return False
    try:
        return any("Simple" not in getattr(key[0], "__name__", "Simple") for key in list(converter.initialized_pipelines))
    except Exception:  # an unknown shape of the library's cache: say not loaded, the guard then adds the model term
        return False


def warm_up_pdf_models() -> None:
    """Load the PDF models now, through the one path the first conversion would take (the same baked-model check, the same
    fallback to the Hub). Imports ``docling``: call it from a worker thread."""
    from docling.datamodel.base_models import InputFormat

    _pdf_converter().initialize_pipeline(InputFormat.PDF)
    _models_ready.set()


_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")


def _converter_for(doc_name: str, head: bytes, override: "DocumentConverter | None" = None) -> "DocumentConverter":
    """The converter for a document: a PDF (by its first bytes or its name) goes through ``_pdf_converter``, any other
    format gets the shared converter without touching the PDF models."""
    if override is not None:
        return override
    require_off_loop()
    if head[:5] == b"%PDF-":
        return _pdf_converter()
    if head[:4] in _ZIP_MAGIC:  # Docling reads the bytes before the name: a ZIP-based document is not a PDF whatever it is called
        return _get_converter()
    if str(doc_name).lower().endswith(".pdf"):
        return _pdf_converter()
    return _get_converter()


def _source_of(doc_name: str, content: bytes | str) -> object:
    """What Docling converts: a ``str`` is the path of a file on disk (a record's spool file, opened read-only by the
    library), bytes are wrapped in a stream."""
    from docling.datamodel.base_models import DocumentStream

    if isinstance(content, str):
        return Path(content)
    return DocumentStream(name=doc_name, stream=BytesIO(content))


_BYTES_ATTRIBUTE = "stream"


def _source_identity(source: object) -> tuple[str, bytes]:
    """The name and first bytes of what ``_source_of`` made."""
    if isinstance(source, Path):
        return str(source), _head(str(source))
    # DocumentStream's byte buffer; read by name, as the gateway scan reads a `.stream` attribute as a model call.
    buffer = getattr(source, _BYTES_ATTRIBUTE)
    return str(source.name), bytes(buffer.getbuffer()[:5])  # type: ignore[attr-defined]


_LINK_FALLBACK_SAID = False


async def _job_input(doc_name: str, content: bytes | BytesIO | SpoolHandle) -> bytes | str:
    """The conversion's input as a job carries it: bytes, or for a spool file its path (no read, no copy).

    The path ends in the document's extension, as the library decides the format from the name when the content
    does not say. A file system that cannot link reads the file into bytes, off the loop."""
    if isinstance(content, SpoolHandle):
        try:
            return content.link_as(Path(doc_name).suffix)
        except OSError as e:
            global _LINK_FALLBACK_SAID  # noqa: PLW0603 - said once per process, not per record
            if not _LINK_FALLBACK_SAID:
                _LINK_FALLBACK_SAID = True
                logging.getLogger(__name__).warning(
                    "the spool file system cannot hard-link; Docling reads spooled files into memory (errno %s)",
                    getattr(e, "errno", None),
                )
            return await asyncio.to_thread(content.read_bytes)
    return content.getvalue() if isinstance(content, BytesIO) else content


def _head(content: bytes | str) -> bytes:
    if isinstance(content, str):
        with open(content, "rb") as f:
            return f.read(5)
    return content[:5]


def _parse_document_in_worker(
    doc_name: str, content: bytes, page_range: tuple[int, int] | None = None
) -> str:
    from docling.datamodel.base_models import DocumentStream

    source = DocumentStream(name=doc_name, stream=BytesIO(content))
    kwargs: dict = {}
    if page_range is not None:
        kwargs["page_range"] = page_range
    conv_res: ConversionResult = _converter_for(doc_name, content[:5]).convert(source, **kwargs)
    conv_res.input._backend.unload()
    if conv_res.status.value != SUCCESS_STATUS:
        raise DocumentProcessingError(
            f"Failed to parse document: {conv_res.status}",
            details={"status": str(conv_res.status)},
        )

    return conv_res.document.model_dump_json()


def _parse_document_file_in_worker(doc_name: str, path: str, page_range: tuple[int, int] | None = None) -> str:
    """``_parse_document_in_worker`` for a file on disk (a record's spool file): the job carries the path and the
    library reads the file itself. *doc_name* is not read: the path ends in the document's extension."""
    kwargs: dict = {}
    if page_range is not None:
        kwargs["page_range"] = page_range
    conv_res: ConversionResult = _converter_for(doc_name, _head(path)).convert(Path(path), **kwargs)
    conv_res.input._backend.unload()
    if conv_res.status.value != SUCCESS_STATUS:
        raise DocumentProcessingError(
            f"Failed to parse document: {conv_res.status}",
            details={"status": str(conv_res.status)},
        )

    return conv_res.document.model_dump_json()


# -- the lane budget (PARSE_LANES=on) -----------------------------------------------

# The auto executor's children exit after this long without a conversion.
AUTO_IDLE_SECONDS = 60.0
AUTO_IDLE_TICK_SECONDS = 5.0

# A caller's own bounds on the lease wait, so parse_document keeps its signature.
_lease_wait: contextvars.ContextVar[float | None] = contextvars.ContextVar("docling_lease_wait", default=None)
_lease_cancelled: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "docling_lease_cancelled", default=None
)


@contextlib.contextmanager
def lease_scope(wait: float | None = None, cancelled: Callable[[], bool] | None = None) -> Iterator[None]:
    """Bound the lease wait of conversions started in this context, and let *cancelled*
    (a caller that went away) end it. Ignored when the lane budget is off."""
    tokens = (_lease_wait.set(wait), _lease_cancelled.set(cancelled))
    try:
        yield
    finally:
        _lease_cancelled.reset(tokens[1])
        _lease_wait.reset(tokens[0])


def lanes_active() -> bool:
    if parse_lanes_mode() != "on":
        return False
    governor = _resource_governor
    return governor is not None and getattr(governor, "lanes", None) is not None


def conversion_weight(content: bytes | str, plan: LanePlan) -> int:
    """Lease units for one conversion. The bytes decide, not the name; a PDF's 3 units are
    capped at ``lanes - 1`` (at least 1) so a small plan keeps lanes for the other conversions.
    A ``str`` is the path of the file."""
    return docling_pdf_weight(plan) if _head(content) == b"%PDF-" else DOCLING_OTHER_WEIGHT


def _lane_mode() -> str | None:
    """``"thread"`` or ``"executor"`` when conversions take a lease, None for the legacy code.

    An explicit ``LOCAL_DOCLING_PARSE_WORKERS`` above 1 is a private pool the operator
    asked for: no lease. ``auto`` is an executor of ``(plan.lanes - 1) // 3`` children
    when that is at least 2; the shipped value 1 is the leased thread path.
    """
    if not lanes_active():
        return None
    if explicit_setting(DOCLING_WORKERS_ENV) is not None:
        return None
    if docling_auto() and docling_auto_width(_resource_governor.lanes.plan) >= 2:  # type: ignore[union-attr]
        return "executor"
    return "thread"


class _Leases:
    """The leases held by conversions in this process, for ``/health``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: dict[int, tuple[int, float]] = {}

    def add(self, key: int, weight: int) -> None:
        with self._lock:
            self._held[key] = (weight, time.monotonic())

    def drop(self, key: int) -> None:
        with self._lock:
            self._held.pop(key, None)

    def snapshot(self) -> tuple[int, int, float]:
        with self._lock:
            now = time.monotonic()
            return (
                len(self._held),
                sum(w for w, _ in self._held.values()),
                round(max((now - t for _, t in self._held.values()), default=0.0), 1),
            )


_leases = _Leases()


class _Held:
    """A lease released once, by whichever of the work ending and a cancelled start comes first."""

    def __init__(self, lease: object, weight: int) -> None:
        self._lease = lease
        self._key = id(self)
        _leases.add(self._key, weight)

    def release(self) -> None:
        _leases.drop(self._key)
        self._lease.release()  # type: ignore[attr-defined]


class _DoclingExecutor:
    """The ``auto`` executor: children start on demand and exit after ``idle`` seconds.

    One lock covers the in-flight count, creation and shutdown, so an idle shutdown
    cannot take the executor from under a submit.
    """

    def __init__(
        self,
        width: int,
        *,
        idle: float = AUTO_IDLE_SECONDS,
        tick: float = AUTO_IDLE_TICK_SECONDS,
        factory: Callable[[int], ProcessPoolExecutor] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.width = width
        self._idle, self._tick, self._clock = idle, tick, clock
        self._factory = factory or self._default_factory
        self._lock = threading.Lock()
        self._executor: ProcessPoolExecutor | None = None
        self._inflight = 0
        self._last_used = clock()
        self._stopped = threading.Event()
        self._timer: threading.Thread | None = None

    @staticmethod
    def _default_factory(width: int) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=width,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=start_housekeeping,
            initargs=(os.getpid(),),
        )

    def submit(self, fn: Callable[..., object], *args: object) -> Future:
        with self._lock:
            if self._stopped.is_set():
                raise RuntimeError("the Docling executor is shut down")
            if self._executor is None:
                self._executor = self._factory(self.width)
                self.killed = False
            if self._timer is None:
                self._timer = threading.Thread(target=self._run_timer, name="docling-idle", daemon=True)
                self._timer.start()
            self._inflight += 1
            self._last_used = self._clock()
            try:
                future = self._executor.submit(fn, *args)
            except BaseException:
                self._inflight -= 1
                raise
        future.add_done_callback(self._finished)
        return future

    def _finished(self, _future: Future) -> None:
        with self._lock:
            self._inflight -= 1
            self._last_used = self._clock()

    @contextlib.contextmanager
    def pinned(self) -> Iterator[bool]:
        """Keep the worker from being reaped (idle timer or the guard's reclaim) until the block ends; yields whether a
        worker is running now. A caller that skips asking for the worker's memory because one is warm must submit inside
        this block, or a reap between the check and the submit starts a new worker nobody priced."""
        with self._lock:
            self._inflight += 1
            warm = bool(getattr(self._executor, "_processes", None))
        try:
            yield warm
        finally:
            with self._lock:
                self._inflight -= 1
                self._last_used = self._clock()

    def _run_timer(self) -> None:
        while not self._stopped.wait(self._tick):
            self.reap_if_idle()

    def reap_if_idle(self, *, force: bool = False) -> bool:
        with self._lock:
            if self._executor is None or self._inflight > 0 or (not force and self._clock() - self._last_used < self._idle):
                return False
            executor, self._executor = self._executor, None
        # submit runs on the event loop and takes this lock; joining the old
        # children under it would stall the loop. The swap above is what keeps
        # a submit from reaching the executor being shut down.
        executor.shutdown(wait=True)
        return True

    killed = False

    def kill(self) -> None:
        """Stop the worker now, a conversion in it included (a request that was cancelled or ran out of time): a process,
        unlike a thread, can be stopped, so the memory the conversion held really comes back."""
        with self._lock:
            executor, self._executor = self._executor, None
            self.killed = True
        if executor is None:
            return
        for process in list((getattr(executor, "_processes", None) or {}).values()):
            with contextlib.suppress(Exception):
                process.terminate()
        executor.shutdown(wait=False, cancel_futures=True)

    def drop_broken(self) -> None:
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def children(self) -> int:
        with self._lock:
            return len(getattr(self._executor, "_processes", None) or ())

    def shutdown(self) -> None:
        self._stopped.set()
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


_auto_lock = threading.Lock()
_auto: list[_DoclingExecutor | None] = [None]  # a list so no global statement is needed


def _get_auto_executor(width: int) -> _DoclingExecutor:
    with _auto_lock:
        current = _auto[0]
        if current is None or current.width != width:
            current = _auto[0] = _DoclingExecutor(width)
        return current


def reap_recycled_docling_workers() -> int:
    """Stop the recycled conversion worker now if it is idle (the pod memory guard's reclaim). 1 if one was stopped."""
    executor = _auto[0]
    return 1 if executor is not None and executor.reap_if_idle(force=True) else 0


_recycled_slot: list[tuple[object, asyncio.Lock] | None] = [None]


def _recycled_lock() -> asyncio.Lock:
    """One conversion at a time reaches the recycled worker, so a request that waits for its turn has submitted nothing and
    can leave without touching another request's conversion (a one-worker pool also marks the next queued job as running)."""
    loop = asyncio.get_running_loop()
    held = _recycled_slot[0]
    if held is None or held[0] is not loop:
        held = _recycled_slot[0] = (loop, asyncio.Lock())
    return held[1]


async def _convert_recycled(processor: "DoclingProcessor", doc_name: str, raw: bytes, page_range: tuple[int, int] | None) -> DoclingDocument:
    async with _recycled_lock():
        executor = _get_auto_executor(1)
        with executor.pinned() as warm:
            await _ask_for_recycled_worker(processor, warm=warm)
            cf = executor.submit(run_and_release, _parse_document_in_worker, doc_name, raw, page_range)
        try:
            serialized_doc = await asyncio.wrap_future(cf)
        except asyncio.CancelledError:
            # The request ended (deadline, client gone) while its conversion ran: it is the only job in the pool, so stopping
            # the worker stops exactly that conversion, and the route's ticket and permit are released against free memory.
            if not cf.cancel():
                executor.kill()
            raise
        except BrokenProcessPool:
            if executor.killed:
                raise  # stopped on purpose by a cancel: not an out-of-memory kill, nothing to report
            processor.logger.warning("The recycled Docling worker broke while parsing '%s' (likely OOM-killed)", doc_name)
            executor.drop_broken()
            if _resource_governor is not None:
                _resource_governor.report_memory_incident("docling worker OOM-killed (BrokenProcessPool)")
            raise
    return DoclingDocument.model_validate_json(serialized_doc)


_worker_priced: contextvars.ContextVar[bool] = contextvars.ContextVar("docling_worker_priced", default=False)


@contextlib.contextmanager
def worker_priced_by_caller() -> Iterator[None]:
    """The caller's ticket already includes the recycled worker (DOCX and PPTX rows): do not ask for it again."""
    token = mark_worker_priced()
    try:
        yield
    finally:
        unmark_worker_priced(token)


def mark_worker_priced() -> contextvars.Token:
    """The parse route marks a request whose ticket was priced with the recycled worker in it; only the route knows."""
    return _worker_priced.set(True)


def unmark_worker_priced(token: contextvars.Token) -> None:
    with contextlib.suppress(ValueError):  # released from another context once a conversion still running ends
        _worker_priced.reset(token)


RECYCLED_WORKER_BYTES = 460 * 2**20


async def _ask_for_recycled_worker(processor: "DoclingProcessor", *, warm: bool) -> None:
    """Starting the worker costs 440 to 456 MiB: a Markdown, HTML or OCR-text conversion holds no ticket for it, so it asks
    the pod's memory guard (when one is bound to this request) before the worker starts. Alone in the pod and no room: it
    goes on (the document cannot be skipped) and says so; with other parses in flight: ``PodMemoryFull``, answered 429."""
    if _worker_priced.get() or warm:
        return
    from app.services.resource_governor.pod_memory import (
        FallbackDeclined,
        request_fallback_memory,
    )

    try:
        await request_fallback_memory(RECYCLED_WORKER_BYTES)
    except FallbackDeclined:
        processor.logger.warning("parse.recycled_worker_without_room: converting anyway, the pod holds only this parse")


def shutdown_docling_pool() -> bool:
    """Stop the ``auto`` executor (if one exists). Call before the governor closes.

    Does nothing for the legacy and explicit private pools, which keep their own exit.
    """
    with _auto_lock:
        executor, _auto[0] = _auto[0], None
    if executor is None:
        return False
    executor.shutdown()
    return True


def docling_lane_stats() -> dict[str, object]:
    """The ``docling`` block of the ``lanes`` health report."""
    held, weight, oldest = _leases.snapshot()
    mode = _lane_mode() if lanes_active() else None
    explicit = explicit_setting(DOCLING_WORKERS_ENV)
    executor = _auto[0]
    return {
        "leases_held": held,
        "weight_held": weight,
        "oldest_age_seconds": oldest,
        "mode": mode or ("private" if explicit is not None and lanes_active() else "off"),
        "width": executor.width if executor is not None else (explicit or 1),
        "children": executor.children() if executor is not None else 0,
    }


async def _parse_on_lanes(
    processor: "DoclingProcessor",
    mode: str,
    doc_name: str,
    content: bytes | BytesIO | SpoolHandle,
    page_range: tuple[int, int] | None,
) -> DoclingDocument:
    raw_content = await _job_input(doc_name, content)
    budget = _resource_governor.lanes  # type: ignore[union-attr]
    if isinstance(raw_content, str):  # a path: its first bytes are read off the loop
        weight = await asyncio.to_thread(conversion_weight, raw_content, budget.plan)
    else:
        weight = conversion_weight(raw_content, budget.plan)
    wait = _lease_wait.get()
    if wait is None:
        from app.modules.parsers.parse_pool_lanes import lane_wait_seconds

        wait = lane_wait_seconds()
    lease = _Held(
        await budget.acquire_async(cancelled=_lease_cancelled.get(), weight=weight, timeout=wait),
        weight,
    )
    # Each path ties the lease's release to the end of its work, and gives it back
    # itself when it fails before that work exists.
    if mode == "executor":
        return await _convert_in_executor(processor, lease, doc_name, raw_content, page_range)
    return await _convert_in_thread(processor, lease, doc_name, raw_content, page_range)


async def _convert_in_thread(
    processor: "DoclingProcessor", lease: _Held, doc_name: str, raw: bytes | str, page_range: tuple[int, int] | None
) -> DoclingDocument:
    try:
        await ensure_docling()
        source = _source_of(doc_name, raw)
    except BaseException:
        lease.release()
        raise
    kwargs: dict = {}
    if page_range is not None:
        kwargs["page_range"] = page_range
    state = threading.Lock()
    begun = skipped = False

    def job() -> object:
        nonlocal begun
        with state:
            if skipped:
                return None
            begun = True
        return _converter_for(doc_name, _head(raw), processor._converter).convert(source, **kwargs)

    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(None, job)
    except BaseException:
        lease.release()
        raise
    fut.add_done_callback(lambda _f: lease.release())
    try:
        conv_res: ConversionResult = await asyncio.shield(fut)
    except asyncio.CancelledError:
        # A conversion that has not started will not: free its lease now. One that
        # has keeps it until it ends (the callback), whatever happened to this awaiter.
        with state:
            if not begun:
                skipped = True
                lease.release()
        raise
    conv_res.input._backend.unload()
    if conv_res.status.value != SUCCESS_STATUS:
        raise DocumentProcessingError(
            f"Failed to parse document: {conv_res.status}",
            details={"status": str(conv_res.status)},
        )
    return conv_res.document


async def _convert_in_executor(
    processor: "DoclingProcessor", lease: _Held, doc_name: str, raw: bytes | str, page_range: tuple[int, int] | None
) -> DoclingDocument:
    executor = _get_auto_executor(docling_auto_width(_resource_governor.lanes.plan))  # type: ignore[union-attr]
    try:
        worker = _parse_document_file_in_worker if isinstance(raw, str) else _parse_document_in_worker
        cf = executor.submit(run_and_release, worker, doc_name, raw, page_range)
    except BaseException:
        lease.release()
        raise
    cf.add_done_callback(lambda _f: lease.release())
    try:
        serialized_doc = await asyncio.wrap_future(cf)
    except BrokenProcessPool:
        processor.logger.warning(
            "Docling executor broke while parsing '%s' (worker likely OOM-killed); recreating it",
            doc_name,
        )
        executor.drop_broken()
        if _resource_governor is not None:
            _resource_governor.report_memory_incident("docling worker OOM-killed (BrokenProcessPool)")
        raise
    return DoclingDocument.model_validate_json(serialized_doc)


class DoclingProcessor():
    # Set only to replace the shared converter on one instance; instances made without
    # ``__init__`` still read it.
    _converter: "DocumentConverter | None" = None

    def __init__(self, logger: logging.Logger, config: object) -> None:
        self.logger = logger
        self.config = config

    @property
    def converter(self) -> "DocumentConverter":
        """The shared converter, built on first use, unless one was set on this instance.
        Imports ``docling``: call it from a worker thread, or after ``await ensure_docling()``."""
        if self._converter is not None:
            return self._converter
        require_off_loop()
        return _get_converter()

    @converter.setter
    def converter(self, value: "DocumentConverter") -> None:
        self._converter = value

    async def parse_document(
        self,
        doc_name: str,
        content: bytes | BytesIO,
        page_range: tuple[int, int] | None = None,
        *,
        recycled: bool | None = None,
    ) -> DoclingDocument:
        """Parse document and return raw Docling result (no block conversion).

        Args:
            page_range: Optional 1-based inclusive (start, end) page range.
        """
        if (mode := _lane_mode()) is not None:
            return await _parse_on_lanes(self, mode, doc_name, content, page_range)
        raw_content = content.getvalue() if isinstance(content, BytesIO) else content
        if recycled is None:
            recycled = _recycled_default[0]
        if recycled and isinstance(raw_content, bytes):
            return await _convert_recycled(self, doc_name, raw_content, page_range)

        if LOCAL_DOCLING_PARSE_WORKERS > 1:
            loop = asyncio.get_running_loop()
            try:
                serialized_doc = await loop.run_in_executor(
                    _get_process_pool(),
                    run_and_release,
                    _parse_document_in_worker,
                    doc_name,
                    raw_content,
                    page_range,
                )
            except BrokenProcessPool:
                self.logger.warning(
                    "Docling process pool broke while parsing '%s' (worker "
                    "likely OOM-killed); recreating pool",
                    doc_name,
                )
                _get_process_pool.cache_clear()
                if _resource_governor is not None:
                    # Same rationale as pdf_rasterizer.py: a worker OOM-kill
                    # is proof of memory exhaustion the periodic sampler may
                    # not see for several seconds — react now instead of
                    # letting admission keep granting heavy-parse slots at
                    # the limit that just caused this kill.
                    _resource_governor.report_memory_incident(
                        "docling worker OOM-killed (BrokenProcessPool)"
                    )
                raise
            return DoclingDocument.model_validate_json(serialized_doc)

        await ensure_docling()
        # Loaded by now, so this import costs a dictionary lookup on the loop thread.
        from docling.datamodel.base_models import DocumentStream

        source = DocumentStream(name=doc_name, stream=BytesIO(raw_content))
        kwargs: dict = {}
        if page_range is not None:
            kwargs["page_range"] = page_range
        # The converter is built on first use, in the worker thread rather than here.
        conv_res: ConversionResult = await asyncio.to_thread(self._convert_in_process, source, kwargs)
        conv_res.input._backend.unload()
        if conv_res.status.value != SUCCESS_STATUS:
            raise DocumentProcessingError(
                f"Failed to parse document: {conv_res.status}",
                details={"status": str(conv_res.status)},
            )

        return conv_res.document

    async def warm_up(self) -> None:
        """Load the PDF models before the first parse (``DOCLING_PRELOAD_MODELS``)."""
        await ensure_docling()
        await asyncio.to_thread(warm_up_pdf_models)

    def _convert_in_process(self, source: object, kwargs: dict) -> "ConversionResult":
        name, head = _source_identity(source)
        return _converter_for(name, head, self._converter).convert(source, **kwargs)

    async def parse_spooled(
        self, doc_name: str, handle: SpoolHandle, page_range: tuple[int, int] | None = None
    ) -> DoclingDocument:
        """``parse_document`` of a record's spool file: the library reads the file by its path, and no copy of it is made
        here or in a job. The caller keeps the handle until this returns. A file system that cannot link the file
        under the document's extension reads it into bytes instead."""
        raw = await _job_input(doc_name, handle)
        if isinstance(raw, bytes):
            return await self.parse_document(doc_name, raw, page_range)
        if (mode := _lane_mode()) is not None:
            return await _parse_on_lanes(self, mode, doc_name, handle, page_range)
        if LOCAL_DOCLING_PARSE_WORKERS > 1:
            loop = asyncio.get_running_loop()
            try:
                serialized_doc = await loop.run_in_executor(
                    _get_process_pool(), run_and_release, _parse_document_file_in_worker, doc_name, raw, page_range
                )
            except BrokenProcessPool:
                self.logger.warning(
                    "Docling process pool broke while parsing '%s' (worker likely OOM-killed); recreating pool", doc_name
                )
                _get_process_pool.cache_clear()
                if _resource_governor is not None:
                    _resource_governor.report_memory_incident("docling worker OOM-killed (BrokenProcessPool)")
                raise
            return DoclingDocument.model_validate_json(serialized_doc)

        await ensure_docling()
        kwargs: dict = {}
        if page_range is not None:
            kwargs["page_range"] = page_range
        conv_res: ConversionResult = await asyncio.to_thread(self._convert_in_process, Path(raw), kwargs)
        conv_res.input._backend.unload()
        if conv_res.status.value != SUCCESS_STATUS:
            raise DocumentProcessingError(
                f"Failed to parse document: {conv_res.status}",
                details={"status": str(conv_res.status)},
            )
        return conv_res.document

    async def create_blocks(
        self,
        doc: DoclingDocument,
        page_number: int | None = None,
        skip_table_enrichment: bool = False,
    ) -> BlocksContainer:
        """Convert parsed Docling result to BlocksContainer.

        This is the second phase - involves LLM calls for table processing,
        unless skip_table_enrichment is set.
        """
        doc_to_blocks_converter = DoclingDocToBlocksConverter(logger=self.logger, config=self.config)
        return await doc_to_blocks_converter.convert(
            doc, page_number=page_number, skip_table_enrichment=skip_table_enrichment
        )

    def process_document(self) -> None:
        pass



