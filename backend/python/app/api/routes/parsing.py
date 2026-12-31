"""Parsing Service HTTP API routes.

Endpoints
---------
POST /api/v1/parse
    Parse a file into blocks (or a raw parsed document for Docling-backed
    providers, which defer block construction to the caller). File content is
    sent as multipart form-data (field: ``file``). Metadata fields are passed
    as form fields.

GET  /api/v1/parse/providers
    List registered providers per format key.

GET  /health
    Standard health probe (defined in parsing_main.py but kept here for ref).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import JSONResponse

from app.api.middlewares.auth import (
    authMiddleware,
    require_service_token,
    service_token_org,
)
from app.config import file_types
from app.config.constants.service import TokenScopes
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    MultimodalModelNotConfiguredError,
    PasswordProtectedError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.modules.parsers.code_parser.lang_config import LANGUAGES
from app.modules.parsers.encryption import raise_if_password_protected_office
from app.modules.parsers.parse_pool import ParseAbandonedError
from app.modules.parsers.pdf.docling_processor import (
    mark_worker_priced,
    unmark_worker_priced,
)
from app.modules.pipeline.fingerprint import content_revision
from app.services.docling.client import DoclingNotServing
from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout
from app.services.model_identity.propagation import scope_from_claims
from app.services.model_identity.workload import Workload
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache import locks as lock_limits
from app.services.paid_cache.access import (
    abandon_run,
    ambient_identity,
    claim_refresh,
    complete_run,
    start_run,
)
from app.services.paid_cache.orphan import (
    OrphanFields,
    RecordGone,
    bind_guard,
    guard_from_request,
    orphan_check_enabled,
)
from app.services.paid_calls.context import RemoteRecord, bound_remote_record
from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCallsLeaves,
    PaidCallsUnavailable,
    PaidCeilingExceeded,
    RunOutcome,
)
from app.services.paid_calls.paths import open_remote_record
from app.services.paid_calls.tripwire import PaidCallOutsideCore, in_process_paid_calls
from app.services.parsing.drain import until_drain_deadline
from app.services.parsing.interface import (
    AI_SETTINGS_UNAVAILABLE_REASON,
    DOCLING_UNAVAILABLE_REASON,
    ParseError,
    ParseErrorCode,
    ParserProvider,
    UnreadableFileError,
)
from app.services.parsing.load import (
    parse_load,
    parsing_max_concurrent,
    stuck_conversions,
)
from app.services.parsing.providers.smart_pdf_parser import (
    bind_pdf_look,
    unbind_pdf_look,
)
from app.services.parsing.registry import ParserRegistry
from app.services.parsing.text_fallback import (
    TEXT_FALLBACK_FORMATS,
    is_content_rejection,
    note_parse,
    read_as_text,
    text_fallback_stats,
)
from app.services.parsing.thread_work import ThreadWork, track
from app.services.resource_governor import (
    acquire_gate_with_backpressure,
    gate_pool,
    parse_cost,
    reader_tier,
)
from app.services.resource_governor.kinds import (
    EXCESS_WAIT_SECONDS,
    parse_format_kind,
    permit_excess_bytes,
)
from app.services.resource_governor.lanes import LaneWaitTimeout
from app.services.resource_governor.memory_domain import (
    parse_admission_cap,
    reset_permit_covers,
    set_permit_covers,
    stamp_admitted_here,
)
from app.services.resource_governor.models import ParseTier
from app.services.resource_governor.org_share import OrgShare, max_org_share
from app.services.resource_governor.pod_footprint import prices_recycled_worker
from app.services.resource_governor.pod_memory import (
    Full,
    Mode,
    NeverFits,
    PodMemoryFull,
    PodMemoryGuard,
    PodMemoryTooSmall,
    Ticket,
    UnguardedParse,
    bind_fallback_memory,
    bind_text_route_price,
    unbind_fallback_memory,
    unbind_text_route_price,
)
from app.services.resource_governor.policy import INDEX_LIGHT_WORKING_SET_GB
from app.utils.error_class import already_logged, classify_error, level_for, log_failure
from app.utils.llm import LLMUnavailableError
from app.utils.logging_fields import log_event
from app.utils.request_context import current_display_id
from app.utils.semaphore_logger import SemaphoreLogger
from app.utils.table_row_memory import (
    MAX_SENT_ROW_BYTES,
    PreviousRows,
    decode_stored_tables,
    end_previous_rows,
    offer_previous_rows,
)
from app.utils.user_errors import SCANNED_DOCUMENT_NEEDS_OCR

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextvars import Token

logger = logging.getLogger(__name__)

require_parse_token = require_service_token(TokenScopes.DOCUMENT_PARSE)

# On the router, not the app, so the checks hold wherever this router is included.
router = APIRouter(
    prefix="/api/v1/parse",
    tags=["parsing"],
    dependencies=[Depends(authMiddleware), Depends(require_parse_token)],
)

# How long a request will wait for a parsing slot before it's reported as
# "saturated" (still waiting) and, ultimately, before the gate gives up and
# returns 429 — see PARSE_GATE_TIMEOUT_SECONDS below.
PARSE_QUEUE_WAIT_WARN_SECONDS = 10.0
# Total time a request may wait for a free slot before the gate responds 429
# backpressure. Generous relative to the old 30s: the indexing consumer's
# record-level timeout is 1800s with auto-renewed leases, so a record that
# waits this long in the parsing queue and eventually gets a slot is far
# cheaper than one that gets shed and has to re-enter the whole pipeline.
PARSE_GATE_TIMEOUT_SECONDS = 120.0
# Suggested client backoff before its next backpressured attempt — see
# ParsingClient/base_client's Retry-After handling (services/base_client.py).
PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS = 5
# Parses slower than this are logged as an outlier so pathological documents
# are identifiable without turning on debug logging. Large PDFs (OCR/VLM
# heavy documents) can legitimately take several minutes, so this is set
# well above typical large-document parse times, not just above the median.
SLOW_PARSE_WARN_SECONDS = 300.0
# Per pool, one org holds at most this share while another org wants the pool (S-4).
_ORG_SHARE = OrgShare(max_org_share())

# Why parse requests were refused with a 429, cumulative since start, per tier. No caller is
# recorded. Counted on the request path, read from the health endpoint's thread.
_REJECTION_REASONS = ("gate_timeout", "over_share", "memory_excess", "lane_timeout", "parse_pool", "pod_memory")
_rejected_lock = threading.Lock()
_rejected: dict[str, dict[str, int]] = {
    tier.value: dict.fromkeys(_REJECTION_REASONS, 0) for tier in ParseTier
}


class _StageDeadlineExceeded(Exception):
    """The parse ran longer than the stage deadline (not any other timeout raised inside the parser)."""

    def __init__(self, limit_s: float) -> None:
        super().__init__(limit_s)
        self.limit_s = limit_s


# Verdicts, stops and waits that say nothing about the file's content (a pod with no memory now answers 429).
_NOT_A_REJECTION = (
    PasswordProtectedError, MultimodalModelNotConfiguredError, RecordGone, DoclingNotServing, LaneWaitTimeout,
    PodMemoryFull, PodMemoryTooSmall,
)


async def _parse_or_read_as_text(
    registry: ParserRegistry, parser: Any, content: bytes, record_name: str,  # noqa: ANN401
    config: dict[str, Any], *, fmt: str | None, extension: str, provider: ParserProvider,
) -> Any:  # noqa: ANN401
    """``parser.parse``; a typed parser's rejection of a text file's content reads it as plain text instead.

    Only a parser's own refusal of the content counts (``is_content_rejection``). Empty, unsupported and password
    verdicts, a parse worker's stop, MemoryError, timeouts and waits keep their answers, and so does the parser's
    error when the bytes are not text.
    """
    note_parse(fmt)
    try:
        return await parser.parse(content, record_name, config)
    except Exception as exc:
        if fmt not in TEXT_FALLBACK_FORMATS or not is_content_rejection(exc, never=_NOT_A_REJECTION):
            raise
        if fmt == "eml" and not isinstance(exc, UnreadableFileError):
            raise  # a mail whose page the HTML reader could not take: its source holds its encoded attachments
        rejection = exc
    text = await read_as_text(
        content, record_name, fmt=str(fmt), extension=extension, provider=provider, rejection=rejection,
    )
    if text is None:
        raise rejection
    return text


#: A conversion still running this long after its parse ended is logged (with its age) at every tick.
THREAD_OVERRUN_WARN_SECONDS = 30.0
#: How often a held admission is re-reported and the stuck-conversion gauges refreshed.
STUCK_TICK_SECONDS = 30.0

#: Held admissions are counted on the parsing service's ``/metrics`` (``pipeshub_parse_stuck_*``).


def _release_when_work_ends(release: Any, work: ThreadWork, deadline_at: float, record_name: str) -> None:  # noqa: ANN401
    """Keep the gate permit and the memory reservation until the conversion's threads return, then free them once.

    The 504 has been answered, but the cancelled parse may still be running in a thread on the memory those stand
    for; releasing them now would admit the next parse beside it. The release runs on the event loop. While it is
    held, every tick logs the age and the stuck-conversion gauges say how many and how old.
    """
    loop = asyncio.get_running_loop()
    done = threading.Event()
    token = id(done)
    logger.warning(
        "Parse ended with %d conversion(s) still running in threads; the permit is held until they return",
        work.running(),
    )
    stuck_conversions().add(token, deadline_at)

    def tick() -> None:
        if done.is_set():
            return
        age = time.monotonic() - deadline_at
        if age > THREAD_OVERRUN_WARN_SECONDS:
            logger.warning("A conversion for '%s' still runs %.0f s after its parse; its permit is held", record_name, age)
        loop.call_later(STUCK_TICK_SECONDS, tick)

    loop.call_later(STUCK_TICK_SECONDS, tick)

    def free() -> None:
        if done.is_set():
            return
        done.set()
        stuck_conversions().remove(token)
        over = time.monotonic() - deadline_at
        if over > THREAD_OVERRUN_WARN_SECONDS:
            logger.warning("A conversion for '%s' ended %.0f s after its parse", record_name, over)
        release()

    def hop_to_loop() -> None:
        # Runs on the thread that finished last. A loop that is already closed means the process is stopping: the
        # release has nothing left to free and is dropped quietly.
        if loop.is_closed():
            stuck_conversions().remove(token)
            return
        try:
            loop.call_soon_threadsafe(free)
        except RuntimeError:
            stuck_conversions().remove(token)

    work.when_idle(hop_to_loop)



@contextlib.contextmanager
def _record_paid_calls(remote: RemoteRecord | None) -> Iterator[None]:
    """The parse under its record's paid-call path: the core's (ambient to the parsers), or this process's own, which
    lifts the tripwire for the record."""
    with bound_remote_record(remote) if remote is not None else in_process_paid_calls():
        yield


async def _close_paid_run(remote: RemoteRecord | None, paid_run: Any, outcome: RunOutcome, request: Request) -> None:  # noqa: ANN401
    if remote is not None:
        await remote.paid.close_run(remote.run, outcome)
        await remote.paid.aclose()  # type: ignore[attr-defined]
    elif outcome is RunOutcome.COMPLETED:
        await complete_run(paid_run, _config_service(request), logger)
    else:
        await abandon_run(paid_run, _config_service(request), logger)



def _paid_calls_error_response(exc: BaseException, record_name: str, message_id: str) -> JSONResponse:
    """The answer for an error of the paid-call interface. The endpoint being unavailable is a wait, answered
    like a provider outage (424, ``PARSE_BACKPRESSURE``: not a 5xx, which the client counts against its breaker, and not a
    new code, which an older client reads as a verdict). The others are facts about this record or this build."""
    if isinstance(exc, PaidCallsUnavailable):
        logger.warning("Parse deferred: record='%s' the paid-call endpoint is unavailable", record_name)
        return JSONResponse(
            status_code=status.HTTP_424_FAILED_DEPENDENCY,
            headers={"Retry-After": str(max(1, round(exc.retry_after or PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)))},
            content={
                "success": False,
                "error": {
                    "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                    "message": "The paid-call endpoint is unavailable; retry later",
                    "details": {"requestId": message_id, "reason": "paid_calls_unavailable"},
                },
            },
        )
    reason = (
        "paid_ceiling" if isinstance(exc, PaidCeilingExceeded)
        else "paid_call_refused" if isinstance(exc, PaidCallRefused)
        else "paid_call_outside_core"
    )
    logger.warning("Parse stopped: record='%s' reason=%s", record_name, reason)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.PARSE_FAILED.value,
                "message": "Parsing was stopped by a paid-call refusal that a retry would repeat",
                "details": {"requestId": message_id, "reason": reason},
            },
        },
    )


_budget_mismatch_logged: set[tuple[float, float]] = set()


def _warn_if_budget_differs(sent: float | None, extension: str, mime_type: str | None) -> None:
    """One warning per pair when the caller's record budget is not this service's own (the settings drifted)."""
    from app.services.messaging.config import messaging_env

    raw = sent
    sent = lock_limits.valid_record_budget(sent)
    if sent is None:                       # absent or unusable: the service's own settings apply, nothing to compare
        if isinstance(raw, int | float) and not isinstance(raw, bool) and raw == raw and raw > lock_limits.MAX_RECORD_BUDGET_S:
            logger.warning(
                "The caller's record budget (%.0f s) is above the %.0f s this service accepts (the open-manifest "
                "protection window less a margin); this service's own settings apply.", raw, lock_limits.MAX_RECORD_BUDGET_S,
            )
        return
    own = messaging_env.record_processing_timeout_for(extension, mime_type)
    if abs(own - sent) > 1.0 and (round(sent), round(own)) not in _budget_mismatch_logged:
        _budget_mismatch_logged.add((round(sent), round(own)))
        logger.warning(
            "The caller's record budget (%.0f s) differs from this service's (%.0f s); the caller's is used. "
            "Set RECORD_PROCESSING_TIMEOUT and PDF_RECORD_PROCESSING_TIMEOUT alike on both.", sent, own,
        )


def _count_rejection(tier: ParseTier, reason: str) -> None:
    with _rejected_lock:
        _rejected[tier.value][reason] += 1


def parse_admission_stats() -> dict[str, Any]:
    """Parse requests refused with a 429, by tier and reason, for the health endpoint."""
    with _rejected_lock:
        rejected = {tier: dict(reasons) for tier, reasons in _rejected.items()}
    return {"rejected": rejected, "text_fallbacks": text_fallback_stats()}


def _config_service(request: Request) -> Any:  # noqa: ANN401
    container = getattr(request.app, "container", None)
    return container.config_service() if container is not None else None


def _get_registry(request: Request) -> ParserRegistry:
    """Pull the ParserRegistry from FastAPI app state."""
    registry: ParserRegistry = request.app.state.parser_registry
    return registry


# ---------------------------------------------------------------------------
# POST /api/v1/parse
# ---------------------------------------------------------------------------


class _PdfPricing(NamedTuple):
    pages: int | None = None
    route: str | None = None
    token: Token | None = None
    needs_ocr: bool = False  # the look sent it to OCR: priced by its text route, measured only once that route runs
    password_error: PasswordProtectedError | None = None  # the look's verdict: the request answers PASSWORD_REQUIRED, nothing is priced or parsed
    timed_out: bool = False  # the look outlived the stage deadline: the request answers 504


async def _pdf_pricing(
    registry: ParserRegistry, mime_type: str, extension: str, provider: ParserProvider, fmt: str | None, content: bytes,
    guard: PodMemoryGuard, deadline_s: float,
) -> _PdfPricing:
    """The page count and route the guard prices a PDF by, and the token that carries them to the parse.

    The resolved parser looks at the file once (``SmartPDFParser.look``: pdfplumber's count); the look is bound for the
    parse, which routes on that same count, so the guard prices the parser that runs. The parse would take the look
    anyway: observe mode does nothing base does not. The look counts against the stage deadline (*deadline_s*), as it
    did inside the parse. Nothing is priced when the guard is off, the file is not a PDF, or the parser does not say
    (the footprint's default route applies). A PDF the look sends to OCR carries ``needs_ocr``: it keeps its text
    route's price, which the guard takes as measured only when OCR declines and that route runs.
    """
    if guard.mode is Mode.OFF or fmt != "pdf":
        return _PdfPricing()
    try:
        parser = registry.resolve(mime_type, extension, provider)
    except ParseError:
        return _PdfPricing()  # the parse answers the missing parser itself
    look_at, route_of = getattr(parser, "look", None), getattr(parser, "pdf_route", None)
    if not callable(look_at) or not callable(route_of):
        return _PdfPricing()
    try:
        async with asyncio.timeout(deadline_s):
            look = await look_at(content)
    except TimeoutError:
        return _PdfPricing(timed_out=True)
    except PasswordProtectedError as exc:
        return _PdfPricing(password_error=exc)
    except Exception:  # an unreadable file is priced as an unknown count; the parse answers it
        return _PdfPricing()
    route = route_of(len(content), look.page_count)
    return _PdfPricing(
        look.page_count, route if isinstance(route, str) else None, bind_pdf_look(content, look),
        needs_ocr=look.needs_ocr,
    )


def _stage_deadline_response(record_name: str, provider: ParserProvider, limit_s: float, message_id: str) -> JSONResponse:
    logger.warning("Parse stopped: record='%s' provider=%s ran longer than %s s", record_name, provider.value, limit_s)
    return JSONResponse(
        status_code=status.HTTP_504_GATEWAY_TIMEOUT,
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.PARSE_FAILED.value,
                "message": "Parsing took longer than the service allows",
                "details": {"requestId": message_id},
            },
        },
    )


def _count_pool_rejection(pool: str, reason: str) -> None:
    with _rejected_lock:
        _rejected["heavy" if pool.startswith("heavy") else "light"][reason] += 1


def _password_required_response(record_name: str, provider: object, exc: PasswordProtectedError) -> JSONResponse:
    """422 PASSWORD_REQUIRED: a fact about the file, like every ParseError, never retried."""
    logger.warning(
        "Parse refused: record='%s' provider=%s code=%s",
        record_name, getattr(provider, "value", provider), ParseErrorCode.PASSWORD_REQUIRED.value,
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "success": False,
            "error": ParseError(ParseErrorCode.PASSWORD_REQUIRED, exc.message, exc.details).to_dict(),
        },
    )


def _pod_full_response(full: Full) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                "message": "Parsing service is at capacity; retry later.",
                "details": {
                    "reason": "pod_memory", "needed_bytes": full.needed_bytes,
                    "occupied_bytes": full.occupied_bytes, "limit_bytes": full.limit_bytes,
                },
            },
        },
    )


def _pod_too_small_response(refusal: NeverFits) -> JSONResponse:
    gib = -(-refusal.min_limit_bytes // 2**30)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.POD_MEMORY_TOO_SMALL.value,
                "message": "The parsing service does not have enough memory for this file.",
                "details": {
                    "user_reason": (
                        "This server does not have enough memory to read this kind of file. "
                        f"Ask your administrator to give the parsing service at least {gib} GiB."
                    ),
                    "limit_bytes": refusal.limit_bytes,
                    "min_limit_bytes": refusal.min_limit_bytes,
                    "footprint_bytes": refusal.footprint_bytes,
                },
            },
        },
    )


def _saturated_response(max_concurrent: int | None) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                "message": "Parsing service is at capacity; retry later.",
                "details": {"reason": "max_concurrent", "limit": max_concurrent},
            },
        },
    )


@router.post("", summary="Parse a file into a BlocksContainer")
async def parse_file(
    request: Request,
    file: Annotated[UploadFile, File(description="File to parse")],
    claims: Annotated[Mapping[str, Any], Depends(require_parse_token)],
    record_name: Annotated[str, Form(description="Human-readable filename")] = "",
    mime_type: Annotated[str, Form(description="MIME type of the file")] = "",
    extension: Annotated[str, Form(description="File extension (without dot)")] = "",
    org_id: Annotated[str | None, Form(description="Organisation ID")] = None,
    provider: Annotated[str | None, Form(description="Parser provider override")] = None,
    skip_table_enrichment: Annotated[bool, Form(description="Skip LLM table summaries")] = False,  # noqa: FBT002
    file_path: Annotated[str | None, Form(description="Repo-relative path of the file")] = None,
    allow_remote_fetch: Annotated[bool, Form(description="False: fetch nothing the file links to")] = True,  # noqa: FBT002
    refresh_paid_outputs: Annotated[bool, Form(description="Bypass the stored model outputs for this run")] = False,  # noqa: FBT002
    record_budget_s: Annotated[float | None, Form(description="The caller's processing budget for the record, seconds")] = None,
    refresh_token: Annotated[str | None, Form(description="Names the refresh this request belongs to, so a retry reuses")] = None,
    record_id: Annotated[str | None, Form(description="The record being parsed, for log lines; optional")] = None,
    request_key: Annotated[str | None, Form(description="Names the request so its retries keep their place in line")] = None,
    orphan_guard: Annotated[bool, Form(description="The caller sent the delete markers its run started under")] = False,  # noqa: FBT002
    record_marker: Annotated[str, Form(description="The record's delete marker as the run saw it at its start")] = "",
    org_marker: Annotated[str, Form(description="The org's delete marker as the run saw it at its start")] = "",
    stop_disabled: Annotated[bool, Form(description="Do not refuse this parse for a changed delete marker")] = False,  # noqa: FBT002
    stored_rows: Annotated[
        UploadFile | None, File(description="On an update, the stored version's table rows (digest to texts, per table)")
    ] = None,
    language: Annotated[str | None, Form(description="The source file's language, when its name does not say it")] = None,
    redact_secrets: Annotated[bool, Form(description="Mask secrets in the text a mail file decodes to")] = False,  # noqa: FBT002
) -> JSONResponse:
    """Count the request in, refuse it at once when ``PARSING_MAX_CONCURRENT`` is reached, else parse it."""
    load = parse_load()
    max_concurrent = parsing_max_concurrent()
    if not load.try_enter(max_concurrent):
        return _saturated_response(max_concurrent)
    try:
        await _offer_stored_rows(stored_rows, record_name or file.filename or "a file")
        response = await until_drain_deadline(
            _parse_file(
                request, file, claims, record_name, mime_type, extension, org_id,
                provider, skip_table_enrichment, file_path, allow_remote_fetch, refresh_paid_outputs, record_budget_s,
                refresh_token,
                record_id=record_id, orphan_fields=OrphanFields(orphan_guard, record_marker[:64], org_marker[:64], stop_disabled),
                request_key=request_key, language=language, redact_secrets=redact_secrets,
            )
        )
    finally:
        end_previous_rows()
        load.leave()
    if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        # The gate's wait or the memory wait ran out: saturated all the same.
        load.note_saturated()
    return response


async def _offer_stored_rows(part: UploadFile | None, record_name: str) -> None:
    """Offer, for this parse alone, the stored version's table rows the indexing side sent with an update, so an unchanged row
    keeps its text. Rows that cannot be read are ignored: the tables are described as on a first index."""
    if part is None:
        return
    try:
        raw = await part.read(MAX_SENT_ROW_BYTES + 1)
    except OSError:
        # The part is optional: a read that fails must not stop the parse of the file itself.
        raw = b""
    tables = decode_stored_tables(raw) if raw else None
    if tables is None:
        logger.warning("Parse of %s: the stored table rows sent with it are unreadable or too large; its tables are described again", record_name)
        return
    offer_previous_rows(PreviousRows.already_read(tables, logger, record_name))


async def _parse_file(
    request: Request,
    file: Annotated[UploadFile, File(description="File to parse")],
    claims: Annotated[Mapping[str, Any], Depends(require_parse_token)],
    record_name: Annotated[str, Form(description="Human-readable filename")] = "",
    mime_type: Annotated[str, Form(description="MIME type of the file")] = "",
    extension: Annotated[str, Form(description="File extension (without dot)")] = "",
    org_id: Annotated[str | None, Form(description="Organisation ID")] = None,
    provider: Annotated[str | None, Form(description="Parser provider override")] = None,
    skip_table_enrichment: Annotated[bool, Form(description="Skip LLM table summaries")] = False,  # noqa: FBT002
    file_path: Annotated[str | None, Form(description="Repo-relative path of the file")] = None,
    allow_remote_fetch: Annotated[bool, Form(description="False: fetch nothing the file links to")] = True,  # noqa: FBT002
    refresh_paid_outputs: Annotated[bool, Form(description="Bypass the stored model outputs for this run")] = False,  # noqa: FBT002
    record_budget_s: Annotated[float | None, Form(description="The caller's processing budget for the record, seconds")] = None,
    refresh_token: Annotated[str | None, Form(description="Names the refresh this request belongs to, so a retry reuses")] = None,
    record_id: Annotated[str | None, Form(description="The record being parsed, for log lines; optional")] = None,
    orphan_fields: OrphanFields | None = None,
    request_key: str | None = None,
    language: str | None = None,
    redact_secrets: bool = False,  # noqa: FBT001, FBT002
) -> JSONResponse:
    """Parse *file* into blocks, or a raw parsed document for Docling-backed providers.

    The response body is ``ParseResponse`` JSON. Exactly one of ``block_container``
    or ``raw_document`` is populated - Docling-backed providers defer block
    construction (and any LLM calls) to the caller so this service stays stateless::

        {
          "success": true,
          "block_container": { ... } | null,
          "raw_document": "<serialized DoclingDocument>" | null,
          "provider_used": "docling",
          "error": null
        }
    """
    token_org = service_token_org(claims, org_id)
    registry = _get_registry(request)

    # Resolve provider enum if supplied
    provider_enum: ParserProvider | None = None
    if provider:
        try:
            provider_enum = ParserProvider(provider)
        except ValueError:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.INVALID_INPUT.value,
                        "message": f"Unknown provider '{provider}'. Valid values: "
                        + ", ".join(p.value for p in ParserProvider),
                        "details": {},
                    },
                },
            )

    if language and language not in LANGUAGES and language not in file_types.CODE_LANGUAGE_BY_EXTENSION.values():
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "success": False,
                "error": {
                    "code": ParseErrorCode.INVALID_INPUT.value,
                    "message": "Unknown language",
                    "details": {},
                },
            },
        )

    content = await file.read()
    if not record_name:
        record_name = file.filename or "unknown"
    if not mime_type and file.content_type:
        mime_type = file.content_type
    if not extension and "." in record_name:
        extension = record_name.rsplit(".", 1)[-1]

    # The org from the verified token: the OCR parser decides by its AI mode.
    config: dict = {"extension": extension, "org_id": token_org}
    if skip_table_enrichment:
        config["skip_table_enrichment"] = True
    if file_path:
        config["file_path"] = file_path
    if language:
        config["language"] = language
    if record_id:
        config["record_id"] = record_id[:128]
    if not allow_remote_fetch:
        config["allow_remote_fetch"] = False
    if redact_secrets:
        config["redact_secrets"] = True

    if provider_enum is None:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "success": False,
                "error": {
                    "code": ParseErrorCode.NO_PROVIDER_PROVIDED.value,
                    "message": "No provider provided",
                },
            })

    message_id = current_display_id()
    # The parser the registry resolves decides a heavy tier: a PDF labelled txt is parsed by the PDF parser.
    fmt = file_types.parse_format(mime_type, extension)
    tier = reader_tier(extension, mime_type, file_types.format_tier(fmt))
    cost = parse_cost(tier, len(content))
    logger.debug(
        "Received parse request: record='%s' format=%s provider=%s size_bytes=%d tier=%s cost=%d",
        record_name, extension or mime_type or "unknown", provider_enum.value, len(content),
        tier.value, cost,
    )

    governor = request.app.state.governor
    pool = gate_pool(tier).value
    gate = governor.gate(gate_pool(tier))
    cap = parse_admission_cap(governor, gate_pool(tier))
    org_key = org_id or ""
    reject_reason = "gate_timeout"

    _ORG_SHARE.arrive(pool, org_key)
    try:
        if _ORG_SHARE.over_share(pool, org_key, cost, gate.limit if cap is None else cap):
            admitted = False
            reject_reason = "over_share"
        else:
            admitted = await acquire_gate_with_backpressure(
                gate, cost, tier, message_id,
                logger=logger,
                log_prefix="parsing",
                queue_wait_warn_seconds=PARSE_QUEUE_WAIT_WARN_SECONDS,
                gate_timeout_seconds=PARSE_GATE_TIMEOUT_SECONDS,
                cap=cap,
            )
    except BaseException:
        _ORG_SHARE.leave(pool, org_key)
        raise
    if not admitted:
        _ORG_SHARE.leave(pool, org_key)
        _count_rejection(tier, reject_reason)
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
            content={
                "success": False,
                "error": {
                    "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                    "message": "Parsing service is at capacity; retry later.",
                    "details": {"tier": tier.value, "limit": gate.limit if cap is None else cap},
                },
            },
        )
    _ORG_SHARE.hold(pool, org_key, cost)

    if cap is None:
        # Braked here: a Docling service sharing this memory need not brake it again.
        stamp_admitted_here()

    parse_start = time.monotonic()
    excess_held = 0
    thread_work = ThreadWork()
    covers = set_permit_covers() if tier is ParseTier.HEAVY else None
    memory_ticket: Ticket | None = None
    fallback_token = None
    text_route_token = None
    unguarded_parse: UnguardedParse | None = None
    worker_priced_token = None
    look_token = None
    look_seconds = 0.0  # spent by the look before admission: the parse gets the rest of the stage deadline
    try:
        guard: PodMemoryGuard | None = getattr(request.app.state, "pod_memory", None)
        if guard is not None:
            look_limit = lock_limits.stage_deadline_for(record_budget_s)
            look_start = time.monotonic()
            with track(thread_work):  # the look runs in a thread: a cancel keeps the permit until it returns
                pricing = await _pdf_pricing(
                    registry, mime_type, extension, provider_enum, fmt, content, guard, look_limit,
                )
            look_seconds = time.monotonic() - look_start
            look_token = pricing.token
            if pricing.timed_out:  # the permit is held below until the look's thread returns
                return _stage_deadline_response(record_name, provider_enum, look_limit, message_id)
            # A PDF that needs a password is answered PASSWORD_REQUIRED from the look's own verdict, never by its memory.
            known_password_error = pricing.password_error  # the look found a password: answered without a second look
            if known_password_error is not None:
                # Answered here: the memory budget and the unguarded path below are never asked, so a full budget cannot turn a fact about
                # the file into a retry.
                return _password_required_response(record_name, provider_enum, known_password_error)
            admission = await guard.admit(
                fmt, len(content), pricing.pages, request_key=(request_key or "")[:128] or None, pdf_route=pricing.route,
                needs_ocr=pricing.needs_ocr,
            )
            if isinstance(admission, Ticket):
                memory_ticket = admission
                fallback_token = bind_fallback_memory(lambda extra, held=admission: guard.extend(held, extra))
                if pricing.needs_ocr:
                    text_route_token = bind_text_route_price(
                        lambda held=admission, pages=pricing.pages, route=pricing.route: guard.price_text_route(
                            held, fmt, len(content), pages, route,
                        ),
                    )
                if prices_recycled_worker(fmt):
                    worker_priced_token = mark_worker_priced()
            elif isinstance(admission, Full):
                _count_pool_rejection(pool, "pod_memory")
                return _pod_full_response(admission)
            elif isinstance(admission, NeverFits):
                return _pod_too_small_response(admission)
            else:
                unguarded_parse = guard.begin_unguarded()
                fallback_token = bind_fallback_memory(lambda extra, held=unguarded_parse: guard.extend_unguarded(held, extra))
        # The permit's base covers the parent's fixed part for the PdfPlumber parse only; a kind
        # above it reserves the rest here, and never waits for it for long while it holds the permit.
        # A light parse holds no heavy permit, but text still grows the parent with its size.
        working_set = governor.heavy_working_set
        base_gb = working_set.gb if tier is ParseTier.HEAVY else INDEX_LIGHT_WORKING_SET_GB
        excess = permit_excess_bytes(
            parse_format_kind(fmt, extension, mime_type), base_gb, working_set.source, len(content)
        )
        if excess:
            if not await governor.memory_budget.reserve(excess, EXCESS_WAIT_SECONDS):
                logger.warning("Parse deferred: record='%s' waited too long for memory", record_name)
                _count_rejection(tier, "memory_excess")
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
                    content={
                        "success": False,
                        "error": {
                            "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                            "message": "Parsing service is at capacity; retry later.",
                            "details": {"tier": tier.value, "reason": "memory"},
                        },
                    },
                )
            excess_held = excess
        try:
            parser = registry.resolve(mime_type, extension, provider_enum)
            async with scope_from_claims(
                claims,
                Workload.PARSING,
                fallback_service="parsing",
                config_service=_config_service(request),
            ):
                raise_if_password_protected_office(
                    content, extension=extension, mime_type=mime_type
                )
                # The paid calls this parse makes (page OCR, table summaries) go into the revision's manifest.
                # The deadline is the caller's own record budget (the figure it waits for); an older caller sends none
                # and the service's own settings apply. A budget that differs from this service's is logged.
                stage_limit = lock_limits.stage_deadline_for(record_budget_s)
                _warn_if_budget_differs(record_budget_s, extension, mime_type)
                # Where this record's paid calls run is decided here, once (``paid_calls.paths``): in the trusted core
                # (``remote``), or in this process as always (legacy; the tripwire is lifted for it below).
                remote = await open_remote_record(
                    claims, str(claims.get("user") or ""),
                    refresh=refresh_paid_outputs, refresh_token=(refresh_token or "")[:128] or None,
                    stage_deadline_s=stage_limit, orphan=(orphan_fields._asdict() if orphan_fields is not None else {}),
                )
                paid_run = None
                if remote is None:
                    # A refresh is claimed once: the client's own retry of the request reuses what the first paid for.
                    first_request = not refresh_paid_outputs or await claim_refresh(
                        _config_service(request), (refresh_token or "")[:128], logger,
                    )
                    paid_run = start_run(
                        content_revision(content), "parse", refresh=refresh_paid_outputs, stage_deadline_s=stage_limit,
                        reuse_prior_attempt=refresh_paid_outputs and not first_request,
                    )
                    # The caller's delete markers: a marker that changed since its run started refuses the parse (410), and
                    # the caller confirms with the graph. An older caller sends none: no check (fail open).
                    identity = ambient_identity()
                    if identity is not None and orphan_check_enabled() and orphan_fields is not None:
                        orphan = guard_from_request(
                            identity[0], identity[1], present=orphan_fields.present, record_marker=orphan_fields.record_marker,
                            org_marker=orphan_fields.org_marker, stop_disabled=orphan_fields.stop_disabled,
                        )
                        if orphan is not None:
                            orphan.backend_of = getattr(paid_cache_access.paid_cache_for(_config_service(request), logger), "_backend", None)
                            bind_guard(orphan)
                # Bounded server-side: a client that gave up does not stop a parse, and its paid calls must not
                # outlive what the delayed re-purge after a delete covers. The bound is the longest record budget
                # configured (never shorter than the client's own read timeout for the record), and only this
                # timeout is the stage deadline: a TimeoutError raised inside the parser is the parser's.
                stage_timer = asyncio.timeout(max(0.0, stage_limit - look_seconds))  # one deadline for the look and the parse
                try:
                    with track(thread_work), _record_paid_calls(remote):
                        async with stage_timer:
                            result = await _parse_or_read_as_text(
                                registry, parser, content, record_name, config,
                                fmt=fmt, extension=extension, provider=provider_enum,
                            )
                except BaseException as exc:
                    # A parse that failed keeps its open manifest, brought up to date: what it paid for stays protected.
                    await _close_paid_run(remote, paid_run, RunOutcome.ABANDONED, request)
                    if isinstance(exc, TimeoutError) and stage_timer.expired():
                        raise _StageDeadlineExceeded(stage_limit) from exc
                    raise
                await _close_paid_run(remote, paid_run, RunOutcome.COMPLETED, request)
        except PasswordProtectedError as exc:
            return _password_required_response(record_name, provider_enum, exc)
        except RecordGone as exc:
            # Not a fact about the file: the record's delete marker changed. The caller reads the record before it acts.
            logger.info("Parse refused: record='%s' its delete marker changed", record_name)
            return JSONResponse(
                status_code=status.HTTP_410_GONE,
                content={
                    "success": False,
                    "error": ParseError(ParseErrorCode.RECORD_GONE, exc.message, exc.details).to_dict(),
                },
            )
        except MultimodalModelNotConfiguredError as exc:
            logger.warning(
                "Parse refused: record='%s' provider=%s: %s",
                record_name, provider_enum.value, exc.message,
            )
            # A fact about the org's AI settings, not an outage: as a 500 the
            # indexer retried it as transient and then told the person of a
            # "temporary problem". The message is the reason the record stores.
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "success": False,
                    "error": ParseError(
                        ParseErrorCode.PARSE_FAILED, SCANNED_DOCUMENT_NEEDS_OCR, exc.details
                    ).to_dict(),
                },
            )
        except AISettingsUnavailableError:
            # A parser (VLM OCR, CSV, Excel, table enrichment) could not read the org's AI settings to pick its model: an
            # outage, which the indexer retries. As a 500 the client re-sent the parse and charged its breaker; a 424 is
            # neither, as for a model outage below.
            logger.warning("Parse deferred: provider=%s, the AI settings could not be read", provider_enum.value)
            return JSONResponse(
                status_code=status.HTTP_424_FAILED_DEPENDENCY,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                        "message": "The workspace's AI settings could not be read; retry later",
                        "details": {"requestId": message_id, "reason": AI_SETTINGS_UNAVAILABLE_REASON},
                    },
                },
            )
        except ParseError as exc:
            parse_ms = (time.monotonic() - parse_start) * 1000
            logger.warning(
                "Parse failed: record='%s' provider=%s parse_ms=%.0f code=%s message=%s",
                record_name, provider_enum.value, parse_ms, exc.code.value, exc.message,
            )
            # 422 for every ParseError, not just the unsupported/invalid
            # ones: a document this service could not parse is a fact about
            # the document, and the client reads the error code from the
            # body either way. Reported as a 500 it looked like an outage --
            # the client retried it, counted it against the parsing circuit
            # breaker, and five unparseable files in a row then failed every
            # other record fast for the breaker's cooldown and sent them to
            # the back of the queue with a retry attempt spent.
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"success": False, "error": exc.to_dict()},
            )
        except (PaidCallsLeaves, PaidCallOutsideCore) as exc:
            return _paid_calls_error_response(exc, record_name, message_id)
        except NonRetryableError as exc:
            # A deliberate stop (a model call refused for good, say): sending the file again gets the same answer.
            # As a 500 the client retried it and counted it against the parsing circuit breaker.
            logger.warning(
                "Parse stopped: record='%s' provider=%s by %s, which a retry would repeat",
                record_name, provider_enum.value, type(exc).__name__,
            )
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_FAILED.value,
                        "message": "Parsing was stopped by an error that a retry would repeat",
                        "details": {"requestId": message_id, "error_type": type(exc).__name__},
                    },
                },
            )
        except PodMemoryFull as refused:
            # The fallback parser (after Docling failed) found no memory beside what is resident: wait, like any full pod.
            _count_pool_rejection(pool, "pod_memory")
            return _pod_full_response(refused.full)
        except PodMemoryTooSmall as refused:
            return _pod_too_small_response(refused.refusal)
        except LaneWaitTimeout:
            # A local conversion found no CPU lane in time: retryable, like a full gate.
            logger.warning("Parse deferred: record='%s' waited too long for a CPU lane", record_name)
            _count_rejection(tier, "lane_timeout")
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                        "message": "Parsing service is at capacity; retry later.",
                        "details": {"tier": tier.value, "reason": "cpu_lane"},
                    },
                },
            )
        except _StageDeadlineExceeded as exc:
            return _stage_deadline_response(record_name, provider_enum, exc.limit_s, message_id)
        except DoclingNotServing:
            # Docling never received the file: the caller's record waits for it. 424, not 5xx, as extraction answers a
            # provider outage: a 5xx is retried and counted by the caller's breaker, which then fails every parse type.
            # PARSE_BACKPRESSURE, not a new code: an older client reads an unknown code as PARSE_FAILED, a verdict.
            logger.info("Parse deferred: provider=%s Docling is not serving", provider_enum.value)
            return JSONResponse(
                status_code=status.HTTP_424_FAILED_DEPENDENCY,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                        "message": "Docling is not serving; retry later",
                        "details": {"requestId": message_id, "reason": DOCLING_UNAVAILABLE_REASON},
                    },
                },
            )
        except (ParseAdmissionTimeout, ParseAbandonedError):
            # A parse or page-OCR job waited out its slot in the service's parse pool, or the pool is shutting down: the
            # service is at capacity, not broken. Not a 5xx, which the caller retries and counts against its breaker; and
            # after ``DoclingNotServing``, a ``RequeueWithoutAttempt`` too, which keeps its own 424.
            logger.warning("Parse deferred: provider=%s, the parse pool had no slot", provider_enum.value)
            _count_rejection(tier, "parse_pool")
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(PARSE_BACKPRESSURE_RETRY_AFTER_SECONDS)},
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                        "message": "Parsing service is at capacity; retry later.",
                        "details": {"tier": tier.value, "reason": "parse_pool"},
                    },
                },
            )
        except LLMUnavailableError as exc:
            # The model provider could not serve a call (VLM OCR, a table): not a fault of the parsing service. As a 500 the client
            # re-sent the whole parse and charged its breaker for it; a 424 is neither, and the indexer retries the record.
            logger.warning(
                "Parse deferred: provider=%s, the model provider could not serve (%s)",
                provider_enum.value, type(exc).__name__,
            )
            return JSONResponse(
                status_code=status.HTTP_424_FAILED_DEPENDENCY,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_BACKPRESSURE.value,
                        "message": "The model provider could not serve; retry later",
                        # ``sent`` as the extraction service's 424 carries it: a refusal before any request left (an open
                        # circuit), and a throttle that named a wait (``rate_limited``), are waited for by the indexer
                        # without counting a delivery, as in process.
                        "details": {
                            "requestId": message_id, "error_type": type(exc).__name__,
                            "sent": exc.sent, "retry_after": exc.retry_after,
                            "rate_limited": getattr(exc, "rate_limited", False) is True,
                        },
                    },
                },
            )
        except Exception as exc:  # noqa: BLE001
            parse_ms = (time.monotonic() - parse_start) * 1000
            # Class and frames only: the text can quote the document, a path, or (VLM OCR) the model
            # provider's response body; the caller only needs to correlate.
            fields = {"provider": provider_enum.value, "parse_ms": round(parse_ms)}
            cls = classify_error(exc)
            if already_logged(exc, level_for(cls)):
                # VLM OCR re-raises the last page's error once every page failed: the 500 keeps its line, no second stack.
                log_event(
                    logger, "parse.failed", level=level_for(cls), outcome="failure", error_class=cls,
                    error_type=type(exc).__name__, **fields,
                )
            else:
                log_failure(logger, "parse.failed", exc, error_class=cls, include_error_text=False, **fields)
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "success": False,
                    "error": {
                        "code": ParseErrorCode.PARSE_FAILED.value,
                        "message": "Unexpected error while parsing the document",
                        "details": {"requestId": message_id},
                    },
                },
            )
    finally:
        reset_permit_covers(covers)

        if look_token is not None:
            unbind_pdf_look(look_token)

        def release_admission() -> None:
            if fallback_token is not None:
                unbind_fallback_memory(fallback_token)
            if text_route_token is not None:
                unbind_text_route_price(text_route_token)
            if worker_priced_token is not None:
                unmark_worker_priced(worker_priced_token)
            if memory_ticket is not None:
                memory_ticket.release()
            if unguarded_parse is not None:
                unguarded_parse.done()
            if excess_held:
                governor.memory_budget.release(excess_held)
            gate.release(cost)
            _ORG_SHARE.leave(pool, org_key, cost)
            SemaphoreLogger.log_semaphore_release(
                f"parsing:{tier.value}", message_id, gate.limit - gate.in_use, gate.limit
            )

        # Whatever way the parse ended (deadline, a timeout raised inside it, a cancel, any other error), a conversion
        # still running in a thread keeps its memory: the permit and the reservation are held until it returns.
        if thread_work.running():
            _release_when_work_ends(release_admission, thread_work, time.monotonic(), record_name)
        else:
            release_admission()

    parse_ms = (time.monotonic() - parse_start) * 1000
    if parse_ms >= SLOW_PARSE_WARN_SECONDS * 1000:
        logger.warning(
            "Slow parse: record='%s' provider=%s parse_ms=%.0f",
            record_name, provider_enum.value, parse_ms,
        )
    blocks_count = len(result.block_container.blocks) if result.block_container is not None else 0
    logger.debug(
        "Parse completed: record='%s' outcome=success provider_used=%s parse_ms=%.0f blocks=%d raw_document=%s",
        record_name,
        result.provider_used.value if result.provider_used is not None else "default",
        parse_ms,
        blocks_count,
        result.raw_document is not None,
    )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "block_container": (
                json.loads(result.block_container.model_dump_json())
                if result.block_container is not None
                else None
            ),
            "raw_document": result.raw_document,
            "provider_used": (
                result.provider_used.value if result.provider_used is not None else None
            ),
            "metadata": result.metadata,
            "error": None,
        },
    )


# ---------------------------------------------------------------------------
# GET /api/v1/parse/providers
# ---------------------------------------------------------------------------


@router.get("/providers", summary="List available providers per format")
async def list_providers(request: Request) -> JSONResponse:
    """Return a dict mapping format keys to their available provider names."""
    registry = _get_registry(request)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=registry.list_all_formats(),
    )
