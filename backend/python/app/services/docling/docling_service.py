import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from docling_core.types.doc.document import DoclingDocument
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData
from starlette.types import Message

from app.api.middlewares.auth import authMiddleware, require_service_token
from app.capacity.admission import docling_demand, parse_class, reserve_or_adopt
from app.capacity.budget_policy import DOCLING_WEIGHT
from app.capacity.member_budget import AdmissionTimeout, Permit
from app.config.constants.service import TokenScopes
from app.core.org_context import spawn_detached, spawn_in_request
from app.modules.parsers.pdf.docling_processor import (
    DoclingProcessor,
    docling_worker_count,
    is_out_of_memory,
    lanes_active,
    lease_scope,
    models_state,
    pdfs_convert_in_worker_processes,
    preload_enabled,
    preload_seconds,
)
from app.services.docling import table_structure as table_model
from app.services.docling.table_structure_schema import (
    DEADLINE_HEADER,
    MAX_DEADLINE_MS,
    MAX_IMAGE_BYTES,
    TableRequestMeta,
    TableResponse,
)
from app.services.resource_governor import (
    ParseTier,
    ResourceGovernor,
    acquire_gate_with_backpressure,
    gate_pool,
    parse_cost,
)
from app.services.resource_governor.lanes import LaneWaitTimeout
from app.services.resource_governor.memory_domain import parse_admission_cap
from app.utils.env_config import env_choice
from app.utils.error_class import log_failure
from app.utils.lazy_heavy import ensure_docling
from app.utils.logger import create_logger
from app.utils.memory_release import release_freed_memory

logger = logging.getLogger(__name__)

PDF_PROCESSING_TIMEOUT_SECONDS = 40 * 60
PDF_PARSING_TIMEOUT_SECONDS = 40 * 60

# Docling only ever handles PDFs here — always the heavy tier — so requests
# share the same HEAVY_PARSE pool the Parsing Service gates, sized by this
# process's own governor (see docling_main.py's lifespan). Mirrors
# api/routes/parsing.py's constants; see admission.py for why the wait is
# split into a short warn threshold and a much longer give-up timeout.
DOCLING_QUEUE_WAIT_WARN_SECONDS = 5.0
# Deliberately much smaller than the Parsing Service's 120s: this wait sits
# in front of Docling's own PDF_PROCESSING_TIMEOUT_SECONDS (2400s) budget,
# and DoclingClient's request timeout only has a fixed margin over that (see
# services/docling/client.py) — a large admission wait here would eat
# directly into that margin instead of being "free" queuing time.
DOCLING_GATE_TIMEOUT_SECONDS = 30.0
DOCLING_BACKPRESSURE_RETRY_AFTER_SECONDS = 5


class ParseResponse(BaseModel):
    success: bool
    parse_result: str | None = None  # JSON-encoded document data
    error: str | None = None


class DoclingService:
    def __init__(self, config_service: object | None = None, logger: logging.Logger | None = None) -> None:
        self.logger = logger or create_logger(__name__)
        self.config_service = config_service
        self.processor = None

    async def initialize(self) -> None:
        """Initialize the service with configuration. A failure is raised; the code that starts the service logs it."""
        # Allow external wiring to provide config_service. If not provided,
        # skip initialization and let the caller wire it later.
        if not self.config_service:
            raise ValueError("Config service not provided")

        # This service exists to run Docling, so load it now rather than on the first
        # request (the processor itself imports it lazily).
        await ensure_docling()

        # Initialize DoclingProcessor
        self.processor = DoclingProcessor(
            logger=self.logger,
            config=self.config_service
        )

        await self._preload_models()
        self.logger.info("Docling service initialized")

    async def _preload_models(self) -> None:
        """Load the PDF models before the service answers, when ``DOCLING_PRELOAD_MODELS`` says so (a parse pod does): the
        pod's memory is then what the parsing service's guard reads, not what the first PDF will add. Bounded: past the
        deadline the service serves without them and says so in ``/health``; only a lack of memory stops it."""
        if not preload_enabled() or self.processor is None:
            return
        if docling_worker_count() > 1:
            self.logger.warning("DOCLING_PRELOAD_MODELS is ignored: DOCLING_UVICORN_WORKERS is above 1, each worker loads its own")
            return
        if pdfs_convert_in_worker_processes():
            self.logger.warning(
                "DOCLING_PRELOAD_MODELS is ignored: LOCAL_DOCLING_PARSE_WORKERS is above 1, each PDF worker loads its own"
            )
            return
        task = spawn_detached(self.processor.warm_up(), name="docling-preload")

        def _done(finished: asyncio.Future) -> None:
            if not finished.cancelled() and finished.exception() is not None:
                log_failure(self.logger, "docling.preload_failed", finished.exception(), include_error_text=False)

        task.add_done_callback(_done)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=preload_seconds())
        except TimeoutError:
            self.logger.error("docling.preload_failed reason=deadline seconds=%s", preload_seconds())
        except Exception as exc:  # only a lack of memory is fatal; the rest is reported by /health
            if is_out_of_memory(exc):
                raise

    async def parse_pdf_only(
        self,
        record_name: str,
        pdf_binary: bytes,
        page_range: tuple[int, int] | None = None,
    ) -> DoclingDocument:
        """Parse PDF and return DoclingDocument (no block creation, no LLM calls).

        Args:
            page_range: Optional 1-based inclusive (start, end) page range.
        """
        self.logger.info("Parsing PDF")
        if self.processor is None:
            raise RuntimeError("DoclingService not initialized: processor is None")

        doc = await self.processor.parse_document(
            record_name, pdf_binary, page_range=page_range
        )
        self.logger.info("Parsed PDF")
        return doc

    async def health_check(self) -> bool:
        """Check if the Docling service is healthy"""
        try:
            # Check if service is properly initialized
            if self.processor is None:
                self.logger.warning("DoclingService not initialized: processor is None")
                return False

            # Additional health checks can be added here
            # For now, just check if the processor exists
            return True
        except Exception as e:
            log_failure(self.logger, "docling.health_check_failed", e)
            return False


# Global service instance (to be set by the application wiring)
docling_service: DoclingService | None = None

def set_docling_service(service: DoclingService) -> None:
    """Wire an initialized DoclingService instance for the route handlers to use."""
    # Avoid using `global` assignment elsewhere; this function is the single writer
    globals()["docling_service"] = service


# Global resource governor (to be set by app.docling_main's lifespan). This
# module is mounted as a sub-app (see docling_main.py's app.mount("/", ...)),
# so it has its own FastAPI `app.state` distinct from the outer app's —
# the module-level singleton mirrors `docling_service` above for the same
# reason: route handlers here can't reach the outer app's state.
_resource_governor: ResourceGovernor | None = None


def set_resource_governor(governor: ResourceGovernor) -> None:
    """Wire an initialized ResourceGovernor for the route handlers to use."""
    globals()["_resource_governor"] = governor


async def _acquire_docling_gate(pdf_binary: bytes, message_id: str) -> tuple[bool, int]:
    """Acquire a HEAVY_PARSE permit sized to *pdf_binary*, if a governor has
    been wired. Returns ``(admitted, cost)`` — ``cost`` is 0 whenever no
    permit was actually taken (no governor configured, standalone/test runs
    that skip governor wiring, or the gate denied admission) so callers can
    release unconditionally without an extra guard: ``AdmissionGate.release``
    subtracts ``cost`` straight from ``in_use``, and a denied acquire never
    incremented it, so releasing a non-zero cost here would under-count
    in-flight work and let in more concurrent parses than the limit allows."""
    if _resource_governor is None:
        return True, 0
    cost = parse_cost(ParseTier.HEAVY, len(pdf_binary))
    pool = gate_pool(ParseTier.HEAVY)
    gate = _resource_governor.gate(pool)
    admitted = await acquire_gate_with_backpressure(
        gate, cost, ParseTier.HEAVY, message_id,
        logger=logger,
        log_prefix="docling",
        queue_wait_warn_seconds=DOCLING_QUEUE_WAIT_WARN_SECONDS,
        gate_timeout_seconds=DOCLING_GATE_TIMEOUT_SECONDS,
        cap=parse_admission_cap(_resource_governor, pool),
    )
    return admitted, (cost if admitted else 0)


def _release_docling_gate(cost: int) -> None:
    if _resource_governor is None or cost == 0:
        return
    _resource_governor.gate(gate_pool(ParseTier.HEAVY)).release(cost)


def _backpressure_response() -> JSONResponse:
    """Build the 429 backpressure response shared by the conversion routes.

    A raw ``JSONResponse`` (FastAPI allows any handler to return a
    ``Response`` directly, bypassing its declared ``response_model``) since
    none of ``ProcessResponse``/``ParseResponse`` model a structured error
    code — ``DoclingClient._post_with_retry`` only needs the status code and
    a parseable ``Retry-After`` header to treat this as backpressure rather
    than failure, independent of the body shape.
    """
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(DOCLING_BACKPRESSURE_RETRY_AFTER_SECONDS)},
        content={
            "success": False,
            "error": "PARSE_BACKPRESSURE: Docling service is at capacity; retry later.",
        },
    )

# FastAPI app
app = FastAPI(
    title="Docling Processing Service",
    description="Microservice for PDF parsing using Docling",
    version="1.0.0"
)


@app.on_event("startup")
async def startup_event() -> None:
    """Initialize the service on startup when running this module standalone.
    When mounted by an external app (e.g., app.docling_main), the external app
    should wire and initialize the service via set_docling_service().
    """
    if docling_service is None:
        # If not wired by external app yet, skip initialization quietly
        return
    if getattr(docling_service, "processor", None) is None:
        await docling_service.initialize()


@app.get("/health")
async def health_check() -> dict[str, Any]:
    """Health check endpoint"""
    now = time.monotonic()
    return {
        "status": "healthy",
        "service": "docling",
        **models_state(),
        # A conversion that outlives its caller's timeout keeps its permit; a
        # growing age here is how a hung one shows up.
        "parse_tasks_in_flight": len(_parse_tasks),
        "oldest_parse_age_seconds": round(max((now - t for t in _parse_tasks.values()), default=0.0), 1),
    }


def serialize_docling_doc(doc: DoclingDocument) -> str:
    """Serialize DoclingDocument to JSON string."""
    try:
        return doc.model_dump_json()
    except Exception as e:
        raise TypeError(f"Failed to serialize DoclingDocument: {e}") from e


require_parse_token = require_service_token(TokenScopes.DOCUMENT_PARSE)


# The parsing service's token, as on its own parse route: refused before any conversion starts.
@app.post(
    "/parse-pdf",
    response_model=ParseResponse,
    dependencies=[Depends(authMiddleware), Depends(require_parse_token)],
)
async def parse_pdf_endpoint(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    record_name: str = Form(...),
    start_page: int | None = Form(default=None),
    end_page: int | None = Form(default=None),
    x_parse_class: str | None = Header(default=None),
) -> ParseResponse | JSONResponse:
    """Parse PDF document (phase 1 - no block creation, no LLM calls)"""
    # After the response is sent: until then the serialized document is still held.
    background_tasks.add_task(release_freed_memory)
    cost = 0
    handed_off = False
    member_permit = None
    try:
        pdf_binary = await file.read()
        admitted, cost = await _acquire_docling_gate(pdf_binary, record_name)
        if not admitted:
            return _backpressure_response()
        # PIPESHUB_CAPACITY_PROFILE=auto only: this service runs the conversion, so it reserves it, once,
        # with the class the caller sent. The indexing caller holds no tokens while it waits on this call.
        try:
            member_permit = await reserve_or_adopt(
                None, docling_demand(parse_class(x_parse_class)), deadline_s=DOCLING_GATE_TIMEOUT_SECONDS
            )
        except AdmissionTimeout:
            return _backpressure_response()

        service = docling_service
        if service is None:
            raise HTTPException(status_code=500, detail="Docling service not available")

        page_range = None
        if start_page is not None and end_page is not None:
            page_range = (start_page, end_page)

        # The conversion runs in a thread or worker process that a timeout or a
        # client disconnect cannot stop. The task owns the permit and returns
        # it only once the conversion and the serialization (both hold the
        # document) have ended; the caller is answered at its deadline without
        # cancelling the task.
        abandon = asyncio.Event()
        parse_task = spawn_in_request(
            _parse_holding_gate(service, record_name, pdf_binary, page_range, cost, abandon, member_permit),
            name=f"docling-parse:{record_name}",
        )
        handed_off = True
        _parse_tasks[parse_task] = time.monotonic()
        parse_task.add_done_callback(_parse_task_done)
        try:
            serialized_result = await asyncio.wait_for(
                asyncio.shield(parse_task), timeout=PDF_PARSING_TIMEOUT_SECONDS
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            # A parse that itself raised TimeoutError is already done and reported
            # here; only a task still running is left without a caller.
            if not parse_task.done():
                _abandoned.add(parse_task)
                abandon.set()
            raise

        return ParseResponse(
            success=True,
            parse_result=serialized_result
        )

    except asyncio.TimeoutError:
        return _parse_failure_response(
            "PARSE_TIMEOUT",
            f"Parsing timed out after {PDF_PARSING_TIMEOUT_SECONDS} seconds",
        )
    except HTTPException:
        raise
    except LaneWaitTimeout:
        # No CPU lane became free in time: the same retryable answer as a full gate. The
        # task has already returned the permit.
        return _backpressure_response()
    except Exception as exc:
        # Logged here once, without text: Docling's errors quote the file name and the document.
        log_failure(logger, "docling.parse_failed", exc, include_error_text=False)
        return _parse_failure_response("PARSE_FAILED", "Parsing failed")
    finally:
        if not handed_off:
            _release_docling_gate(cost)
            if member_permit is not None:
                member_permit.release()


# Strong references (the loop keeps only weak ones, and a parse abandoned by
# its caller still has to run to the end), with each task's start time.
_parse_tasks: dict[asyncio.Task, float] = {}
# Tasks whose caller timed out or was cancelled: nobody else will report them.
_abandoned: set[asyncio.Task] = set()


def _parse_task_done(task: asyncio.Task) -> None:
    _parse_tasks.pop(task, None)
    abandoned = task in _abandoned
    _abandoned.discard(task)
    if abandoned and not task.cancelled() and task.exception() is not None:
        log_failure(
            logger, "docling.parse_failed", task.exception(), level=logging.WARNING, include_error_text=False,
            reason="abandoned",
        )


async def _parse_holding_gate(
    service: DoclingService,
    record_name: str,
    pdf_binary: bytes,
    page_range: tuple[int, int] | None,
    cost: int,
    abandon: asyncio.Event | None = None,
    member_permit: Permit | None = None,
) -> str:
    try:
        if abandon is not None and lanes_active():
            # A conversion nobody will read does not take a lane; one that started runs on.
            with lease_scope(DOCLING_GATE_TIMEOUT_SECONDS, abandon.is_set):
                doc = await service.parse_pdf_only(record_name, pdf_binary, page_range=page_range)
        else:
            doc = await service.parse_pdf_only(record_name, pdf_binary, page_range=page_range)
        return await asyncio.to_thread(serialize_docling_doc, doc)
    finally:
        _release_docling_gate(cost)
        if member_permit is not None:
            member_permit.release()


def _parse_failure_response(error_code: str, error: str) -> JSONResponse:
    """A failed parse as a 422 rather than a 200 with ``success: false``.

    422, not 5xx: a timeout or parse error is a property of the document, so
    BaseServiceClient must neither retry it (a retry re-runs the full
    40-minute budget) nor count it against the circuit breaker.
    """
    return JSONResponse(
        status_code=422,
        content={"success": False, "error": error, "errorCode": error_code},
    )


@contextlib.asynccontextmanager
async def _table_permit(wait_s: float, threads: int = 1) -> AsyncIterator[int]:
    """HEAVY_PARSE permits for one table and, under the capacity profile, one member reservation; yields the threads the
    table may run with.

    A permit is a core's worth of heavy parsing, so a table asking for *threads* takes that many permits, at most the
    gate's limit, and runs with the threads its permits cover: lent threads never oversubscribe the host.

    Taken only once the request holds the model's turn (``run_tables``), so a request queued for the model holds nothing;
    the permit is held for the table's own run, at most its time bound, and one table at a time per process. Both waits
    are one bounded wait: *wait_s* is what is left of the caller's deadline."""
    wait = max(0.0, min(wait_s, MAX_DEADLINE_MS / 1000))
    cost = 0
    granted = max(1, threads)
    member_permit = None
    start = time.monotonic()
    try:
        if _resource_governor is not None:
            gate = _resource_governor.gate(gate_pool(ParseTier.HEAVY))
            cap = parse_admission_cap(_resource_governor, gate_pool(ParseTier.HEAVY))
            granted = max(1, min(granted, gate.limit if cap is None else cap))
            admitted = await acquire_gate_with_backpressure(
                gate, granted, ParseTier.HEAVY, "table-structure",
                logger=logger, log_prefix="docling-table",
                queue_wait_warn_seconds=DOCLING_QUEUE_WAIT_WARN_SECONDS, gate_timeout_seconds=wait,
                cap=cap,
            )
            if not admitted:
                raise table_model.Busy
            cost = granted
        try:
            member_permit = await reserve_or_adopt(
                # charged for the threads the table runs with, not the fixed weight of a whole-document parse
                None, dataclasses.replace(docling_demand(parse_class(None)), cpu=max(DOCLING_WEIGHT, granted)),
                deadline_s=max(0.0, wait - (time.monotonic() - start)),
            )
        except AdmissionTimeout as exc:
            raise table_model.Busy from exc
        yield granted
    finally:
        _release_docling_gate(cost)
        if member_permit is not None:
            member_permit.release()


def _table_error(status_code: int, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, headers=headers, content={"success": False, "errorCode": code})


# The images, the meta field at the multipart parser's part limit and the part headers and boundaries.
_TABLE_BODY_LIMIT = MAX_IMAGE_BYTES + 1024 * 1024 + 64 * 1024


class _TableBodyTooLarge(Exception):
    pass


def _table_body_limited(request: Request) -> Request:
    """*request* with a body that ends in ``_TableBodyTooLarge`` once it passes ``_TABLE_BODY_LIMIT``: the multipart
    parser spools every part, referenced or not, before the route reads any of them."""
    seen = 0

    async def receive() -> Message:
        nonlocal seen
        message = await request.receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > _TABLE_BODY_LIMIT:
                raise _TableBodyTooLarge
        return message

    return Request(request.scope, receive)


# Checked as route dependencies, before the handler reads the multipart body or a table takes a permit.
@app.post(
    "/table-structure",
    response_model=TableResponse,
    dependencies=[Depends(authMiddleware), Depends(require_parse_token)],
)
async def table_structure_endpoint(
    request: Request,
    x_table_deadline_ms: int | None = Header(default=None, alias=DEADLINE_HEADER),
) -> TableResponse | JSONResponse:
    """Structure of the tables of one request: cell spans and the ids of the caller's own words, never text."""
    arrived = time.monotonic()
    if env_choice("PDF_DOCLING_TABLE_MODE", "accurate", ("accurate", "fast")) != "accurate":
        return _table_error(409, "mode_not_supported")
    try:
        if int(request.headers.get("content-length") or 0) > _TABLE_BODY_LIMIT:
            return _table_error(422, "invalid_request")
    except ValueError:
        return _table_error(422, "invalid_request")
    try:
        form = await _table_body_limited(request).form()
    except _TableBodyTooLarge:
        return _table_error(422, "invalid_request")
    try:
        read = await _read_table_form(form)
    finally:
        # The spooled parts go before inference, which can run for minutes.
        await form.close()
    if isinstance(read, JSONResponse):
        return read
    meta, images = read
    wait_ms = MAX_DEADLINE_MS if x_table_deadline_ms is None else max(0, min(x_table_deadline_ms, MAX_DEADLINE_MS))
    results, refused = await table_model.run_tables(
        meta, images, table_model.get_supervisor(), _table_permit,
        deadline=arrived + wait_ms / 1000, disconnected=request.is_disconnected,
    )
    if refused is not None:
        return _table_error(429, refused, {"Retry-After": str(DOCLING_BACKPRESSURE_RETRY_AFTER_SECONDS)})
    return TableResponse(tables=results, model=table_model.get_supervisor().model_info)


async def _read_table_form(form: FormData) -> tuple[TableRequestMeta, dict[str, bytes]] | JSONResponse:
    """The request's tables and their images, or the 422 that refuses them."""
    raw_meta = form.get("meta")
    if not isinstance(raw_meta, str):
        return _table_error(422, "invalid_request")
    try:
        meta = TableRequestMeta.model_validate_json(raw_meta)
    except ValidationError:
        return _table_error(422, "invalid_request")
    images: dict[str, bytes] = {}
    total = 0
    for spec in meta.tables:
        part = form.get(spec.image)
        if part is None or isinstance(part, str):
            return _table_error(422, "invalid_request")
        # one byte past what is left of the budget is enough to refuse it, without reading a large part in full
        data = await part.read(MAX_IMAGE_BYTES - total + 1)
        total += len(data)
        if total > MAX_IMAGE_BYTES:
            return _table_error(422, "invalid_request")
        images[spec.image] = data
    return meta, images
