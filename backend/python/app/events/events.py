import asyncio
import base64
import codecs
import contextlib
import contextvars
import dataclasses
import hashlib
import json
import logging
import os
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from bs4 import BeautifulSoup

from app import platform_events
from app.ai_mode.resolver import AiModeResolver
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    ExtensionTypes,
    MimeTypes,
    ProgressStatus,
    RecordTypes,
    get_mime_type_for_extension,
)
from app.config.file_types import Route
from app.core.org_context import current_org_id
from app.events.dedup import (
    DedupDecision,
    DuplicateMatch,
    is_indexed,
    select_duplicate,
    will_promote_queued_copies,
)
from app.events.emptied_record import drop_previous_vectors_of_emptied_record
from app.events.processor import Processor, plan_repository_code
from app.exceptions.indexing_exceptions import (
    DocumentProcessingError,
    IndexingError,
    PasswordProtectedError,
    ProcessingError,
    RecordDeletedError,
    SupersededRun,
)
from app.models.blocks import DataFormat
from app.models.entities import (
    Record,
    is_judged_by_name,
    labels_that_type,
)
from app.modules.code_graph.connectors import (
    is_catalog_or_metrics,
    is_repo_file_without_points,
)
from app.modules.indexing import keep_old_copy, replay_set, run_copy
from app.modules.indexing.connector_off_events import (
    SAME_BYTES_SKIP_RETRY_DELAY_S,
    SameBytesSkipPending,
    enrichment_cut_short,
    indexed_checksum_fields,
    indexed_revision_fields,
    note_run_checksum,
)
from app.modules.indexing.copy_checksum import (
    begin_content_write,
    copy_is_of,
    others_have_content,
)
from app.modules.indexing.embed_resume import (
    DELIVERY_ID_KEY,
    EMBED_DELIVERY_ID,
    EMBED_DONE,
    EMBED_SECONDS,
    EMBED_UNCOUNTED,
    EMBED_VRID,
    EmbedAttempt,
    begin_attempt,
    chain_end_fields,
    cleared_fields,
    end_attempt,
    is_first_index_vrid,
    mark_fresh_vrid,
    marker_of,
    may_resume,
)
from app.modules.indexing.page_limit import (
    Keep,
    LongDocument,
    Proceed,
    Refuse,
    apply_keep,
    apply_refuse,
    check_page_limit,
    normalise_md5,
)
from app.modules.indexing.parse_now_marker import (
    current_run,
    run_settings,
    shape_status_write,
    store_only_active,
)
from app.modules.indexing.record_diagnostics import (
    PAGE_COUNT,
    WriteKind,
    page_count_of,
    write_with_revision_rule,
)
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.modules.indexing.record_progress import carried_counters, current_progress
from app.modules.indexing.replaced_content import (
    follows_its_content,
    same_content_conditions,
    settle_refused_run,
    write_end,
    write_while_read,
)
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.ocr import images as ocr_images
from app.modules.ocr import limits as ocr_limits
from app.modules.ocr import pipeline as ocr_pipeline
from app.modules.ocr import provider as ocr_provider
from app.modules.ocr import selection as ocr_selection
from app.modules.ocr import viewing as ocr_viewing
from app.modules.ocr.pipeline import OcrOutcome
from app.modules.parse_engine.inspection import (
    InspectedFacts,
    inspect_facts,
    wants_inspection,
)
from app.modules.parsers.code_parser.lang_config import detect_language
from app.modules.parsers.code_parser.routing import (
    CodeFilePlan,
    CodeFileRoute,
    SkipCause,
    has_grammar,
    plan_code_file,
    plan_reads_as_lines,
    pushed_source_skip,
    repository_skip,
)
from app.modules.parsers.code_parser.secret_scan import (
    MAX_SCAN_BYTES,
    RedactionResult,
    looks_binary,
    redact_secrets_bytes,
)
from app.modules.parsers.encryption import raise_if_password_protected_office
from app.modules.parsers.file_prep import bound_text, needs_preparing, prepare_file
from app.modules.parsers.pdf.page_ocr import needs_page_ocr_for_a_scan
from app.modules.parsers.pdf.untrusted_pdf import InspectedPdf, inspect_untrusted_pdf
from app.modules.parsers.plain_table_layout import is_row_cap_note, row_cap_note
from app.modules.parsers.push_origin import record_is_push_origin
from app.modules.parsers.signed_envelope import signed_content
from app.modules.parsers.text.plain_text_parser import holds_plain_lines
from app.modules.parsers.text.source_text import (
    is_document_name,
    is_repository_connector,
    packs_source_lines,
    reads_as_source_text,
)
from app.modules.parsers.text_decoding import decode_text
from app.modules.parsers.worker_verdict import worker_gave_up_on
from app.modules.pipeline import parser_identity
from app.modules.pipeline.ai_mode import TABLE_LLM, indexing_allows
from app.modules.pipeline.connector_gate import connector_gone
from app.modules.pipeline.fingerprint import content_revision, content_revision_of_file
from app.modules.pipeline.ingress import StageIngress
from app.modules.pipeline.record_indexed import (
    RECORD_INDEXED_BUDGET_SECONDS,
    run_record_indexed_hook,
)
from app.modules.transformers.document_extraction import mark_generated
from app.modules.transformers.pipeline import IndexingPipeline
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.modules.transformers.transformer import (
    ENRICHMENT_DEFERRED,
    ENRICHMENT_FOLLOWS,
    SYMBOLS_ONLY,
)
from app.services.base_client import (
    ServiceUnavailableError,
    drained_error,
    found_no_listener,
    is_drained,
)
from app.services.cache.invalidation_hooks import notify_record_indexed
from app.services.docling.client import (
    MAX_PAGES_ENV,
    DoclingParseError,
    DoclingUnavailableError,
    docling_max_pages,
    docling_takes,
    within_docling_size_limit,
)
from app.services.extraction.client import ExtractionClient
from app.services.graph_db.common.record_visibility import (
    PENDING_VIRTUAL_RECORD_ID,
    RecordVisibility,
    indexed_copy_fields,
    is_live_record,
)
from app.services.graph_db.conditions import EQ, IS_NULL, Cond
from app.services.graph_db.interface.graph_db_provider import (
    OWED_FIELDS,
    OWED_MARKER_FIELDS,
    IGraphDBProvider,
    copy_enrichment_fields,
)
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    messaging_env,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.paid_cache.access import abandon_run, complete_run, start_run
from app.services.paid_cache.run import current_run as current_paid_run
from app.services.paid_cache.run import refresh_requested
from app.services.parsing.client import ParsingClient
from app.services.parsing.handback import ParseDrained
from app.services.parsing.interface import (
    ParseResult,
    ParserProvider,
    UnsupportedFormatError,
)
from app.services.parsing.text_fallback import (
    INDEXING_NOTE_KEY,
    READ_AS_TEXT_ROUTES,
    is_clearable_parse_note,
)
from app.services.parsing.wait_reason import (
    bind_wait_reason_sink,
    release_wait_reason_sink,
    settle_wait_reason,
)
from app.services.permissions.mode import scope_fields_enabled
from app.services.permissions.structure_generation import leaving_vrid
from app.services.resource_governor import reader_tier
from app.services.resource_governor.shape_estimate import is_text_reader
from app.services.resource_governor.shape_scan import scan_spool
from app.services.resource_governor.shape_scan import wanted as shape_scan_wanted
from app.services.vector_db import membership_seq
from app.services.vector_db.filters import OrgRequired, org_for_filter
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import (
    CollectionStrategy,
    IncompleteCollectionContext,
    RecordContext,
    resolve_write_collection_name,
)
from app.utils.cpu_offload import offload_if_large
from app.utils.error_class import error_text, log_failure
from app.utils.file_signatures import SIGNATURE_BYTES, match_metadata_file_signature
from app.utils.indexing_timing import note, stage
from app.utils.logging_fields import log_event
from app.utils.spool import SpoolHandle
from app.utils.table_row_memory import (
    PreviousRows,
    end_previous_rows,
    offer_previous_rows,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.time_ordered_id import new_time_ordered_id
from app.utils.user_errors import (
    FILE_TOO_LARGE,
    GENERATED_NOT_PARSED,
    GENERATED_SYMBOLS_ONLY,
    INDEXING_NOTE_FIELD,
    MAX_INDEXED_PDF_PAGES,
    PDF_PAGE_LIMIT_NOTE,
    RETRY_SCHEDULED,
    binary_text_file,
    signed_file_without_content,
)

if TYPE_CHECKING:
    from app.services.distributed.interface import IRetryTracker

# The readers that take a file's bytes as text, which the .log/.cfg size cap applies to.
_TEXT_ROUTES = frozenset({Route.TXT, Route.MD, Route.MDX, Route.CODE})
#: The readers of binary documents, where a NUL byte or a large size is ordinary. The secret scan does not cover what
#: they read, for a source file or any other.
_DOCUMENT_ROUTES = frozenset({
    Route.PDF, Route.EPUB, Route.DOCX, Route.DOC, Route.XLSX, Route.XLS, Route.PPTX, Route.PPT, Route.LIBREOFFICE_DOCX,
    Route.IMAGE, Route.MSG,
})
#: The readers that take a spool file by its path or as a file object, so a large file of these types is never held
#: whole in memory (the parse jobs carry the path). A reader not here gets the file's bytes. A test pins this set.
FILE_READING_ROUTES = frozenset({Route.PDF, Route.DOCX, Route.PPTX, Route.XLSX})
#: A first-bytes look at the start of a file for a JSON object; more than this many bytes of leading space are not skipped.
_JSON_PROBE_BYTES = 4096


def _reads_capped_text(dispatch: Any, code_ext: str | None) -> bool:  # noqa: ANN401 - the file dispatch, or None
    """Whether the parse reads a .log/.cfg held to ``TEXT_LOG_MAX_BYTES`` (its own capped-text reader, or ``bound_text``
    before a text reader) rather than the whole file."""
    if dispatch is None:
        return False
    file_type = getattr(dispatch, "file_type", None)
    if file_type is not None and file_type.prep is file_types.Prep.CAPPED_TEXT:
        return True
    return dispatch.route in _TEXT_ROUTES and file_types.is_bounded_text(code_ext)


def _first_non_space_byte(path: str, chunk: int = 64 * 1024) -> bytes:
    """The first byte of the file that is not JSON whitespace, or ``b""`` when there is none. Reads in chunks: the
    leading space can be any length."""
    with open(path, "rb") as f:
        while piece := f.read(chunk):
            rest = piece.lstrip(b" \t\r\n")
            if rest:
                return rest[:1]
    return b""

# Test aid for widening the race window on a dev stack: a pause under the duplicate attach's guard, after the twin is read again.
DEDUP_ATTACH_TEST_DELAY_SECONDS = float(os.getenv("DEDUP_ATTACH_TEST_DELAY_SECONDS") or 0)

# The duplicate check runs while the record holds an index permit, and it calls storage and the graph (and may wait on the twin's lease).
# A storage service that answers slowly or not at all used to keep the permit for as long as the calls' own timeouts add up to (five minutes
# observed, twice, on a pool of two permits). Past this the run is cancelled (the attach restores the record's identity when cancelled) and
# the event is handed back like any other timeout, so the permit and the message go back.
DEDUP_STEP_TIMEOUT_SECONDS = 120.0


_PUSHED_HASH_PIECE_BYTES = 1024 * 1024


def _pushed_checksum(pieces: Iterable[bytes], mime_type: str | None, record_name: str | None) -> str | None:
    """A pushed item's checksum. Two records may share a stored copy only when their bytes and the way they are read are the
    same, so nothing is normalised: content that is text is hashed with its media type and name ending, under a prefix no
    other record's checksum has (another connector's HTML or JSON is compared as the text taken out of it, which a pushed
    text could spell). A binary file is hashed as its bytes, like the same file anywhere else. ``None`` for blank content.
    """
    way = f"{(mime_type or '').lower()}\0{PurePosixPath(record_name or '').suffix.lower()}\0"
    plain, typed = hashlib.md5(usedforsecurity=False), hashlib.md5(way.encode(), usedforsecurity=False)
    decoder = codecs.getincrementaldecoder("utf-8")()
    is_text = blank = True
    size = 0
    for piece in pieces:
        size += len(piece)
        plain.update(piece)
        typed.update(piece)
        blank = blank and piece.isspace()
        if is_text:
            try:
                decoder.decode(piece)
            except UnicodeDecodeError:
                is_text = False
    if not size or blank:
        return None
    if is_text:
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            is_text = False
    return f"push-{typed.hexdigest()}" if is_text else plain.hexdigest()


def dedup_step_timeout_seconds() -> float:
    try:
        value = float(os.getenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS") or DEDUP_STEP_TIMEOUT_SECONDS)
    except ValueError:
        return DEDUP_STEP_TIMEOUT_SECONDS
    return value if value > 0 else DEDUP_STEP_TIMEOUT_SECONDS


INLINE_SETTLE_BUDGET_SECONDS = 10.0


def inline_settle_budget_seconds() -> float:
    """How long the attach waits for its inline settle of a copy's owed enrichment (the markers and due times carry what it leaves)."""
    try:
        value = float(os.getenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS") or INLINE_SETTLE_BUDGET_SECONDS)
    except ValueError:
        return INLINE_SETTLE_BUDGET_SECONDS
    return value if value > 0 else INLINE_SETTLE_BUDGET_SECONDS


_DEDUP_DEADLINE: contextvars.ContextVar[asyncio.Timeout | None] = contextvars.ContextVar("dedup_deadline", default=None)


async def within_dedup_budget[T](awaitable: Awaitable[T]) -> T:
    """Await the duplicate check for at most ``dedup_step_timeout_seconds()``; a ``TimeoutError`` ends it, the check cancelled."""
    async with asyncio.timeout(dedup_step_timeout_seconds()) as deadline:
        token = _DEDUP_DEADLINE.set(deadline)
        try:
            return await awaitable
        finally:
            _DEDUP_DEADLINE.reset(token)


def extend_dedup_deadline(seconds: float) -> None:
    """Give the duplicate check at least ``seconds`` more, once its attach has committed.

    The attach is cancelled at the deadline and restores the record's identity, but past the commit that would turn an
    indexed duplicate into a failed one; the settle that follows is bounded by its own budget, so it gets its own time.
    A deadline that has already fired is left as it is: its cancel was delivered and the attach kept the commit.
    """
    deadline = _DEDUP_DEADLINE.get()
    if deadline is None or deadline.expired() or (when := deadline.when()) is None:
        return
    loop_now = asyncio.get_running_loop().time()
    deadline.reschedule(max(when, loop_now + seconds))


def _cancelled_by_dedup_deadline() -> bool:
    """The running task's only pending cancel is the duplicate check's own deadline (not a shutdown or an outer deadline)."""
    deadline = _DEDUP_DEADLINE.get()
    task = asyncio.current_task()
    return deadline is not None and deadline.expired() and task is not None and task.cancelling() <= 1


# The restore after a failed or cancelled attach calls the graph again, and a deadline that has fired does not cancel a second
# time: unbounded, a graph that stopped answering held the index permit for its own request timeout (300 s) past the deadline.
ATTACH_RESTORE_BUDGET_SECONDS = 30.0


class AttachAborted(IndexingError):
    """The twin's virtual record had no points left once this record was attached: the attach is undone and the record is
    indexed itself."""


def _record_key(doc: dict[str, Any] | None) -> str | None:
    """Record id from either Arango (_key) or generic graph (id) document format."""
    return (doc.get("_key") or doc.get("id")) if doc is not None else None


_PARSE_DONE = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})


def _parsed_like(twin: dict[str, Any]) -> dict[str, str]:
    """A duplicate shares its twin's parse, so it takes a finished twin's parsing status."""
    status = twin.get("parsingStatus")
    return {"parsingStatus": status} if status in _PARSE_DONE else {}


def _parse_note_like(twin: Mapping[str, Any], doc: Mapping[str, Any]) -> dict[str, str | None]:
    """A copy of a finished twin says what its twin's parse says about how the file was read (pages not read, read as text).

    The twin's parse note is copied; with none on the twin, a parse note the copy kept from an earlier parse of its own is
    cleared. Any other note on the copy stays.
    """
    note = twin.get(INDEXING_NOTE_FIELD)
    if is_clearable_parse_note(note):
        return {INDEXING_NOTE_FIELD: note}
    if is_clearable_parse_note(doc.get(INDEXING_NOTE_FIELD)):
        return {INDEXING_NOTE_FIELD: None}
    return {}


def _is_meaningful_block_data(data: Any) -> bool:  # noqa: ANN401 - a block's data is any JSON value
    """Whether a block's ``data`` holds something to compare: a blank Notion line has ``""``."""
    if isinstance(data, str):
        return bool(data.strip())
    if isinstance(data, (list, dict)):
        return bool(data)
    return data is not None


def _gets_no_points(record: Mapping[str, Any]) -> bool:
    return is_repo_file_without_points(
        record.get("connectorName"), record.get("recordType"), record.get("recordName"), record.get("externalRecordId"))


def _has_no_points_at_all(record: Mapping[str, Any]) -> bool:
    """Whether a file whose text gets no points has nothing else that gets one. A file under ``locale/`` with a reader of its own
    (a CSV, a workbook, a PDF) can hold tables or images, which keep their points; one read as its own lines holds only text."""
    return _gets_no_points(record) and (
        is_catalog_or_metrics(record.get("recordName"), record.get("externalRecordId"))
        or parser_identity.is_source_text_key(parser_identity.graph_parser_key(record, None))
    )


def _stated_language(connector: str | None, code_ext: str | None) -> str | None:
    """The language of a pushed file, by its stored type and never its title ("" for none). None for any other
    connector, whose file names say it."""
    if connector != Connectors.CUSTOM_SOURCE.value:
        return None
    return detect_language(f".{code_ext}") or ""


def _is_code_file(mime_type: str | None, code_ext: str | None) -> bool:
    """Whether this record should be parsed as source and projected into the code graph.

    Keyed on mime/extension rather than recordType because a connector can hand
    us a code blob without one; every site that decides "is this code" reads this
    so the dispatch and the projection cannot drift apart.
    """
    return parser_identity.is_code_file(mime_type, code_ext)


#: Whether a PDF whose page count is not known yet stays on the copy it names until the page limit decides. Only a test turns it
#: off, to show that the half-moved-record matrix fails without it.
_DEFER_ISOLATION = True


@dataclass
class PageLimitGate:
    """What the page-limit gate of an event hands back (see ``EventProcessor._gate_page_limit``)."""

    settled: bool = False
    """The record was kept or refused: the event ends."""
    md5: str | None = None
    """The md5 taken of the PDF's bytes, reused by the duplicate check."""
    skip_over_limit_twins: bool = False
    """The page count is not known, so only a twin with a recorded count within the limit is reused."""
    late_check: Callable[[InspectedPdf], Awaitable[bool]] | None = None
    """Run after the whole-file inspection when the early count could not decide; True when it refused the file."""
    inspected: InspectedPdf | None = None
    """The whole-file inspection, when the gate had to take it (a record with an index to protect and no page count)."""


@dataclass
class PreDedupJudgement:
    """What a code repository file's bytes are judged as, before a finished twin can be attached to it.

    ``skip`` is the refusal ``(plan, size)`` the lines route or the code route gives these bytes, else None. ``raw`` is the text
    the route will read (a str buffer stripped, as the event strips it after the dedup) and ``redacted`` that text with its
    credentials removed; ``result`` is the redaction's, so the redaction that follows reuses it and never scans twice."""

    skip: tuple[CodeFilePlan, int] | None = None
    # The code route plans these bytes symbols-only (a generated file): it neither follows a twin nor is one.
    symbols_only: bool = False
    raw: bytes | None = None
    redacted: bytes | None = None
    result: RedactionResult | None = None


async def _with_page_count(inspected: InspectedPdf, label: str) -> InspectedPdf:
    """``inspected`` with its page count filled in by pdfium when the inspection had none.

    The inspection reads a file only pdfium can open without a count; pdfium counts the very bytes that will be parsed
    (its rewrite when the file was repaired). Left as it was when that count cannot be taken either.
    """
    if inspected.page_count is not None:
        return inspected
    from app.modules.parsers.pdf.page_count import count_pdf_pages

    try:
        counted = await count_pdf_pages(inspected.content, label=label)
    except PasswordProtectedError:
        return inspected
    return dataclasses.replace(inspected, page_count=counted) if isinstance(counted, int) else inspected


def keeps_stored_row_text(
    event_type: str | None, event_data: dict[str, Any], stored_vrid: str | None, org_id: str | None, *, store_only: bool,
) -> bool:
    """Whether this delivery's tables keep the row text the stored version already has (``table_row_memory``).

    Only a content update (an update or a reindex of a record that has a stored version) does. A new record has none, a forced
    reindex (``forceReindex``, or a refresh of paid outputs) asks for every row again, and a store-only run describes nothing.
    """
    paid_run = current_paid_run()
    return bool(
        event_type in (EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value)
        and stored_vrid
        and org_id
        and not store_only
        and not event_data.get("forceReindex")
        and not (paid_run is not None and paid_run.refresh)
    )


#: ``(copy record id, stage)``: settle the enrichment a copy owes from its revision's stage state.
SettleOwedCopy = Callable[[str, str], Awaitable[None]]


class EventProcessor:
    def __init__(
        self,
        logger: logging.Logger,
        processor: Processor,
        graph_provider: IGraphDBProvider,
        config_service: ConfigurationService | None = None,
        parsing_client: ParsingClient | None = None,
        extraction_client: ExtractionClient | None = None,
        sink_orchestrator: SinkOrchestrator | None = None,
        collection_strategy: CollectionStrategy | None = None,
        stage_ingress: StageIngress | None = None,
        ai_mode_resolver: AiModeResolver | None = None,
        settle_owed_copy: SettleOwedCopy | None = None,
    ) -> None:
        self.logger = logger
        self.logger.info("Initializing EventProcessor")
        self.processor = processor
        # Records whose in-process run began with a plain-text note, until the run ends.
        self.stale_fallback_notes: dict[str, dict[str, Any]] = {}
        self.graph_provider = graph_provider
        self.config_service = config_service
        # Optional HTTP service clients (used when USE_PARSING_SERVICE=true)
        self.parsing_client = parsing_client
        self.extraction_client = extraction_client
        self.sink_orchestrator = sink_orchestrator
        # Hands searchable records to the pipeline stages (classification and after).
        self.stage_ingress = stage_ingress
        # Settles a copy's owed enrichment from its revision's stage state right after the copy is written
        # (``FollowerEnrichment.settle``). Unbound, the owed markers and their due times leave it to the follower jobs and the sweep.
        self.settle_owed_copy = settle_owed_copy
        # Pure/synchronous — only used to compare "does this duplicate resolve
        # to the same collection as the record being processed", never for I/O.
        self.collection_strategy = collection_strategy or SingleCollectionStrategy()
        # Decides which OCR route a scanned page takes. Without one (a processor built for a test), today's route.
        self.ai_mode_resolver = ai_mode_resolver
        # Counts the hand-backs of parses the parsing service cut by stopping (an ``IRetryTracker``). Assigned by the
        # indexing service once its retry tracker exists; until then, and whenever it is None, such a cut is counted.
        self.drain_requeue_tracker: "IRetryTracker | None" = None

    async def _drained_handback(
        self, exc: BaseException, *, org_id: str, record_id: str, revision: str
    ) -> ParseDrained | None:
        """The uncounted hand-back for a parse cut by the parsing service stopping, or None when this revision has had
        its ``PARSE_DRAIN_REQUEUE_LIMIT`` of them, or no tracker counts them (the cut is then counted, as any other)."""
        tracker = self.drain_requeue_tracker
        drained = drained_error(exc)
        if tracker is None or drained is None:
            return None
        limit = messaging_env.parse_drain_requeue_limit
        key = f"parse-drain:{org_id}:{record_id}:{revision}"
        try:
            count, _ = await tracker.increment_and_check(key, max(limit, 1))
        except Exception as counter_exc:
            # The cut is then counted as an attempt, as any other.
            log_failure(
                self.logger, "index.parse_drain_count_failed", counter_exc, level=logging.WARNING,
                include_error_text=False, record_id=record_id,
            )
            return None
        if count > limit:
            log_event(self.logger, "index.parse_drain_limit_reached", level=logging.INFO, record_id=record_id, count=count)
            return None
        return ParseDrained(
            "The parsing service stopped while it was parsing this file; the file is parsed again without an attempt",
            no_pod_listening=found_no_listener(drained),
        )

    async def _parse_or_hand_back(
        self,
        *,
        record_id: str,
        org_id: str,
        record_name: str,
        mime_type: str,
        extension: str,
        file_content: bytes,
        provider: ParserProvider,
        file_path: str | None,
        content_rev: str | None,
        skip_table_enrichment: bool = False,
        allow_remote_fetch: bool = True,
        language: str | None = None,
        redact_secrets: bool = False,
    ) -> ParseResult:
        """Parse through the parsing service. A parse the service cut by stopping, which the client could not send again,
        is handed back without an attempt while the revision's limit allows (``_drained_handback``); any other error, and
        a cut past the limit, is raised unchanged."""
        try:
            return await self.parsing_client.parse(
                file_content=file_content,
                record_name=record_name,
                mime_type=mime_type,
                extension=extension,
                org_id=org_id,
                provider=provider,
                file_path=file_path,
                record_id=record_id,
                # Only the parses that need a flag name it, so every other request stays exactly as it was.
                **({"skip_table_enrichment": True} if skip_table_enrichment else {}),
                **({} if allow_remote_fetch else {"allow_remote_fetch": False}),
                **({"language": language} if language else {}),
                **({"redact_secrets": True} if redact_secrets else {}),
            )
        except Exception as exc:
            if is_drained(exc) and not isinstance(exc, RequeueWithoutAttempt):
                # Counted per source revision: the bytes sent can be a capped copy, the same for revisions that differ
                # only in what the cap left out.
                handback = await self._drained_handback(
                    exc, org_id=org_id, record_id=record_id, revision=content_rev or content_revision(bytes(file_content))
                )
                if handback is not None:
                    raise handback from exc
            raise

    def _indexing_pipeline(self):
        """The single owner of vector-membership writes.

        Returns None only if the processor was built without an indexing
        pipeline; callers log rather than silently skipping, because a quiet
        no-op here leaves vector membership permanently stale.
        """
        return getattr(self.processor, "indexing_pipeline", None)

    async def sync_vector_membership(self, virtual_record_id: str) -> None:
        """Recompute a VRID's connector/group arrays from graph. Never deletes."""
        if not virtual_record_id or not isinstance(virtual_record_id, str):
            return
        pipeline = self._indexing_pipeline()
        if pipeline is None:
            # Raise rather than return: the handler yields INDEXING_COMPLETE
            # straight after this call, so returning would acknowledge a
            # syncVectorMembership event whose work never happened, and nothing
            # would revisit it. IndexingError classifies as transient, which is
            # what this needs — an event arriving before the pipeline is wired
            # succeeds on retry, while a genuine misconfiguration dead-letters
            # visibly instead of being silently dropped.
            raise IndexingError(
                "Indexing pipeline unavailable; cannot apply vector membership",
                details={"virtual_record_id": virtual_record_id},
            )
        await pipeline.sync_vector_membership(virtual_record_id)

    @staticmethod
    def _is_same_bytes_update(
        event_type: str,
        event_data: Mapping[str, Any],
        record: Mapping[str, Any],
        content_rev: str,
        *,
        store_only: bool,
        is_code: bool,
        is_sql: bool,
        scans_for_secrets: bool = False,
    ) -> bool:
        """Whether an update carries the very bytes the record is already indexed from.

        Plain updates only: a forced reindex, a vector-store rebuild and a named-stage re-run each
        ask for work. Code and SQL kinds are never skipped: their projection and stored blocks are
        not the whole content, so the bytes alone do not show the record is current. The record must
        be COMPLETED at this very content revision with an indexed copy, enrichment must not have
        been cut short, and nothing that is not a full index (a parse-now run, a store-only run) is
        in play. A record that must be scanned for secrets and never was runs in full, so its copy is
        redacted. Anything unknown fails closed, to the full run.
        """
        return (
            event_type == EventTypes.UPDATE_RECORD.value
            and not event_data.get("forceReindex")
            and not event_data.get("vectorDbOnly")
            and not event_data.get("stages")
            and not store_only
            and current_run() is None
            and not is_code
            and not is_sql
            and record.get("indexingStatus") == ProgressStatus.COMPLETED.value
            and record.get("hasIndexedCopy") is True
            and not enrichment_cut_short(record)
            and bool(record.get("virtualRecordId"))
            and bool(content_rev)
            and record.get("contentRev") == content_rev
            and not (scans_for_secrets and record.get("secretsRedacted") is None)
        )

    def _pipeline_label(self) -> str:
        return (
            parser_identity.PIPELINE_SERVICE if self._use_service_pipeline() else parser_identity.PIPELINE_IN_PROCESS
        )

    @classmethod
    def _reads_as_lines(
        cls, connector: str | None, route: Route | None, record_name: str, code_ext: str | None, extension: str | None,
        event_data: Mapping[str, Any], content: object, record_type: str | None = None,
    ) -> bool:
        """Whether a repository file is indexed as its own lines: no reader of the parsing service is involved."""
        if record_type == "CODE_FILE" and not plan_reads_as_lines(record_name, code_ext, extension):
            return False  # the code route reads this code file as code (a grammar, or line spans), whatever mime was stored
        if has_grammar(record_name, code_ext, extension):
            # Source the code route parses with a grammar is code. A mime that routes it elsewhere (text/html for a .cc) is the
            # connector's mislabel and is not corrected here: that file keeps the reader its mime names.
            return False
        return bool(content) and (
            reads_as_source_text(connector, route, record_name)
            or cls._repository_code_file_as_lines(connector, route, record_name, code_ext, extension, event_data, content)
        )

    @classmethod
    async def _judge_before_dedup(
        cls, connector: str | None, route: Route | None, record_name: str, code_ext: str | None, extension: str | None,
        event_data: Mapping[str, Any], content: object, record_type: str | None = None, *,
        scans_for_secrets: bool = False, reads_as_code_file: bool = False, service: bool = False, bounds_text: bool = False,
        plan_code: Callable[[bytes], Awaitable[CodeFilePlan]] | None = None,
    ) -> PreDedupJudgement:
        """The refusal a repository file gets on its bytes, decided once, before the same-bytes skip and the dedup.

        A file refused by its route (an LFS pointer, generated or binary content, over the size limit) must never share a finished
        twin's copy, so it is judged where the twin is chosen, on exactly the bytes its route will judge: a str buffer as the event
        strips it, and a code repository's file redacted of its credentials first (``_redact_code_secrets``, without its
        writes). Only bytes already in memory are read: a spooled file is not judged here. The lines route judges by
        ``repository_skip``, the code route by ``plan_code_file``, as each does when it reads the file. The code planner judges a
        file only where it will run: in process that is a file whose dispatch route is the code route (a mime that routes it
        elsewhere, ``text/html`` for a ``.py``, keeps its reader and its own limits), and through the parsing service every
        file read as a code file (the service path plans it whatever its mime). ``bounds_text`` says the event caps the text of a
        ``.log``/``.cfg`` before any reader sees it (``bound_text``): a file the lines route does not read is judged as capped.
        ``plan_code`` is the code route's own planner (``processor.plan_repository_code`` for these bytes); without it the plain
        ``plan_code_file``, which never plans symbols-only."""
        if not isinstance(content, (str, bytes, bytearray)):
            return PreDedupJudgement()
        if scans_for_secrets and connector == Connectors.CUSTOM_SOURCE.value and route not in _DOCUMENT_ROUTES:
            given = content.strip().encode("utf-8") if isinstance(content, str) else bytes(content)
            if (refused := pushed_source_skip(given)) is not None:
                return PreDedupJudgement(skip=(refused, len(given)))
        code_planned = route is Route.CODE or (service and reads_as_code_file)
        if isinstance(content, str) and not (code_planned or reads_as_source_text(connector, route, record_name)):
            return PreDedupJudgement()  # no route that judges a file reads this one: nothing is encoded for it
        raw = content.strip().encode("utf-8") if isinstance(content, str) else bytes(content)
        if not raw:
            return PreDedupJudgement()  # empty (after the strip): the event marks it empty, as the lines route reads nothing of it
        redacted, result = raw, None
        if scans_for_secrets:
            redacted, result = await asyncio.to_thread(redact_secrets_bytes, raw)
        # The copies are kept only for the redaction that follows, which reuses them; a file that is not redacted keeps none.
        judgement = PreDedupJudgement(raw=raw, redacted=redacted, result=result) if scans_for_secrets else PreDedupJudgement()
        file_path = event_data.get("filePath")
        if cls._reads_as_lines(connector, route, record_name, code_ext, extension, event_data, redacted, record_type):
            skip = repository_skip(record_name, file_path, redacted) or await cls._generated_role_skip(plan_code, redacted)
            size = len(redacted)
        elif code_planned:
            planned = redacted
            if bounds_text:
                planned = (await bound_text(redacted))[0]
                planned = planned.encode("utf-8") if isinstance(planned, str) else bytes(planned)
            size = len(planned)
            plan = await plan_code(planned) if plan_code is not None else plan_code_file(
                *labels_that_type(connector, record_name, file_path), code_ext, planned,
                repository_file=is_judged_by_name({"recordType": record_type, "connectorName": connector}),
                repository_connector=is_repository_connector(connector),
            )
            skip = plan if plan.route is CodeFileRoute.SKIP else None
            judgement.symbols_only = plan.symbols_only
        else:
            skip, size = None, 0
        judgement.skip = None if skip is None else (skip, size)
        return judgement

    @staticmethod
    async def _generated_role_skip(
        plan_code: Callable[[bytes], Awaitable[CodeFilePlan]] | None, content: bytes,
    ) -> CodeFilePlan | None:
        """The code planner's "skipped as generated" for a file read as lines: a data or text file the connector gave the
        generated role, with "Index Generated Code" on, has no symbols to keep and is never embedded (``plan_repository_code``)."""
        if plan_code is None:
            return None
        plan = await plan_code(content)
        return plan if plan.skip_cause is SkipCause.GENERATED else None

    @staticmethod
    def _repository_code_file_as_lines(
        connector: str | None, route: Route | None, record_name: str, code_ext: str | None, extension: str | None,
        event_data: Mapping[str, Any], content: object,
    ) -> bool:
        """Whether a repository file read on the code path (a CODE_FILE, which GitHub and GitLab store as ``text/plain``) is a data or
        text file with no grammar: it takes the lines route whatever its stored mime, as its parser label says.

        Generated, LFS-pointer and line-delimited files are skipped with their reason here as on the code path."""
        if route is not Route.CODE or not is_repository_connector(connector) or is_document_name(record_name):
            return False
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)  # type: ignore[call-overload]
        plan = plan_code_file(record_name, event_data.get("filePath"), extension, data, repository_file=True)
        return plan.route in (CodeFileRoute.STRUCTURED, CodeFileRoute.TEXT)

    async def _files_document(self, record_key: str) -> dict[str, Any] | None:
        """The ``files`` document of a record: the graph keeps the file's extension there, not on the ``records`` node."""
        return await self.graph_provider.get_document(record_key, CollectionNames.FILES.value, raise_on_error=True)

    async def _parser_gate(
        self, record: Mapping[str, Any], record_id: str, *, event_labels: tuple[Any, ...] | None = None,
    ) -> tuple[bool, str | None]:
        """``(skip allowed, identity to adopt)`` for a same-bytes update, from the parser that built the indexed copy.

        The record is judged as the graph holds it now (never by the event's payload, which can be older), through the same
        derivation that stored the identity. An identity that is not tracked on the graph side, or a record with no identity
        while the identity is not being written (the setting off), skips as it always did whatever is stored. An absent identity skips and is adopted. A stale one
        (the copy was rebuilt or moved by a writer that stored none) runs in full, as does a known one of another parser.
        A graph read that fails runs in full.
        """
        if not parser_identity.identity_write_enabled():
            # Off: no identity is written, so a stored one cannot be kept current (a run that rebuilds the copy leaves it stale and
            # nothing re-stamps it). Stored identities are ignored: the skip is the one the same bytes alone give, as before
            # (a repository file's old copy is rebuilt by a re-index, which is never a same-bytes skip).
            return True, None
        if event_labels is not None and parser_identity.path_decides(*event_labels, service=self._use_service_pipeline()):
            # The event's file path decides the parser and the graph holds no path: the copy cannot be judged from the record,
            # so the update runs in full, and no identity is adopted.
            return False, None
        stored = record.get(parser_identity.IDENTITY_FIELD)
        has_stored = isinstance(stored, str) and bool(stored)
        try:
            file_doc = await self._files_document(record_id)
            key = parser_identity.graph_parser_key(record, file_doc, service=self._use_service_pipeline())
        except Exception as exc:
            self.logger.warning(
                "Record %s: the parser of its indexed copy could not be checked (%s); running it in full",
                record_id, type(exc).__name__,
            )
            return False, None
        if key is None:
            # Not tracked now: nothing to adopt. A copy a tracked parser built (an identity is stored) is not this one's.
            if not has_stored:
                return True, None
            known = parser_identity.known_identity(record)
            # It is skipped only against a copy the same untracked parser built: the stored key names its parser.
            untracked = parser_identity.graph_untracked_key(record, file_doc, service=self._use_service_pipeline())
            return (known is not None and parser_identity.key_of(known) == untracked), None
        if not has_stored:
            if parser_identity.is_source_text_key(key):
                return False, None  # an unlabelled copy of a repository file is the old rendering: rebuilt, not adopted
            return True, f"{self._pipeline_label()}:{key}"
        known = parser_identity.known_identity(record)
        return (known is not None and parser_identity.key_of(known) == key), None

    async def _reads_as_source_text_now(self, record: Mapping[str, Any], record_id: str) -> bool:
        """Whether the record, as the graph holds it, is a repository file read as its own lines (a graph read only for those)."""
        if not is_repository_connector(record.get("connectorName")):
            return False
        try:
            key = parser_identity.graph_parser_key(
                record, await self._files_document(record_id), service=self._use_service_pipeline(),
            )
        except Exception as exc:
            self.logger.warning("Record %s: its parser could not be checked (%s); running it in full", record_id, type(exc).__name__)
            return True
        return parser_identity.is_source_text_key(key)

    async def _adopt_parser_identity(self, record: Mapping[str, Any], record_id: str, identity: str) -> None:
        """Label an unlabelled copy with the parser the record reads as now, once, only while nothing has moved."""
        indexed_at, vrid, rev = record.get("lastIndexTimestamp"), record.get("virtualRecordId"), record.get("contentRev")
        fields = parser_identity.indexed_parser_fields(
            identity, parser_identity.SOURCE_ADOPTED, at=indexed_at if isinstance(indexed_at, int) else 0, vrid=vrid,
        )
        if not fields or isinstance(indexed_at, bool) or not isinstance(indexed_at, int) or not rev:
            return
        try:
            adopted = await self.graph_provider.update_node_fields_if(
                record_id, CollectionNames.RECORDS.value, fields,
                [
                    Cond("contentRev", EQ, rev), Cond("lastIndexTimestamp", EQ, indexed_at),
                    Cond("virtualRecordId", EQ, vrid), Cond(parser_identity.IDENTITY_FIELD, IS_NULL),
                ],
            )
        except Exception as exc:
            self.logger.warning("Record %s: parser identity not adopted (%s)", record_id, type(exc).__name__)
            return
        if not adopted:
            self.logger.info("Record %s moved while its parser identity was adopted; left as it is", record_id)

    async def _twin_shares_parser(self, doc: Mapping[str, Any], twin: Mapping[str, Any]) -> bool:
        """Whether this record may take a twin's copy (or wait behind a twin still building it), by the parser.

        Judged only while the identity is written. A known twin identity is compared with the record's graph type; an
        unknown or in-flight twin by its own graph type. A graph read that fails raises (the event is retried).
        A repository file indexed to no points (a catalog, anything under ``locale/``) never shares with one that gets points.
        """
        if _gets_no_points(doc) != _gets_no_points(twin):
            return False
        if not parser_identity.identity_write_enabled():
            # Only a repository file read as its own lines is judged: a twin is shared when its copy is labelled as built so.
            if not await self._reads_as_source_text_now(doc, _record_key(doc)):
                # Another connector's file keeps its own reader: a copy labelled as a repository file's lines is not its copy.
                known = parser_identity.known_identity(twin)
                if known is not None:
                    return not parser_identity.is_source_text_key(parser_identity.key_of(known))
                # No label (none is written while identity writes are off): the graph type of a repository twin says how its copy
                # was built. Any other twin was never read as lines, so nothing is read for it.
                if not is_repository_connector(twin.get("connectorName")):
                    return True
                twin_key = parser_identity.graph_parser_key(
                    twin, await self._files_document(_record_key(twin)), service=self._use_service_pipeline(),
                )
                return not parser_identity.is_source_text_key(twin_key)
            return parser_identity.twin_may_share(
                parser_identity.source_text_key(doc.get("recordName")), twin, None,
            ) or await self._finished_twin_holds_its_lines(doc, twin)
        if parser_identity.run_path_decided():
            # This record's own file path decides its parser and the graph holds no path: the graph keys cannot say whether
            # the copy is the same parser's, whatever they are.
            return False
        record_key = parser_identity.graph_parser_key(
            doc, await self._files_document(_record_key(doc)), service=self._use_service_pipeline(),
        )
        if record_key is None:
            return False
        twin_key = None
        if parser_identity.known_identity(twin) is None:
            twin_key = parser_identity.graph_parser_key(
                twin, await self._files_document(_record_key(twin)), service=self._use_service_pipeline(),
            )
        shares = parser_identity.twin_may_share(record_key, twin, twin_key)
        if not shares:
            self.logger.info(
                "Duplicate %s is read by another parser than %s; indexing it itself", _record_key(twin), _record_key(doc),
            )
        return shares

    async def _finished_twin_holds_its_lines(self, doc: Mapping[str, Any], twin: Mapping[str, Any]) -> bool:
        """Whether an unlabelled, finished twin of a file that gets no points holds the file's own lines, by its stored blocks.

        Not by its lack of points: re-embedding an older copy, a Markdown rendering, takes its points away and leaves its
        blocks as they were. A copy that cannot be read is not shared.
        """
        if not (
            twin.get("indexingStatus") == ProgressStatus.COMPLETED.value
            and parser_identity.known_identity(twin) is None
            and _has_no_points_at_all(doc) and _has_no_points_at_all(twin)
            and parser_identity.source_text_key(doc.get("recordName")) == parser_identity.source_text_key(twin.get("recordName"))
        ):
            return False
        try:
            stored = await self.processor.load_stored_blocks(str(twin.get("virtualRecordId") or ""), current_org_id())
        except Exception as exc:
            self.logger.warning("Stored copy of %s could not be read (%s); not sharing it", _record_key(twin), type(exc).__name__)
            return False
        return stored is not None and holds_plain_lines(
            stored, DataFormat.CODE if packs_source_lines(doc.get("recordName")) else DataFormat.TXT)

    async def _skip_same_bytes(self, record: Mapping[str, Any], record_id: str, *, record_events: bool = False) -> bool:
        """Settle a same-bytes update without parsing or embedding; False when it must run in full.

        0. The record's own points are still in the store (a cleanup or reset of the index leaves a COMPLETED record with none).
        1. The membership sync: a full update ends in one, and the update may be the sign that the
           record's connector, groups or permissions changed under the same bytes.
        2. An unforced redrive of the stages after embed that did not finish (failed or paused). A
           finished stage is not claimed, so statuses and `reason` stay; the claim never resets the
           revision's pause budget (only a forced one does).
        3. The delivery is remembered in the replay set, as the record's COMPLETED write would.

        A revision the stage runtime never saw (a lost hand-off, or content indexed before it existed)
        is not skipped: the full run dispatches every stage. A sync, redrive or state read that fails
        raises ``SameBytesSkipPending``: the record is left untouched and the delivery handed back.
        """
        ingress = self.stage_ingress
        if ingress is None:
            return False
        vrid, rev = str(record["virtualRecordId"]), str(record["contentRev"])
        try:
            if await ingress.handoff_lost(record):
                return False
            # The record's points must still be in the store: after a cleanup or a reset of the index its status still says
            # COMPLETED while its vectors are gone (or were never written under the live epoch), and skipping would keep it
            # unsearchable until a reindex reaches it. No point of its own, or nothing to ask: run in full, which embeds under
            # the index's current precision and epoch.
            pipeline = self._indexing_pipeline()
            try:
                org_id = org_for_filter()
            except OrgRequired:
                return False
            if pipeline is None or org_id not in await pipeline.orgs_holding_points(vrid):
                return False
            await self.sync_vector_membership(vrid)
            dispatched = await ingress.redrive_unchanged(vrid, rev, record, record_events=record_events)
        except Exception as exc:
            # The record is indexed and stays as it is: no status is written and nothing is re-indexed
            # (a full run of a type not reconciled block by block replaces its vrid and takes its points
            # out before it parses). The delivery is handed back instead; the broker's backstop bounds it.
            self.logger.warning(
                "Record %s: the same-bytes skip could not finish (%s); handing the update back, record untouched",
                record_id, type(exc).__name__,
            )
            raise SameBytesSkipPending(
                f"{record_id}: same-bytes skip could not finish: {type(exc).__name__}",
                delay_s=SAME_BYTES_SKIP_RETRY_DELAY_S,
            ) from exc
        if dispatched is None:
            return False
        self.logger.info(
            "Record %s: same content as its indexed revision %s; parse and embed skipped, %d stage(s) re-dispatched",
            record_id, rev, len(dispatched),
        )
        completed_at = record.get("lastIndexTimestamp")
        if isinstance(completed_at, int):
            await replay_set.note_record_completed(record_id, completed_at, self.logger)
        return True

    async def _restore_indexed_fields(
        self,
        record: Mapping[str, Any],
        record_id: str,
        content: bytes | str | None,
        content_rev: str,
        *,
        spool: SpoolHandle | None = None,
        md5: str | None = None,
    ) -> None:
        """After a same-bytes skip, put back ``parsingStatus`` and ``md5Checksum`` when the write that sent the update
        reset them: a Collection file replaced with the same bytes is saved again with neither (``NOT_STARTED``, no
        checksum), and the skip runs no parse to set them. The record stays in duplicate detection only with its checksum.

        Only while the record is still COMPLETED at this revision, so a run of other bytes that started meanwhile keeps its
        own values. Not the delivery's business: a failure is logged and the update is still settled."""
        try:
            fields: dict[str, Any] = {}
            if record.get("parsingStatus") != ProgressStatus.COMPLETED.value:
                fields["parsingStatus"] = ProgressStatus.COMPLETED.value
            if content or spool is not None:  # as `_check_duplicate_by_md5`: no bytes, no checksum
                if md5:
                    pass
                elif spool is not None:
                    md5 = await self._spooled_md5(
                        spool, record.get("recordType"), record.get("mimeType"), record.get("connectorName"),
                        record.get("recordName"),
                    )
                else:
                    data = content.encode("utf-8") if isinstance(content, str) else content
                    md5 = await offload_if_large(
                        self._hash_for_dedup, data, record.get("recordType"), record.get("mimeType"), record.get("connectorName"),
                        record.get("recordName"),
                    )
                if md5 and record.get("md5Checksum") != md5:
                    fields["md5Checksum"] = md5
            # The bytes indexed are this revision's too, so its next duplicate update is skipped before a download.
            fields.update({k: v for k, v in indexed_revision_fields(record_id).items() if record.get(k) != v})
            if not fields:
                return
            match = {"contentRev": content_rev, "indexingStatus": ProgressStatus.COMPLETED.value}
            if await self.graph_provider.update_node_fields_if_match(record_id, CollectionNames.RECORDS.value, fields, match):
                self.logger.info("Record %s: restored %s after a same-bytes skip", record_id, ", ".join(sorted(fields)))
        except Exception as exc:
            self.logger.warning("Record %s: could not restore the parsing status and checksum after a same-bytes skip: %s", record_id, error_text(exc))

    async def _release_abandoned_vrid(self, org_id: str, virtual_record_id: str) -> None:
        """Release a copy this run no longer needs: its points, then its stored content, then its mapping row.

        Awaited, so the release finishes before the event goes on. A failure is logged and swallowed: the copy's mapping row
        (or the marker the release wrote) stays for the orphan sweep, which retries it."""
        if not virtual_record_id or not isinstance(virtual_record_id, str):
            return
        pipeline = self._indexing_pipeline()
        if pipeline is None:
            self.logger.error(
                "No indexing pipeline available — abandoned VRID %s was not released",
                virtual_record_id,
            )
            return
        try:
            await pipeline.release_abandoned_virtual_record(org_id, virtual_record_id)
        except Exception as e:
            # Logged once, without the error's text (a storage error can echo a path or a name), at its class's level: the
            # orphan sweep retries it, so an outage is a WARNING and only our own bug an ERROR.
            log_failure(
                self.logger, "index.abandoned_release_failed", e,
                virtual_record_id=virtual_record_id, include_error_text=False,
            )

    async def _held_by_another_record(
        self, record_id: str, org_id: str | None, virtual_record_id: str, *, same_bytes_md5: str | None = None,
    ) -> bool:
        """Whether a record other than ``record_id`` holds the virtual record, so this run must not rewrite it.

        Read under the virtual record's guard, which a duplicate attach holds from its read of the twin to its write: an attach
        is either seen here or reads the twin afterwards, when this run's checksum and status are already on it. A trashed
        record counts (a restore reads this content) and so does every other holder; a failed read raises.

        ``same_bytes_md5``: for a run that writes its bytes over a copy meant to hold them already: a holder recorded with this
        checksum holds those bytes and does not count. One with another, or none, does.
        """
        async with guard_virtual_record(f"isolate:{record_id}", org_id or current_org_id(), virtual_record_id):
            holders = await self.graph_provider.get_records_by_virtual_record_id(
                virtual_record_id, raise_on_error=True, visibility=RecordVisibility.ALL
            )
            others = [holder for holder in holders if holder != record_id]
            if not (others and same_bytes_md5):
                return bool(others)
            rows = await self.graph_provider.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "id", others, ["md5Checksum"], raise_on_error=True
            )
        return sum(row.get("md5Checksum") == same_bytes_md5 for row in rows) != len(others)

    async def _begin_swap(
        self, doc: dict[str, Any], old_vrid: str, new_vrid: str, org_id: str, *, forced: bool,
    ) -> None:
        """Name the vrid this run writes as the record's pending one, leaving ``virtualRecordId`` on the old copy.

        A compare-and-set against what this run read (the vrid it replaces and the pending one it takes over): when another run
        committed or took over meanwhile, the write is refused and the event is retried from the record's current state.
        The pending vrid of an earlier run is released only after the write won, through the holder-checked deleters."""
        record_id = _record_key(doc)
        earlier = keep_old_copy.pending_of(doc)
        won = await self.graph_provider.update_node_fields_if_match(
            record_id,
            CollectionNames.RECORDS.value,
            {PENDING_VIRTUAL_RECORD_ID: new_vrid},
            {"virtualRecordId": old_vrid, PENDING_VIRTUAL_RECORD_ID: earlier},
        )
        if not won:
            raise IndexingError(
                "The record changed while its replacement copy was being started; the event is retried",
                details={"record_id": record_id},
            )
        doc[PENDING_VIRTUAL_RECORD_ID] = new_vrid
        keep_old_copy.begin_swap(keep_old_copy.SwapRun(record_id, org_id, old_vrid, new_vrid, forced))
        if earlier and earlier not in (new_vrid, old_vrid):
            await self._release_abandoned_vrid(org_id, earlier)

    async def _clear_pending(self, doc: dict[str, Any]) -> None:
        """The record ends this run as a copy of another record's, or without indexing: it has no replacement copy pending any more. The
        field goes (never null), so a commit of an earlier run of the record, which expects it, is refused."""
        pending = keep_old_copy.pending_of(doc)
        if not pending:
            return
        await self.graph_provider.update_node_fields_if_match(
            _record_key(doc), CollectionNames.RECORDS.value, {}, {PENDING_VIRTUAL_RECORD_ID: pending}, unset=[PENDING_VIRTUAL_RECORD_ID]
        )
        doc.pop(PENDING_VIRTUAL_RECORD_ID, None)

    async def _discard_embed_marker(self, doc: dict[str, Any], marker: dict[str, Any], org_id: str) -> None:
        """End an interrupted run's marker when the record turns out to need no indexing.

        The record now sits on another vrid (it was attached to a finished twin), so the points the
        interrupted run wrote under the marker's vrid belong to nobody; the cleanup removes them
        once it has confirmed that no record uses that vrid.
        """
        self._require_persisted(
            await self.update_record_fields(doc, cleared_fields()),
            "Failed to clear the embedding marker of record",
            doc,
        )
        await self._clear_pending(doc)
        orphaned = marker.get(EMBED_VRID)
        if orphaned and orphaned != doc.get("virtualRecordId"):
            await self._release_abandoned_vrid(org_id, orphaned)

    async def _write_page_count(
        self,
        record_id: str,
        content_rev: str | None,
        pages: object,
    ) -> None:
        """Record the page count of the PDF revision being parsed, only while the record is still on that revision.

        Written on every attempt, even when the record held this count before it: the attempt's own start write drops a count
        when the record moved to another revision in between, and the snapshot read before it cannot tell.

        Not an attempt's business: a failure here is logged and never fails the record. A parse-now store-only run
        writes no status, so it is matched on the revision alone."""
        count = page_count_of(pages)
        if count is None or content_rev is None:
            return
        match: dict[str, Any] = {"contentRev": content_rev}
        if not store_only_active():
            match["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
        try:
            await self.graph_provider.update_node_fields_if_match(
                record_id, CollectionNames.RECORDS.value, {PAGE_COUNT: count}, match
            )
        except Exception as error:  # diagnostic only
            self.logger.warning("Could not record the page count of %s: %s", record_id, error_text(error))

    async def _finish_stale_fallback_note(self, record_id: str, *, completed: bool) -> None:
        """End of an in-process run that began with a parse's note on the record (read as plain text, or pages not read whole).

        The note goes once the run completed and wrote no fresh note of its own (a fresh one stays); a run that failed or
        timed out keeps the explanation of the copy that is still indexed."""
        doc = self.stale_fallback_notes.pop(record_id, None)
        noted = getattr(self.processor, "fallback_noted", None)
        fell_back = isinstance(noted, set) and record_id in noted
        if isinstance(noted, set):
            noted.discard(record_id)
        if doc is not None and completed and not fell_back and is_clearable_parse_note(doc.get(INDEXING_NOTE_FIELD)):
            await self.update_record_fields(doc, {INDEXING_NOTE_FIELD: None})

    async def _persist_parsing_completed(
        self, record_doc: dict[str, Any], pages: object, content_rev: str | None = None, note: str | None = None,
    ) -> None:
        """``parsingStatus=COMPLETED``, with the page count the parsing service reported in the same conditional write
        while the record is still on this revision and attempt. When nothing matches, the plain status write runs, as
        before, without a count. ``content_rev`` is the revision of the bytes that were parsed, never the one of the record read
        afterwards: a record that moved to another revision while the service parsed matches nothing."""
        fields: dict[str, Any] = {"parsingStatus": ProgressStatus.COMPLETED.value}
        # A file read as plain text, with pages not read whole, or with a table cut by the row cap, says so; a later
        # revision that needs none of these drops the note it left.
        if note is not None:
            fields[INDEXING_NOTE_FIELD] = note
        elif is_clearable_parse_note(record_doc.get(INDEXING_NOTE_FIELD)) or is_row_cap_note(record_doc.get(INDEXING_NOTE_FIELD)):
            fields[INDEXING_NOTE_FIELD] = None
        count = page_count_of(pages)
        record_id = _record_key(record_doc)
        # The note, written or cleared, and the page count belong to the revision that was parsed: they are written
        # only while the record is still on it. Where that cannot be checked or does not hold, the note field is left
        # as it is (a newer revision's own fallback may have written it).
        if (count is not None or INDEXING_NOTE_FIELD in fields) and record_id and content_rev is not None:
            match: dict[str, Any] = {"contentRev": content_rev}
            if not store_only_active():
                match["indexingStatus"] = ProgressStatus.IN_PROGRESS.value
            conditional = {**fields, PAGE_COUNT: count} if count is not None else dict(fields)
            shaped = shape_status_write(conditional)
            try:
                if await self.graph_provider.update_node_if_unchanged(record_id, CollectionNames.RECORDS.value, shaped, record_doc, match):
                    record_doc.update(shaped)
                    return
            except Exception as error:  # fall back to the plain write
                self.logger.warning("Could not record the page count of %s with its status: %s", record_id, error_text(error))
            if note is not None:
                # The conditional write did not land, so this parse's note is not on the record; the next indexing writes it again.
                platform_events.emit("record.parse_note.write_failed", site="service")
                self.logger.warning("parse.note_write_failed", extra={"record_id": record_id, "where": "service"})
            fields.pop(INDEXING_NOTE_FIELD, None)
        await self.update_record_fields(record_doc, fields)

    async def _text_layer_from_ocr(
        self, org_id: str, record_id: str, pdf_binary: bytes, *, needs_ocr: bool
    ) -> OcrOutcome | None:
        """The generic OCR route's outcome for this PDF, or None when the org's AI mode keeps today's route."""
        if self.config_service is None or self.ai_mode_resolver is None:
            return None
        try:
            route = await ocr_selection.route_for_org(
                self.ai_mode_resolver, self.config_service, org_id, needs_ocr=needs_ocr, logger=self.logger
            )
            if route is None or not route.generic:
                return None
            limits = ocr_limits.limits_from_env()
            provider = ocr_selection.build_provider(
                route, limits=limits, config=self.config_service, logger=self.logger
            )
            return await ocr_pipeline.add_text_layer(pdf_binary, provider, limits, self.logger)
        except ocr_provider.OcrModelNotLocalError as exc:
            exc.doc_id = exc.record_id = record_id
            raise

    async def _image_ocr(
        self, org_id: str, record_id: str, image_type: object,
    ) -> tuple[ocr_provider.OcrProvider, ocr_limits.OcrLimits] | None:
        """The local OCR provider and caps that read a picture of ``image_type``, or None for today's image route
        (cloud, no mode gate, or a picture type the OCR route does not read)."""
        if (
            self.config_service is None or self.ai_mode_resolver is None
            or str(image_type or "").lower() not in ocr_images.OCR_IMAGE_TYPES
        ):
            return None
        try:
            route = await ocr_selection.route_for_org(
                self.ai_mode_resolver, self.config_service, org_id, needs_ocr=True, logger=self.logger
            )
            if route is None or not route.generic:
                return None
            limits = ocr_limits.limits_from_env()
            return ocr_selection.build_provider(route, limits=limits, config=self.config_service, logger=self.logger), limits
        except ocr_provider.OcrModelNotLocalError as exc:
            exc.doc_id = exc.record_id = record_id
            raise

    async def _dispatch_pdf_binary(
        self,
        record_name: str,
        record_id: str,
        record_version: int,
        connector: str,
        org_id: str,
        pdf_binary: bytes | None,
        virtual_record_id: str,
        event_type: str | None = None,
        prev_virtual_record_id: str | None = None,
        content_rev: str | None = None,
        after_inspection: Callable[[InspectedPdf], Awaitable[bool]] | None = None,
        inspected: InspectedPdf | None = None,
        leave_old_copy: Callable[[], Awaitable[None]] | None = None,
        spool: SpoolHandle | None = None,
        stored_layer: str | None = None,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """Route PDF bytes to OCR, pdfplumber+OpenCV, or Docling — whichever the
        existing PDF pipeline would pick for a native PDF.

        ``spool`` is the record's spool file, given instead of ``pdf_binary`` for a large download. The inspection
        reads it into bytes for its own length; only the layout parser then takes the file by its path, and it does
        so for a file the inspection did not rewrite. The OCR and Docling legs take bytes, so a file that goes there
        is held for them.

        ``after_inspection`` receives the inspected PDF and returns True when it refused the file (the page limit).
        ``inspected`` is an inspection the caller already took of these bytes: it is used as is, and ``after_inspection``
        is not run on it (the caller decided on it).
        ``stored_layer`` is the layered copy the record names for viewing when the run began (``ocr_viewing``).
        """
        self.logger.debug("Checking if PDF needs OCR processing")
        already_decided = inspected is not None and isinstance(inspected.page_count, int)
        if inspected is None:
            to_inspect = pdf_binary if spool is None else await asyncio.to_thread(spool.read_bytes)
            inspected = await inspect_untrusted_pdf(to_inspect, label=record_name)
            del to_inspect
        if not already_decided and after_inspection is not None:
            # A file only pdfium can open has no count from the inspection: take it from pdfium, so the page limit
            # decides before anything is persisted or indexed.
            inspected = await _with_page_count(inspected, record_name)
        if not already_decided and after_inspection is not None and await after_inspection(inspected):
            # The check refused the file: it has written the status and taken back the index.
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
            return
        if leave_old_copy is not None:
            await leave_old_copy()
        # The count of the bytes that are parsed (the pdfium rewrite when the file was repaired), written once per revision.
        await self._write_page_count(record_id, content_rev, inspected.page_count)
        # Every parser below reads the bytes that passed inspection.
        pdf_binary = inspected.content
        needs_ocr = inspected.needs_ocr
        pdf_size = len(pdf_binary)
        # The layout parser reads the file itself when the bytes that passed inspection are the file's own.
        from_file = spool is not None and not inspected.repaired
        ocr = await self._text_layer_from_ocr(org_id, record_id, pdf_binary, needs_ocr=needs_ocr)
        if (ocr is not None and ocr.layered) or stored_layer:
            await ocr_viewing.keep_layer(
                self.graph_provider,
                getattr(getattr(self.processor, "sink_orchestrator", None), "blob_storage", None),
                self.logger, org_id=org_id, record_id=record_id, virtual_record_id=virtual_record_id,
                content_rev=content_rev, outcome=ocr, stored=stored_layer,
            )
        if ocr is not None:
            # The generic OCR route decided per page and, where pages needed it, wrote a text layer into a copy:
            # that copy is parsed like any text PDF. The original bytes and the spool file stay as they were.
            needs_ocr = False
            if ocr.skipped:
                # The pages it could not read are said on the record, as a fresh note the end of the run keeps.
                await self.processor._note_unreadable_pages(record_id, sorted(ocr.skipped))
            if ocr.layered:
                pdf_binary, from_file = ocr.content, False
                pdf_size = len(pdf_binary)
        self.logger.debug("OCR requirement: %s", 'YES - Using OCR handler' if needs_ocr else 'NO - Using layout parser')

        if needs_ocr:
            # Skip docling and use OCR handler directly
            self.logger.debug("PDF needs OCR, skipping layout parser")
            async for event in self.processor.process_pdf_document_with_ocr(
                recordName=record_name,
                recordId=record_id,
                version=record_version,
                source=connector,
                orgId=org_id,
                pdf_binary=pdf_binary,
                virtual_record_id=virtual_record_id,
                event_type=event_type,
                prev_virtual_record_id=prev_virtual_record_id,
            ):
                if event.event == IndexingEvent.PARSING_COMPLETE:
                    pdf_binary = inspected = None
                yield event
            return

        # A PDF with a text layer is never sent to OCR, which costs one model
        # call per page: when Docling is not used or cannot read the file, the
        # local layout parser reads it instead.
        use_pdfplumber = os.environ.get("ENABLE_PDFPLUMBER_PROCESSOR", "false").lower() == "true"
        docling_unavailable: DoclingUnavailableError | None = None
        docling_attempted = False
        if use_pdfplumber:
            self.logger.debug("Using PdfPlumber+OpenCV processor (ENABLE_PDFPLUMBER_PROCESSOR=true)")
        elif not within_docling_size_limit(pdf_size):
            self.logger.debug("PDF is larger than Docling accepts; using the PdfPlumber+OpenCV processor")
        elif not docling_takes(pdf_size, inspected.page_count):
            self.logger.debug(
                "PDF has %d pages, more than Docling takes (%s=%d); using the PdfPlumber+OpenCV processor",
                inspected.page_count, MAX_PAGES_ENV, docling_max_pages(),
            )
        elif ocr is None and await needs_page_ocr_for_a_scan(pdf_binary, self.logger):
            # Docling keeps a scanned page as a picture without its text; the layout parser reads it with page OCR.
            self.logger.debug("PDF holds a scanned page; using the PdfPlumber+OpenCV processor")
        else:
            docling_attempted = True
            docling_failed = False
            yielded = False
            try:
                async for event in self.processor.process_pdf_with_docling(
                    recordName=record_name,
                    recordId=record_id,
                    pdf_binary=pdf_binary,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.DOCLING_FAILED:
                        docling_failed = True
                    else:
                        yielded = True
                        if event.event == IndexingEvent.PARSING_COMPLETE:
                            pdf_binary = inspected = None
                        yield event
            except (DoclingUnavailableError, DoclingParseError) as exc:
                # Only before Docling produced anything: after PARSING_COMPLETE a
                # second parse would index the record twice.
                if yielded:
                    raise
                # Swallowed (the PdfPlumber path runs next), so logged here once, without text. A record that waits for
                # Docling logs at its hand-back's INFO: the client already reported the outage itself at WARNING.
                log_failure(
                    self.logger, "index.parse_fallback", exc, level=getattr(exc, "log_level", None), parser="docling",
                    reason=exc.reason, status=exc.status_code, include_error_text=False,
                )
                if isinstance(exc, DoclingUnavailableError):
                    docling_unavailable = exc
            else:
                if not docling_failed:
                    return
                if yielded:
                    # Docling failed after its parse completed (building blocks or
                    # indexing): the file is released, and parsing it again would
                    # index the record twice. Retry the record instead.
                    raise IndexingError(
                        "Docling failed after parsing completed",
                        details={"record_id": record_id},
                    )
                # The processor already wrote index.parse_fallback for this sentinel.
                self.logger.debug("Docling could not read the PDF; using the PdfPlumber+OpenCV processor")

        if from_file and not docling_attempted:
            # Nothing else reads these bytes: the layout parser takes the file, so the copy the inspection made goes.
            pdf_binary = None
            inspected = dataclasses.replace(inspected, content=b"")
        parsed = False
        retry: DoclingUnavailableError | None = None
        try:
            async for event in self.processor.process_pdf_with_pdf_plumber(
                recordName=record_name,
                recordId=record_id,
                pdf_binary=pdf_binary,
                virtual_record_id=virtual_record_id,
                event_type=event_type,
                prev_virtual_record_id=prev_virtual_record_id,
                **self._spool_kw(spool if from_file else None),
            ):
                if event.event == IndexingEvent.PARSING_COMPLETE:
                    parsed = True
                    pdf_binary = inspected = None
                yield event
        except DocumentProcessingError as layout_exc:
            if (
                docling_unavailable is None
                or parsed
                or isinstance(layout_exc, PasswordProtectedError)
                or worker_gave_up_on(layout_exc)
            ):
                raise
            retry = docling_unavailable
        if retry is not None:
            # Docling may read what PdfPlumber could not: retry once it serves again, not a verdict on the file.
            # Raised outside the handler, so the layout error is not its __context__ for the classifier to read.
            raise retry

    @staticmethod
    def _reads_as_code_file(
        record_type: str | None, mime_type: str, code_ext: str | None, record_name: str
    ) -> bool:
        """True when ``Processor.process_code_document`` decides how a record is read.

        Source code always does. So does a repository file that would otherwise
        be parsed whole as text, or that is a generated file whatever its type
        (``package-lock.json`` would reach the JSON parser): that method caps
        the first and skips the second.
        """
        return parser_identity.reads_as_code_file(record_type, mime_type, code_ext, record_name)

    @staticmethod
    def _read_plan(
        record_type: str | None,
        mime_type: str,
        extension: str | None,
        file_path: str | None,
        record_name: str,
        gate_route: file_types.Dispatch | None,
    ) -> tuple[file_types.Dispatch | None, str | None, bool]:
        """``(dispatch, code_ext, reads_as_code_file)``: how a record is read, from its labels.

        *gate_route* is the reader the record handler's gate accepted the file for; it is used only
        where the labels name none, so a file the gate accepted is never refused here.
        """
        code_ext = file_types.code_extension(extension, file_path, record_name)
        reads_as_code_file = EventProcessor._reads_as_code_file(
            record_type, mime_type, code_ext, record_name
        )
        dispatch = file_types.legacy_route(
            mime_type, extension, code_ext=code_ext, reads_as_code_file=reads_as_code_file,
            is_code_file_record=record_type == RecordTypes.CODE_FILE.value,
        )
        if dispatch is not None and dispatch.file_type is not None and dispatch.file_type.ext_wins:
            # A docm, or a .log a repository stored as text/plain, is not source.
            reads_as_code_file = False
        if dispatch is None and gate_route is not None:
            # What the gate accepted is read as it judged it, never refused here.
            dispatch, reads_as_code_file = gate_route, gate_route.route is Route.CODE
        return dispatch, code_ext, reads_as_code_file

    async def _dispatch_stages(
        self, record: Record, event_type: str | None, *, defer_classify: bool = False
    ) -> None:
        """Hand the now-searchable record to the stage runtime."""
        if self.stage_ingress is None:
            raise RuntimeError("the pipeline stage runtime is not wired into this EventProcessor")
        with stage("stages.handoff"):
            _ = await self.stage_ingress.on_indexed(record, trigger=event_type, defer_classify=defer_classify)

    @staticmethod
    def _scans_for_secrets(
        record_type: str | None, *, reads_as_code_file: bool, connector: str | None = None, route: Route | None = None,
    ) -> bool:
        """Every file read as text from a code repository, whatever parser reads it (S-2).

        Credentials sit in .env, docker-compose.yml, values.yaml and appsettings.json
        at least as often as in source; those reach the JSON/YAML/XML/Markdown
        parsers, not the code one, and a pushed repository stores them as FILE records.
        A repository's PDF, Office file or attachment of another type is not text and
        is read as it arrived. Binary content is left as it is by the scanner.
        """
        return (
            reads_as_code_file or record_type == RecordTypes.CODE_FILE.value
            or (is_repository_connector(connector) and (route in READ_AS_TEXT_ROUTES or route is Route.PLAIN_TEXT))
        )

    async def _redact_code_secrets(
        self, doc: dict[str, Any], record_name: str, content: bytes | str, *, scanned: PreDedupJudgement | None = None,
    ) -> bytes | str | None:
        """Strip credentials from a code file before anything indexes it (S-2).

        ``scanned`` is the pre-dedup judgement of the same text: its redaction is reused, so the file is scanned once.
        None for a file too large to scan: it is not indexed, never indexed unscanned."""
        raw = content.encode("utf-8") if isinstance(content, str) else content
        # Binary (as the scanner and the readers judge it) is left as it is at any size, not refused as too large.
        if len(raw) > MAX_SCAN_BYTES and not looks_binary(raw):
            return None
        if scanned is not None and scanned.result is not None and scanned.raw == raw:
            redacted, result = scanned.redacted, scanned.result
        else:
            redacted, result = await asyncio.to_thread(redact_secrets_bytes, raw)
        if result.count:
            self.logger.info(
                "Redacted %s secret(s) (%s) from %s before indexing",
                result.count, ", ".join(result.kinds), _record_key(doc),
            )
        # Written even when 0: its presence is what tells dedup the content was scanned.
        if result.count != doc.get("secretsRedacted"):
            await self.update_record_fields(doc, {"secretsRedacted": result.count})
        return redacted if result.count else content

    def _use_service_pipeline(self) -> bool:
        """Return True when the new HTTP service pipeline should be used."""
        return (
            self.parsing_client is not None
            and self.extraction_client is not None
            and self.sink_orchestrator is not None
            and parser_identity.service_pipeline_configured()
        )

    async def _orchestrate_via_services(
        self,
        record_id: str,
        org_id: str,
        virtual_record_id: str,
        record_name: str,
        mime_type: str,
        extension: str,
        event_type: str,
        prev_virtual_record_id: str | None,
        file_content: bytes,
        *,
        is_code: bool = False,
        file_path: str | None = None,
        content_rev: str | None = None,
        language: str | None = None,
        late_page_limit: Callable[[InspectedPdf], Awaitable[bool]] | None = None,
        leave_old_copy: Callable[[], Awaitable[None]] | None = None,
        allow_remote_fetch: bool = True,
        symbols_only: bool = False,
        redact_secrets: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """New orchestration path: parse → index → enrich via standalone services.

        ``symbols_only``: a generated file indexed for code navigation (``plan_repository_code``): projected and stored,
        never embedded, reconciled or handed to the stages.

        1. POST /api/v1/parse → BlocksContainer (Parsing Service, port 8092)
        2. VectorStore + BlobStorage via SinkOrchestrator.index()
        3. Hand the record to the stage runtime: the classify stage calls the
           Extraction Service (port 8093) and writes the enrichment.

        Documents are searchable after step 2 regardless of what classification does.
        """
        from app.events.processor import (
            convert_record_dict_to_record,
            stamp_parse_outcome,
        )
        from app.modules.transformers.transformer import (
            TransformContext,
        )

        if self.parsing_client is None or self.extraction_client is None or self.sink_orchestrator is None:
            raise RuntimeError("Service pipeline requires the parsing, extraction and sink clients")

        # ── Step 1: Parse ────────────────────────────────────────────────────
        self.logger.debug(
            "Sending %s to Parsing Service (mime=%s ext=%s)", record_id, mime_type, extension
        )
        # Pushed content takes the lightweight parsers, whatever PARSER_BACKEND says.
        provider = ParserProvider(
            (allow_remote_fetch and os.getenv("PARSER_BACKEND")) or ParserProvider.DEFAULT.value
        )
        # What the paid calls of this revision use is listed in its manifest, for retention by reference.
        paid_run = start_run(content_revision(bytes(file_content)), "index")
        # An org whose AI mode turns table summaries off gets plain tables from the parsing service; any other request
        # stays exactly as it was.
        plain_tables = not await indexing_allows(TABLE_LLM, org_id)
        try:
            parse_result = await self._parse_or_hand_back(
                record_id=record_id,
                org_id=org_id,
                record_name=record_name,
                mime_type=mime_type,
                extension=extension,
                file_content=file_content,
                provider=provider,
                file_path=file_path,
                content_rev=content_rev,
                skip_table_enrichment=plain_tables,
                allow_remote_fetch=allow_remote_fetch,
                language=language,
                redact_secrets=redact_secrets,
            )
        except BaseException:
            # Only wait for a pending wait-reason write: the failure path writes the record's reason next, and a late
            # write must not land after it.
            await settle_wait_reason(clear=False)
            raise
        await settle_wait_reason()
        # The parsing service has the file; the blocks are what is left to index. The bytes are kept only until the page limit has
        # decided, when it still has to (a parser that reports no page count is counted by pdfium on them).
        held_for_count = file_content if late_page_limit is not None else None
        content_size = len(file_content)
        file_content = None
        block_container = parse_result.block_container
        if block_container is None:
            raise RuntimeError(f"Parsing service returned no block container for record {record_id}")
        if symbols_only and (parse_result.metadata or {}).get("skipped"):
            # The code parser read the file as plain text (too many definitions, a timeout): generated code is never embedded,
            # so one the code graph cannot hold is not indexed at all, as on the in-process route.
            async for event in self.processor._skip_code_file(
                record_name, record_id, content_size, SkipCause.TOO_LARGE.value, GENERATED_NOT_PARSED,
                org_id=org_id, virtual_record_id=virtual_record_id,
            ):
                yield event
            return
        # IndexingPipeline.apply validates the in-process path; this path never
        # calls it, so without this a malformed container reaches every sink.
        from app.modules.transformers.block_container_validator import (
            BlockContainerValidator,
        )
        BlockContainerValidator(
            logger=self.logger,
            record_id=record_id,
            virtual_record_id=virtual_record_id,
            record_name=record_name,
        ).validate(block_container)
        self.logger.debug(
            "Parsing complete via provider '%s' (%d blocks)",
            parse_result.provider_used.value if parse_result.provider_used else "unknown",
            len(block_container.blocks),
        )

        parsed_pages = (parse_result.metadata or {}).get("page_count")
        if late_page_limit is not None and not isinstance(parsed_pages, int) and held_for_count:
            # The parser gave no count (pdfplumber leaves it out for a file it cannot open): the decision is not final yet, so
            # pdfium counts the bytes, as it does in process. Only when every counter fails is "proceed" the final decision.
            parsed_pages = (
                await _with_page_count(
                    InspectedPdf(content=bytes(held_for_count), needs_ocr=False, repaired=False, page_count=None), record_name
                )
            ).page_count
        held_for_count = None
        if late_page_limit is not None and isinstance(parsed_pages, int) and await late_page_limit(
            InspectedPdf(content=b"", needs_ocr=False, repaired=False, page_count=parsed_pages)
        ):
            # The page limit refused the file, as the whole-file inspection does on the in-process path: it has written the
            # status and taken back the index, and nothing the parse produced is persisted or indexed.
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
            return
        if leave_old_copy is not None:
            # The page limit let the file through, or no counter could count it (the documented hole): only now does the record
            # leave its old copy.
            await leave_old_copy()

        record_doc = await self.graph_provider.get_document(
            record_id,
            CollectionNames.RECORDS.value,
            # Otherwise a graph that cannot be read raises "not found after
            # parsing", which sends whoever reads it looking for a deletion.
            raise_on_error=True,
        )
        if record_doc is None:
            raise RecordDeletedError(record_id)

        # The count the page limit decided on (the parser's, else pdfium's), so the record carries it for the growth check.
        await self._persist_parsing_completed(
            record_doc, parsed_pages, content_rev,
            (parse_result.metadata or {}).get(INDEXING_NOTE_KEY) or row_cap_note(block_container.block_groups),
        )

        yield PipelineEvent(
            event=IndexingEvent.PARSING_COMPLETE,
            data=PipelineEventData(record_id=record_id),
        )

        store_only = store_only_active()
        if not block_container.blocks and not block_container.block_groups:
            self.logger.info(
                "Empty document for %s — marking EMPTY", record_id
            )
            if is_code and not store_only:
                # As process_code_document does: an emptied file kept its last
                # version's blocks, and their calls and imports stayed (B3).
                await self.processor._drop_code_blocks(record_id)
            empty_fields = {
                # parsingStatus is already COMPLETED from the write above.
                "indexingStatus": ProgressStatus.EMPTY.value,
                **indexed_copy_fields(ProgressStatus.EMPTY),
                **indexed_checksum_fields(record_id),
                **cleared_fields(),
                "extractionStatus": ProgressStatus.NOT_STARTED.value,
                "isDirty": False,
                # Nothing was read by OCR into an empty copy, whatever an earlier parse of this record was.
                "isVLMOcrProcessed": False,
            }
            swap_run = None if store_only else keep_old_copy.current_swap(record_id, virtual_record_id)
            swap_committer = getattr(self.sink_orchestrator or getattr(self.processor, "sink_orchestrator", None), "swap", None)
            if swap_run is not None and swap_committer is not None:
                # A replacement is pending: the old copy stays until the empty result commits (the record moves to the empty copy and the
                # old one is released after the grace), so a failed status write leaves the record on a copy that is still there.
                self._require_persisted(
                    await swap_committer.commit_document(record_doc, swap_run, shape_status_write(empty_fields)),
                    "Failed to persist EMPTY status for record",
                    record_doc,
                )
            else:
                if not store_only:
                    await self._drop_the_previous_vectors_of_an_emptied_record(
                        record_doc, prev_virtual_record_id or virtual_record_id, event_type
                    )
                self._require_persisted(
                    await self.update_record_fields(record_doc, empty_fields),
                    "Failed to persist EMPTY status for record",
                    record_doc,
                )
            if self.config_service is not None:
                # The revision is complete: its paid calls (a scan's page OCR) are listed in a final manifest.
                await complete_run(paid_run, self.config_service, self.logger, sweep=not store_only)
            yield PipelineEvent(
                event=IndexingEvent.INDEXING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )
            return

        # ── Build Record + TransformContext ─────────────────────────────────
        await self.update_record_fields(
            record_doc,
            {"indexingStatus": ProgressStatus.IN_PROGRESS.value},
        )

        record = convert_record_dict_to_record(record_doc)
        record.block_containers = block_container
        record.virtual_record_id = virtual_record_id
        record.org_id = org_id
        # Read whole by OCR only when the parsing service says its OCR parser did; page OCR on a text PDF is not that.
        stamp_parse_outcome(record, whole_document_ocr=bool((parse_result.metadata or {}).get("ocr_provider")))

        ctx = TransformContext(
            record=record,
            event_type=event_type,
            prev_virtual_record_id=prev_virtual_record_id,
            settings=run_settings(),
        )
        if symbols_only:
            mark_generated(block_container)
            ctx.settings = {**ctx.settings, SYMBOLS_ONLY: True}

        # A store-only run keeps no reconciliation metadata, so a later index embeds every block.
        if not (store_only or symbols_only):
            with stage("reconcile"):
                ctx.reconciliation_context = await IndexingPipeline.build_reconciliation_context(
                    ctx, self.logger, self.sink_orchestrator
                )

            # The classify stage enriches the record once it is searchable.
            ctx.settings = {**ctx.settings, ENRICHMENT_FOLLOWS: True}

        # Before indexing, which marks the record COMPLETED, and so also before
        # enrichment. COMPLETED is what tells the edge builder the repo has
        # drained; a file carrying it while its blocks are still missing gets
        # the whole repo resolved against a symbol table it does not appear in.
        # Being ahead of enrichment additionally means a deferred or failing
        # extraction still leaves the code graph populated.
        if is_code and not store_only:
            await self.processor.project_code_blocks_to_graph(
                record_id=record_id,
                org_id=org_id,
                record_group_id=record_doc.get("recordGroupId"),
                connector_id=record_doc.get("connectorId"),
                record_name=record_name,
                file_path=file_path,
                language=_stated_language(record_doc.get("connectorName"), extension),
                block_containers=block_container,
                propagate_failure=True,
            )

        # ── Step 2: Index (VectorStore + BlobStorage) ────────────────────────
        self.logger.debug("Indexing record %s (making searchable)", record_id)
        await self.sink_orchestrator.index(ctx)
        if self.config_service is not None:
            await complete_run(paid_run, self.config_service, self.logger, sweep=not store_only)
        if store_only or symbols_only:
            if store_only:
                self.logger.info("Record %s: content stored; not embedded (automatic indexing is off)", record_id)
            yield PipelineEvent(
                event=IndexingEvent.INDEXING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )
            return
        self.logger.debug("Record %s is now searchable (indexingStatus=COMPLETED)", record_id)

        # ── Step 3: classification runs as a pipeline stage, on its own permits ──
        await self._dispatch_stages(
            record, event_type, defer_classify=bool(ctx.settings.get(ENRICHMENT_DEFERRED))
        )

        yield PipelineEvent(
            event=IndexingEvent.INDEXING_COMPLETE,
            data=PipelineEventData(record_id=record_id),
        )

    def _cut_writer(self, record_id: str, delivery_id: str) -> Callable[[float, int], Awaitable[bool]]:
        """The one conditional write that hands a cut record back to its queue.

        It applies only while the node still names this delivery and is still IN_PROGRESS, so a
        record that finished, was taken over or was restarted since is left alone.
        """

        async def write(embed_seconds: float, uncounted: int) -> bool:
            # An unreadable record must not read as an empty one: that would reset a finished extraction.
            current = await self.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            ) or {}
            now = get_epoch_timestamp_in_ms()
            updates: dict[str, Any] = {
                "indexingStatus": ProgressStatus.QUEUED.value,
                "queuedAtTimestamp": now,
                "processingStartedAt": None,
                "reason": RETRY_SCHEDULED,
                EMBED_SECONDS: embed_seconds,
                EMBED_UNCOUNTED: uncounted,
                # a cut hands the record back to its queue inside the run it is in
                **run_reference(current, WriteKind.QUEUE, now),
            }
            if current.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
                updates["parsingStatus"] = ProgressStatus.NOT_STARTED.value
            if current.get("extractionStatus") != ProgressStatus.COMPLETED.value:
                updates["extractionStatus"] = ProgressStatus.NOT_STARTED.value
            return bool(
                await self.graph_provider.update_node_fields_if_match(
                    record_id,
                    CollectionNames.RECORDS.value,
                    updates,
                    {EMBED_DELIVERY_ID: delivery_id, "indexingStatus": ProgressStatus.IN_PROGRESS.value},
                )
            )

        return write

    def _display_writer(self, record_id: str, delivery_id: str) -> Callable[[int], Awaitable[None]]:
        async def write(done: int) -> None:
            # A late write from an attempt that lost the record must not touch one that finished or moved on.
            await self.graph_provider.update_node_fields_if_match(
                record_id,
                CollectionNames.RECORDS.value,
                {EMBED_DONE: done},
                {EMBED_DELIVERY_ID: delivery_id, "indexingStatus": ProgressStatus.IN_PROGRESS.value},
            )

        return write

    async def update_record_fields(
        self, doc: dict[str, Any], fields: dict[str, Any], *, attempt_start: bool = False, conditions: Sequence[Cond] = (),
    ) -> bool:
        """Persist a partial record update or fail the current attempt.

        ``attempt_start``: the write is the start of an indexing attempt (the status becomes IN_PROGRESS for a new
        attempt). The store then decides, from the stored record, whether this continues the run or starts one,
        and counts the attempt, in the same statement. A parse-now store-only run writes no status, so it is not
        an attempt."""
        record_id = _record_key(doc) or "unknown"
        # In a parse-now run the status fields become the marker (see parse_now_marker).
        fields = shape_status_write(fields)
        if (
            "virtualRecordId" in fields
            and fields["virtualRecordId"] != doc.get("virtualRecordId")
            and any(doc.get(name) is not None for name in OWED_MARKER_FIELDS)
        ):
            # A copy that moves to another vrid no longer follows the enrichment it was owed: its markers go in this
            # same statement, unless the write sets them itself.
            fields = {**{name: None for name in OWED_MARKER_FIELDS if name not in fields}, **fields}
        # A count belongs to the content it was taken from, the same rule as ``write_attempt_start``, decided in the store's own statement
        # (see ``write_with_revision_rule``). A store-only run drops the status fields, so its attempt start is a plain write that carries the
        # revision too.
        sets_revision = "contentRev" in fields and not (attempt_start and "indexingStatus" in fields)
        run = run_copy.held(record_id)
        left_vrid = doc.get("virtualRecordId") if "virtualRecordId" in fields else None
        leaving = bool(left_vrid) and left_vrid != fields["virtualRecordId"] and scope_fields_enabled()
        doc.update(fields)
        if not fields:
            return True
        # Records that keep sharing the id being left are fenced around the write (see leaving_vrid)
        success = False
        try:
            async with leaving_vrid(self.graph_provider, record_id, left_vrid, self.logger) if leaving else contextlib.nullcontext():
                with stage("graph.attempt_start" if attempt_start else "graph.record_write"):
                    if conditions:
                        success = await write_while_read(self.graph_provider, record_id, fields, conditions)
                    elif attempt_start and "indexingStatus" in fields:
                        if run is None:
                            success = await self.graph_provider.write_attempt_start(record_id, fields)
                        else:
                            success = await self.graph_provider.write_attempt_start(
                                record_id, fields, expected=run.expected(),
                            ) or await run_copy.raise_if_left(self.graph_provider, run, run.vrid)
                    elif sets_revision:
                        success = await write_with_revision_rule(
                            self.graph_provider, record_id, CollectionNames.RECORDS.value, fields, run.expected() if run else None,
                        )
                        if run is not None:
                            wrote = fields["virtualRecordId"] if "virtualRecordId" in fields else run.vrid
                            success = success or await run_copy.raise_if_left(
                                self.graph_provider, run, wrote, fields.get("indexingStatus"))
                            if success:
                                run_copy.moved(record_id, wrote)
                    elif follows_its_content(doc.get("connectorName")) and "indexingStatus" in fields:
                        success = await write_end(self.graph_provider, record_id, fields)
                    elif run is not None:
                        success = await run_copy.write_while_held(self.graph_provider, record_id, fields)
                    else:
                        success = await self.graph_provider.update_node(
                            record_id,
                            CollectionNames.RECORDS.value,
                            fields,
                        )
        except Exception as e:
            if not success:
                raise
            # The write landed, so a retry sees the new id and cannot redo this; the failed connector stays not current, and the caller still owes the old id's clean-up.
            self.logger.error("Could not register the records still sharing VRID %s after updating %s: %s", left_vrid, record_id, error_text(e))
        if success and "indexingStatus" in fields:
            run_copy.status_stored(record_id)
        if not success:
            self.logger.warning(
                f"Failed to update record {record_id} fields {tuple(fields)}"
            )
            return False
        return True

    def _require_persisted(self, success: bool, what: str, doc: dict[str, Any]) -> None:
        """Refuse to report success for a graph write that failed.

        `on_event` turns `skip_indexing=True` into PARSING_COMPLETE +
        INDEXING_COMPLETE and consumes the message, and the reconciliation
        sweep in `indexing_main` only revisits QUEUED/IN_PROGRESS records — so
        a write that failed here would leave a record that is neither indexed
        nor ever looked at again. IndexingError classifies as transient, so the
        consumer redelivers and a persistent failure dead-letters visibly.
        """
        if not success:
            raise IndexingError(what, details={"record_id": _record_key(doc)})

    async def _drop_the_previous_vectors_of_an_emptied_record(
        self, doc: dict[str, Any], virtual_record_id: str | None, event_type: str | None
    ) -> None:
        await drop_previous_vectors_of_emptied_record(
            graph_provider=self.graph_provider,
            pipeline=self._indexing_pipeline(),
            orchestrator=self.sink_orchestrator or getattr(self.processor, "sink_orchestrator", None),
            doc=doc,
            virtual_record_id=virtual_record_id,
            event_type=event_type,
        )

    async def admit_paid_work(self, doc: dict[str, Any], event_type: str) -> str | None:
        """Called once a record is known to need model work, before the attempt's IN_PROGRESS write.

        That work is parsing, or for a resume from a checkpoint the embedding it still has to do: the
        hook runs before the checkpoint is read, so a resume is asked about too. The outcomes that need
        no such work (the same bytes again, a duplicate, an empty or metadata-only file) have returned
        by then. An override returns the sentence to fail the
        record with, and the record ends FAILED with it, unparsed; ``None`` admits it, as this
        one does for every record.
        """
        return None

    def reextract_scope(self, org_id: str | None, record_id: str) -> contextlib.AbstractAsyncContextManager[object]:
        """The scope a background re-extraction of a record's named entities runs in (``named_entity_completion``),
        around its model calls. Nothing is bound here; an override can bind whom those calls are attributed to,
        as indexing the record does."""
        return contextlib.nullcontext()

    async def mark_record_status(
        self,
        doc: dict[str, Any],
        status: ProgressStatus,
        *,
        content_rev: str | None = None,
        parsing_starts: bool = False,
        reason: str | None = None,
    ) -> None:
        """Persist the legacy pipeline's indexing and extraction status, and ``reason`` when given."""
        record_id = _record_key(doc) or "unknown"
        fields = {
            "indexingStatus": status.value,
            **indexed_copy_fields(status),
            **chain_end_fields(status.value),
            "processingStartedAt": (
                get_epoch_timestamp_in_ms()
                if status == ProgressStatus.IN_PROGRESS
                else None
            ),
        }
        if parsing_starts:
            # In-process, parsing and indexing run as one step: until the indexed write marks it
            # COMPLETED, a re-index must not keep showing the previous run's parse as done. Only
            # where parsing really starts: the stale-record scan requeues a parse left IN_PROGRESS.
            fields["parsingStatus"] = ProgressStatus.IN_PROGRESS.value
        if content_rev is not None:
            fields["contentRev"] = content_rev
        if reason is not None:
            fields["reason"] = reason
        if status in (ProgressStatus.COMPLETED, ProgressStatus.EMPTY):
            fields.update(indexed_checksum_fields(record_id))
        if status == ProgressStatus.FAILED:
            fields.update(run_reference(doc, WriteKind.FAILED, get_epoch_timestamp_in_ms()))  # the failure stamp every FAILED writer sets
        success = await self.update_record_fields(doc, fields, attempt_start=status == ProgressStatus.IN_PROGRESS)
        self._require_persisted(
            success, f"Failed to persist status {status.value} for record", doc
        )
        self.logger.debug(
            f"Record {record_id}: Successfully updated status to {status.value}"
        )



    @staticmethod
    def _spool_kw(spool: SpoolHandle | None) -> dict[str, SpoolHandle]:
        """``spool_handle=`` for a reader that takes the file, nothing for one that takes bytes (so a reader called with
        bytes sees exactly the arguments it always did)."""
        return {} if spool is None else {"spool_handle": spool}

    @staticmethod
    def _raise_if_spooled_office_encrypted(spool: SpoolHandle, extension: str | None, mime_type: str | None) -> None:
        """``raise_if_password_protected_office`` of the spool file, over a read-only map: the check reads the header
        and the directory of the container, so the rest of the file is never loaded."""
        with spool.mapped() as view:
            raise_if_password_protected_office(view, extension=extension, mime_type=mime_type)

    def _reads_from_file(
        self, dispatch: Any, spool: SpoolHandle, *, scans_for_secrets: bool  # noqa: ANN401 - the file dispatch, or None
    ) -> bool:
        """Whether this record's parse reads its spool file in place (the other readers are given its bytes).

        Only the in-process readers of a type that opens a file: a record that is scanned for secrets, rewritten
        before parsing, sent to the parsing service or empty is read into bytes first, as it always was."""
        return (
            dispatch is not None
            and dispatch.route in FILE_READING_ROUTES
            and spool.size > 0
            and not scans_for_secrets
            and not needs_preparing(dispatch.file_type)
            and not self._use_service_pipeline()
        )

    async def _spool_shape_fields(
        self, dispatch: Any, spool: SpoolHandle | None, *, scans_for_secrets: bool, code_ext: str | None,  # noqa: ANN401 - the file dispatch, or None
    ) -> dict[str, Any]:
        """What START_PARSING tells the memory reservation of a spooled record: its reader, that the body is a
        file, and for a text reader the whole-file density (counted in a worker thread, before the parse reads
        the file). Nothing for a record that was not spooled, so its reservation is the flat one; nothing for a
        record the parsing service or the secret scan reads, whose memory this process does not hold as measured;
        nothing for a .log/.cfg the parse reads capped to its head and tail, whose whole-file size and density
        describe text the parser never reads; nothing either while no governor is running here, since nothing
        would read the density."""
        if (
            spool is None or dispatch is None or scans_for_secrets or self._use_service_pipeline()
            or _reads_capped_text(dispatch, code_ext) or not shape_scan_wanted()
        ):
            return {}
        reader = dispatch.route.value
        fields: dict[str, Any] = {"reader": reader, "spooled": True}
        if is_text_reader(reader):
            result = await scan_spool(spool.path, reader)
            fields["density"], fields["scan_reason"] = result.density, result.reason
        return fields

    async def _spooled_md5(
        self, spool: SpoolHandle, record_type: str | None, mime_type: str | None, connector_name: str | None = None,
        record_name: str | None = None,
    ) -> str | None:
        """``_hash_for_dedup`` of the spool file's bytes, taken in a thread in pieces: the same value, no whole-file
        buffer for the content that is not normalised first (everything but HTML and a JSON object)."""
        record_type_html = record_type in {"CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST", "COMMENT", "INLINE_COMMENT"}

        def work() -> str | None:
            if connector_name == Connectors.CUSTOM_SOURCE.value:
                with open(spool.path, "rb") as f:
                    return _pushed_checksum(iter(lambda: f.read(_PUSHED_HASH_PIECE_BYTES), b""), mime_type, record_name)
            head = spool.read_head(_JSON_PROBE_BYTES)
            first = _first_non_space_byte(spool.path)
            if is_repository_connector(connector_name):
                # A repository file is hashed as its bytes (see ``_hash_for_dedup``), streamed from the file.
                return None if spool.size == 0 else spool.hash_file(lambda: hashlib.md5(usedforsecurity=False))
            # A JSON object after any amount of leading space, or a file of nothing but space, is what the normaliser
            # rewrites (or empties): hashing the raw file would give the spool path a different value from the bytes.
            starts_object = first in (b"{", b"")
            # A byte-order mark or a NUL in the first bytes is UTF-16/32 text (or a BOM'd UTF-8): the normaliser decodes
            # it before it looks, so it takes the bytes.
            maybe_other_encoding = head.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")) or b"\x00" in head[:4]
            if "html" in (mime_type or "").lower() or record_type_html or starts_object or maybe_other_encoding:
                return self._hash_for_dedup(spool.read_bytes(), record_type, mime_type)
            return spool.hash_file(lambda: hashlib.md5(usedforsecurity=False))

        return await asyncio.to_thread(work)

    def _hash_for_dedup(
        self,
        content: bytes,
        record_type: str | None = None,
        mime_type: str | None = None,
        connector_name: str | None = None,
        record_name: str | None = None,
    ) -> str | None:
        """Normalise then hash, as one synchronous unit for ``offload_if_large``.

        ``None`` when nothing is left to compare: every blank page would otherwise share one hash, and so one virtual record.
        A file of a repository connector is hashed as its bytes: its copy holds its own lines, so two files that differ in
        any byte (a script, an id, the order of keys) must never share one.
        """
        if is_repository_connector(connector_name):
            return hashlib.md5(content, usedforsecurity=False).hexdigest() if content else None
        if connector_name == Connectors.CUSTOM_SOURCE.value:
            step = _PUSHED_HASH_PIECE_BYTES
            pieces = (content[i:i + step] for i in range(0, len(content), step))
            return _pushed_checksum(pieces, mime_type, record_name)
        normalized = self._normalize_content_for_dedup(content=content, record_type=record_type, mime_type=mime_type)
        if not normalized:
            return None
        return hashlib.md5(normalized, usedforsecurity=False).hexdigest()

    def _normalize_content_for_dedup(
        self,
        content: bytes,
        record_type: str | None = None,
        mime_type: str | None = None,
    ) -> bytes:

        normalized_mime_type = (mime_type or "").lower()
        should_normalize_html = (
            "html" in normalized_mime_type
            or record_type in {"CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST", "COMMENT", "INLINE_COMMENT"}
        )

        if should_normalize_html:
            try: 
                # self.logger.info(f"🔍 Normalizing HTML for dedup: {content}")
                html_str = content.decode("utf-8") if isinstance(content, bytes) else content
                # self.logger.info(f"🔍 HTML string: {html_str}")
                soup = BeautifulSoup(html_str, "html.parser")
                for tag in soup(["script", "style", "noscript"]):
                    tag.decompose()
                for tag in soup.find_all(True):
                    tag.attrs.pop("local-id", None)
                    tag.attrs.pop("id", None)
                    tag.attrs.pop("data-emoji-id", None)
                    tag.attrs.pop("data-emoji-fallback", None)
                text = soup.get_text(separator="\n", strip=True)
                return text.encode("utf-8")
            except Exception as e:
                # No text: a UnicodeDecodeError's args carry the document's bytes.
                log_failure(self.logger, "index.dedup_normalize_failed", e, level=logging.WARNING, include_error_text=False)
                return content
        try:
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                return content

            if "block_groups" in parsed or "blocks" in parsed:
                parts: list[str] = []
                meaningful = False
                for bg in parsed.get("block_groups", []):
                    if bg.get("data") is not None:
                        parts.append(json.dumps(bg["data"], sort_keys=True, default=str))
                        meaningful = meaningful or _is_meaningful_block_data(bg["data"])
                for b in parsed.get("blocks", []):
                    if b.get("data") is not None:
                        parts.append(json.dumps(b["data"], sort_keys=True, default=str))
                        meaningful = meaningful or _is_meaningful_block_data(b["data"])
                # Emptiness is judged apart from `parts`, so a page with any data hashes exactly as before.
                if not meaningful:
                    return b""
                return "\n".join(parts).encode("utf-8")
            return json.dumps(parsed, sort_keys=True, default=str).encode("utf-8")
        except (json.JSONDecodeError, Exception):
            return content

    async def _find_duplicate_records(
        self,
        doc: dict[str, Any],
        md5_checksum: str,
        record_type: str | None,
        size_in_bytes: int | None,
    ) -> list[dict]:
        # Dedup must never cross org boundaries — two orgs holding
        # byte-identical content are not duplicates of each other.
        org_id = doc.get("orgId") or ""
        if not org_id:
            # The filter is `orgId == ""`, which matches nothing — dedup is
            # effectively off for this record. That fails safe (it re-indexes
            # rather than borrowing another org's VRID), but silently, so say
            # so: a record with no orgId is a data problem upstream.
            self.logger.debug(
                "Record %s has no orgId; MD5 dedup will match nothing",
                _record_key(doc),
            )
        return await self.graph_provider.find_duplicate_records(
            record_key=_record_key(doc),
            md5_checksum=md5_checksum,
            org_id=org_id,
            record_type=record_type,
            size_in_bytes=size_in_bytes,
        )

    def _resolve_write_collection(self, record_doc: dict[str, Any]) -> str | None:
        """Which collection this record document's points belong (or would belong) to.

        Goes through ``resolve_write_collection_name`` — the same validate,
        resolve, sanitize sequence the write path uses — because the answer is
        compared against another record's to decide whether to skip indexing.
        A second spelling of that sequence (an unsanitized name, say) would let
        a record be marked a duplicate of something living in a collection its
        own vectors never reached.

        ``None`` when the document lacks a field the strategy needs. Callers
        treat that as "cannot prove same collection" and index anyway, which
        costs a re-index and never loses a record.
        """
        ctx = RecordContext.from_graph_document(record_doc)
        try:
            return resolve_write_collection_name(self.collection_strategy, ctx)
        except IncompleteCollectionContext as e:
            self.logger.warning(
                "Could not resolve a collection for record %s (%s); treating it as "
                "a different collection so it is indexed rather than skipped",
                _record_key(record_doc),
                error_text(e),
            )
            return None

    def _resolves_to_same_collection(
        self, duplicate_doc: dict[str, Any], current_collection: str | None
    ) -> bool:
        """True only when both records provably resolve to the same collection.

        Deliberately asymmetric: an unresolvable side is *not* a match, so the
        record gets indexed. Skipping indexing on an unproven match is the one
        outcome with no repair path — the record would be COMPLETED with no
        vectors anywhere.
        """
        if current_collection is None:
            return False
        return self._resolve_write_collection(duplicate_doc) == current_collection

    async def _gate_page_limit(
        self,
        *,
        record: Mapping[str, Any],
        doc: dict[str, Any],
        record_id: str,
        org_id: str | None,
        file_content: Any,  # noqa: ANN401 - the event's content: bytes for a file, text for some record types
        content_rev: str | None,
        record_type: str | None,
        mime_type: str | None,
        event_data: dict[str, Any],
        dispatch: Any,  # noqa: ANN401 - the file dispatch (route) of the event, None when it has none
        store_only: bool,
        embed_marker: Any,  # noqa: ANN401 - the embed-resume marker of the run, if any
        spool: SpoolHandle | None = None,
        md5: str | None = None,
    ) -> PageLimitGate:
        """The page limit of one event, the only place the event handler applies it (the first of two checks).

        A PDF over the limit is kept or refused here, before dedup, resume and the IN_PROGRESS write: the returned gate is
        ``settled`` and the caller ends the event. Otherwise the gate carries what the rest of the event needs: the md5 taken
        of the bytes, whether a twin of unknown size may be reused, and, when the pages could not be counted yet, the check
        that runs after the whole-file inspection (``late_check``). Anything that is not a PDF passes untouched.
        """
        if not (
            not store_only
            and dispatch is not None
            and dispatch.route is Route.PDF
            and (spool is not None or (isinstance(file_content, (bytes, bytearray)) and file_content))
        ):
            return PageLimitGate()
        # The page count and the inspection take bytes: a spooled PDF is read for the length of this check only.
        content = await asyncio.to_thread(spool.read_bytes) if spool is not None else bytes(file_content)
        # This frame can outlive the call (a logged traceback keeps its callers' frames): it holds no reference to the
        # event's own buffer, which the handler drops when parsing completes.
        del file_content
        md5 = md5 or await offload_if_large(
            self._hash_for_dedup, content, record_type, mime_type, doc.get("connectorName"), doc.get("recordName"),
        )
        long_doc = LongDocument(
            record_id=record_id,
            snapshot=record,
            # With no org in the event, the org the message is bound to. Nothing bound raises, so the event fails and is
            # retried: an empty org would look up nothing and could take back an index that is there.
            org_id=org_id or current_org_id(),
            content=content,
            content_rev=content_rev,
            md5=md5,
            force_reindex=bool(event_data.get("forceReindex")),
            host=self,
            released_vrid=event_data.get("virtualRecordId"),
        )
        decision = await check_page_limit(long_doc)
        inspected: InspectedPdf | None = None
        service = self._use_service_pipeline()
        if isinstance(decision, Proceed) and decision.pages is None and decision.keep_eligible and not service:
            # The count could not be taken and the record has an index to protect. The whole-file inspection decides
            # now, before the record or its virtual record id is written: a keep then leaves everything as it was, and a
            # file within the limit goes on to be indexed from this same inspection.
            inspected = await _with_page_count(
                await inspect_untrusted_pdf(content, label=doc.get("recordName") or record_id),
                doc.get("recordName") or record_id,
            )
            decision = await check_page_limit(
                LongDocument(
                    record_id=record_id,
                    snapshot=record,
                    org_id=long_doc.org_id,
                    content=None,
                    content_rev=content_rev,
                    md5=md5,
                    force_reindex=long_doc.force_reindex,
                    inspected=inspected,
                    keep_eligible=True,
                    host=self,
                )
            )
        del content
        if isinstance(decision, (Keep, Refuse)):
            if isinstance(decision, Keep):
                pending = keep_old_copy.pending_of(doc)
                if pending and pending != record.get("virtualRecordId"):
                    # An earlier attempt named a replacement copy: a kept record waits for none, and it is released.
                    await self._clear_pending(doc)
                    await self._release_pending_copy(org_id, pending)
                await apply_keep(long_doc, decision)
            else:
                await apply_refuse(long_doc, decision)
            if embed_marker:
                await self._discard_embed_marker(doc, embed_marker, org_id)
            await notify_record_indexed(
                connector_name=doc.get("connectorName"),
                connector_id=doc.get("connectorId"),
                external_record_group_id=doc.get("externalGroupId"),
                org_id=org_id,
            )
            return PageLimitGate(settled=True)
        # A second decision on a gate inspection that gave no count is Proceed with the default flag: the record's
        # keep-eligibility, decided before the inspection, stands for the late check that follows it.
        long_doc.keep_eligible = decision.keep_eligible or inspected is not None
        long_doc.content = None  # the late check reads the inspected file, and the bytes are not kept for the whole event
        # The page count of a file that goes on to be parsed is written by the parse (``_write_page_count``,
        # ``_persist_parsing_completed``), tied to the revision it was taken from: not here.
        if decision.clear_note:
            self._require_persisted(
                await self.update_record_fields(doc, {"indexingNote": None}),
                "Failed to clear the page-limit note of record",
                doc,
            )
        counted = decision.pages is not None or (inspected is not None and isinstance(inspected.page_count, int))
        gate = PageLimitGate(md5=md5, skip_over_limit_twins=not counted, inspected=inspected)
        if not counted:

            async def late_check(inspected: InspectedPdf) -> bool:
                late = LongDocument(
                    record_id=record_id,
                    snapshot=record,
                    org_id=long_doc.org_id,
                    content=None,
                    content_rev=content_rev,
                    md5=md5,
                    force_reindex=long_doc.force_reindex,
                    inspected=inspected,
                    keep_eligible=long_doc.keep_eligible,
                    host=self,
                    released_vrid=long_doc.released_vrid,
                )
                late_decision = await check_page_limit(late)
                if isinstance(late_decision, Refuse):
                    await apply_refuse(late, late_decision)
                    return True
                if isinstance(late_decision, Keep):
                    # The count arrives after the run marked the record IN_PROGRESS (the parser's on the parsing-service
                    # path, pdfium's on the parsed bytes in process), so what the event found is put back, and only while the
                    # record still carries the revision this run wrote. A record that moved on is left to its writer.
                    still_ours = await self._put_back_kept_record(
                        record=record, doc=doc, record_id=record_id, content_rev=content_rev, org_id=long_doc.org_id,
                        keep=late_decision, md5=md5, force_reindex=long_doc.force_reindex,
                    )
                    if embed_marker and still_ours:
                        await self._discard_embed_marker(doc, embed_marker, org_id)
                    await notify_record_indexed(
                        connector_name=doc.get("connectorName"),
                        connector_id=doc.get("connectorId"),
                        external_record_group_id=doc.get("externalGroupId"),
                        org_id=org_id,
                    )
                    return True
                if isinstance(late_decision, Proceed) and late_decision.clear_note:
                    self._require_persisted(
                        await self.update_record_fields(doc, {"indexingNote": None}),
                        "Failed to persist the page-limit note of record",
                        doc,
                    )
                return False

            gate.late_check = late_check
        return gate

    async def _put_back_kept_record(
        self, *, record: Mapping[str, Any], doc: dict[str, Any], record_id: str, content_rev: str | None, org_id: str,
        keep: Keep, md5: str | None, force_reindex: bool,
    ) -> bool:
        """Keep, after the run marked the record IN_PROGRESS: put the record back as the event found it. True while the run
        owned it.

        The record has not left the copy it names (the virtual record id is only changed once the page limit lets the file
        through, ``leave_old_copy``), so what is put back is the status the run wrote, and a replacement copy pending under
        another id is dropped and released. A record that has moved on (a newer revision, or another id) is left to its writer.
        """
        # A read that fails raises, so the event is retried: it is not a record that moved on.
        current = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True) or {}
        old_vrid = record.get("virtualRecordId")
        if current.get("contentRev") != content_rev or current.get("virtualRecordId") != old_vrid:
            return False
        pending = current.get(PENDING_VIRTUAL_RECORD_ID)
        expected = {"contentRev": content_rev, "virtualRecordId": old_vrid}
        if pending:
            expected[PENDING_VIRTUAL_RECORD_ID] = pending
        put_back = {
            "indexingStatus": record.get("indexingStatus"),
            "parsingStatus": record.get("parsingStatus"),
            "processingStartedAt": record.get("processingStartedAt"),
            "contentRev": record.get("contentRev"),
            "reason": record.get("reason"),
            # Back on the revision it held, so back with what it was owed on that revision (the attempt start dropped it).
            **{name: record[name] for name in OWED_MARKER_FIELDS if record.get(name) is not None},
        }
        applied = await self.graph_provider.update_node_fields_if_match(
            record_id, CollectionNames.RECORDS.value, put_back, expected,
            unset=[PENDING_VIRTUAL_RECORD_ID] if pending else (),
        )
        if not applied:
            return True
        if pending and pending != old_vrid:
            await self._release_pending_copy(org_id, pending)
        doc.pop(PENDING_VIRTUAL_RECORD_ID, None)
        await apply_keep(
            LongDocument(
                record_id=record_id, snapshot=record, org_id=org_id, content=None, content_rev=content_rev, md5=md5,
                force_reindex=force_reindex, host=self,
            ),
            keep,
        )
        return True

    async def _release_pending_copy(self, org_id: str, pending: str) -> None:
        """Release the replacement copy a kept record no longer waits for, through the holder-checked deleters."""
        await self._release_abandoned_vrid(org_id, pending)

    async def vrid_has_stored_content(self, org_id: str, virtual_record_id: str) -> bool:
        return await self._vrid_has_stored_content(org_id, virtual_record_id)

    async def stored_copy_is_of(self, org_id: str, virtual_record_id: str, md5: str | None) -> bool | None:
        """``copy_is_of`` for the page limit. An older copy names the checksum in the form the source sent, which can be base64."""
        sink = self.sink_orchestrator or getattr(self.processor, "sink_orchestrator", None)
        shown = await copy_is_of(sink, org_id, virtual_record_id, md5)
        # None for a pushed text's checksum: it has a prefix and only one form.
        if shown is False and (hexdigest := normalise_md5(md5)):
            shown = await copy_is_of(sink, org_id, virtual_record_id, base64.b64encode(bytes.fromhex(hexdigest)).decode())
        return shown

    async def vrid_has_points(self, org_id: str, virtual_record_id: str) -> bool:
        """Whether this org still holds vector points of the virtual record. Raises when the store cannot answer."""
        pipeline = getattr(self.processor, "indexing_pipeline", None)
        if pipeline is None:
            return True
        return org_id in await pipeline.orgs_holding_points(virtual_record_id)

    async def _vrid_has_stored_content(self, org_id: str, virtual_record_id: str) -> bool:
        blob_storage = getattr(
            getattr(self.processor, "sink_orchestrator", None), "blob_storage", None
        )
        if blob_storage is None:
            # Cannot check; keep reusing the duplicate as before.
            return True
        # Raises StorageLookupUnavailableError when storage cannot tell (a 503
        # mid-move): neither "present" nor "gone" is safe to assume, so the event
        # fails and is retried.
        return await blob_storage.get_actual_content_path(org_id, virtual_record_id) is not None

    async def _check_duplicate_by_md5(
        self,
        content: bytes | str | dict | list | None,
        doc: dict[str, Any],
        before_reusing_status: Callable[[], Awaitable[None]] | None = None,
        *,
        content_rev: str | None = None,
        scans_for_secrets: bool = False,
        mail: bool = False,
        force_index: bool = False,
        md5: str | None = None,
        skip_over_limit_twins: bool = False,
        spool: SpoolHandle | None = None,
    ) -> DedupDecision:
        """Check for duplicate records by MD5 hash and decide whether to skip indexing.

        A duplicate that resolves to the SAME collection as this record is fully
        reused (metadata copied, indexing skipped). A duplicate that resolves to
        a DIFFERENT collection (e.g. a different connector type under a future
        per-connector-type strategy) still contributes its virtualRecordId —
        content/blob identity is collection-independent — but this record is
        indexed anyway, since its target collection has no vectors for it yet.
        Under the default SingleCollectionStrategy every record resolves to the
        same collection, so this degenerates to the original skip-or-not behaviour.

        ``before_reusing_status`` runs just before a finished duplicate's
        ``indexingStatus`` is copied onto this record, for work that has to be
        in place by the time the record reads as done.

        ``scans_for_secrets`` records are not attached to a finished twin
        that was never scanned: its vectors and blob hold the raw content.
        Nor, for a mail file (``mail``), to any finished twin: one indexed before
        its decoded text was masked is marked scanned all the same.

        ``force_index`` (a user's Force reindex) never attaches to a twin or waits for one: nothing of the twin's
        identity is copied onto the record, which is indexed itself (a shared VRID it already holds is rebuilt, as
        for a twin whose stored content is gone).

        ``md5`` is the hash the caller already took of these bytes (the page-limit check hashes a PDF first), or of
        the signed envelope they arrived in; it is used as is instead of hashing again.

        ``spool`` is the record's spool file when the content is not in memory: it is hashed in pieces in a thread, to
        the same value as its bytes.
        """
        # Calculate MD5 from content
        existing_md5_checksum = doc.get("md5Checksum")
        size_in_bytes = doc.get("sizeInBytes")
        record_type = doc.get("recordType")
        mime_type = doc.get("mimeType")
        md5_checksum = None

        # A custom source's content can be replaced or taken away while an older run is here. Its checksum and its place in
        # the queue would then stand for content the record no longer has, and a finishing twin completes what waits.
        same = same_content_conditions(_record_key(doc), doc.get("connectorName"), doc.get("externalRevisionId"))
        guard = {"conditions": same} if same else {}  # the writes of every other connector are as they always were
        if content or spool is not None:
            if isinstance(content, (dict, list)):
                content = json.dumps(content, sort_keys=True, ensure_ascii=False).encode('utf-8')
            elif isinstance(content, str):
                content = content.encode('utf-8')
            # Normalising (BeautifulSoup, for HTML-ish records) and hashing are
            # both synchronous and both scale with document size, on the one
            # worker loop every in-flight record shares. Offloaded together as
            # a unit so a large document costs one thread hop, not two.
            if md5:
                md5_checksum = md5
            elif spool is not None:
                md5_checksum = await self._spooled_md5(
                    spool, record_type, mime_type, doc.get("connectorName"), doc.get("recordName"),
                )
            else:
                md5_checksum = await offload_if_large(
                    self._hash_for_dedup, content, record_type, mime_type, doc.get("connectorName"),
                    doc.get("recordName"),
                )
            if md5_checksum and existing_md5_checksum != md5_checksum:
                success = await self.update_record_fields(
                    doc,
                    {"md5Checksum": md5_checksum},
                    **guard,
                )
                if same and not success:
                    raise SupersededRun(_record_key(doc))
                self._require_persisted(
                    success, "Failed to persist md5Checksum for record", doc
                )

            self.logger.debug("Calculated md5_checksum: %s for record type: %s", md5_checksum, record_type)

        if not md5_checksum and existing_md5_checksum:
            # Blank, zero bytes or no content now: a checksum kept from the text the record had would let a new copy of
            # that text attach to this record (or park behind it while it runs) and take its EMPTY outcome. Only PDFs
            # read a source-provided checksum (the page limit), and only non-empty PDF bytes reach it.
            success = await self.update_record_fields(doc, {"md5Checksum": None}, **guard)
            if same and not success:
                raise SupersededRun(_record_key(doc))
            self._require_persisted(success, "Failed to clear md5Checksum for record", doc)

        note_run_checksum(_record_key(doc), md5_checksum)
        if not md5_checksum:
            return DedupDecision(virtual_record_id=None, skip_indexing=False)
        duplicate_records = await self._find_duplicate_records(
            doc=doc,
            md5_checksum=md5_checksum,
            record_type=record_type,
            size_in_bytes=size_in_bytes,
        )

        # A symbols-only record (generated code) has no vectors: no record takes its copy.
        duplicate_records = [r for r in duplicate_records if r is not None and r.get("reason") != GENERATED_SYMBOLS_ONLY]
        if skip_over_limit_twins:
            # The page count of this file is not known, so only a twin with a recorded count within the limit is a copy to
            # reuse: one with no recorded count (indexed before counts were kept, or noted by the start-up audit) is not
            # proven to be within it, and attaching to it would index this file without its pages being checked.
            duplicate_records = [
                r for r in duplicate_records
                if isinstance(r.get("pageCount"), int)
                and 1 <= r["pageCount"] <= MAX_INDEXED_PDF_PAGES
                and r.get("indexingNote") != PDF_PAGE_LIMIT_NOTE
            ]

        if not duplicate_records:
            self.logger.debug(
                f"No duplicate records found for record {_record_key(doc)}"
            )
            return DedupDecision(virtual_record_id=None, skip_indexing=False)

        current_collection = self._resolve_write_collection(doc)
        enrichment_live_after_ms = get_epoch_timestamp_in_ms() - int(
            messaging_env.stale_recovery_after_seconds * 1000
        )
        match = select_duplicate(
            duplicate_records,
            current_collection,
            self._resolve_write_collection,
            enrichment_live_after_ms=enrichment_live_after_ms,
        )
        if match is None:
            self.logger.debug(
                "No usable duplicate for %s, proceeding with processing",
                _record_key(doc),
            )
            return DedupDecision()

        if force_index:
            self.logger.info("Forced reindex of %s: indexing it itself, not attaching to a twin", _record_key(doc))
            # With the old copy kept the forced run writes its own copy (and re-points its twins at the commit): it never
            # rebuilds the shared one in place, which emptied the twins' points while it ran.
            keeps_old_copy = doc.get("hasIndexedCopy") is True and await keep_old_copy.swap_allowed(self.config_service)
            return DedupDecision(
                rebuild_shared_vrid=bool(match.is_processed)
                and doc.get("virtualRecordId") == match.record.get("virtualRecordId")
                and not keeps_old_copy,
            )

        if await self._twin_connector_gone(match.record):
            # Its points and stored content are about to be purged with the connector: neither reused nor waited on.
            self.logger.info(
                "Duplicate %s: twin connector gone or deleting; indexing %s itself",
                _record_key(match.record), _record_key(doc),
            )
            return DedupDecision()

        while match is not None and match.is_processed:
            decision = await self._reuse_finished_duplicate(
                doc, match, before_reusing_status, content_rev=content_rev, scans_for_secrets=scans_for_secrets, mail=mail,
            )
            if decision is not None:
                return decision
            # That copy is not known to be of this content; the copy of another duplicate may be.
            # A file at work that still names that copy writes one of its own, so it stays: this record waits for it.
            passed_over = match.record
            duplicate_records = [
                r for r in duplicate_records
                if r is not passed_over
                and not (is_indexed(r) and r.get("virtualRecordId") == passed_over.get("virtualRecordId"))
            ]
            match = select_duplicate(
                duplicate_records, current_collection, self._resolve_write_collection, enrichment_live_after_ms=enrichment_live_after_ms,
            )
        if match is None:
            return DedupDecision()

        if not match.same_collection:
            # In flight, but for a different collection — waiting would buy
            # this record nothing, since that work leaves its own collection
            # empty.
            return DedupDecision()

        if scans_for_secrets and mail:
            # Parked, it would take the twin's copy when the twin completes, and that copy is not known to be masked.
            return DedupDecision()

        if not await self._twin_shares_parser(doc, match.record):
            return DedupDecision()

        self.logger.info(
            f"Duplicate record {_record_key(match.record)} is being processed "
            "into the same collection, changing status to QUEUED."
        )
        # Before QUEUED: the twin's completion promotes this record straight
        # to COMPLETED, which nothing on that path follows with blocks (R-5).
        if before_reusing_status is not None:
            await before_reusing_status()
            before_reusing_status = None
        # Read again, because `doc` does not carry what an earlier attempt's write stamped. The park counts as an attempt:
        # this delivery read the content, which is what lets the stranded sweep re-send an upload, and a copy whose twin
        # is trashed or deleted before it completes is released by nothing else.
        current = await self.graph_provider.get_document(_record_key(doc), CollectionNames.RECORDS.value) or doc
        parked_at = get_epoch_timestamp_in_ms()
        parked = await self.update_record_fields(
            doc,
            {
                "indexingStatus": ProgressStatus.QUEUED.value,
                # The clock the stranded sweep ages a waiting record from: a row parked without it is read by the recovery pass for ever.
                "queuedAtTimestamp": parked_at,
                # A queued record shows its reason; an earlier attempt's would read as why it waits for its twin.
                "reason": None,
                **run_reference(current, WriteKind.ATTEMPT_START, parked_at),
            },
            **guard,
        )
        if same and not parked:
            raise SupersededRun(_record_key(doc))
        self._require_persisted(parked, "Failed to persist QUEUED status for duplicate record", doc)
        # The twin's completion promotes only the copies already QUEUED, so a
        # twin that finished between the read above and this write would leave
        # this record parked until the stranded-record sweep. Applying the
        # finished twin twice is harmless: the reuse writes are idempotent.
        # A failed read must not ack: the stranded sweep skips a QUEUED row
        # with an md5 and a vrid, so nothing would revisit this record. The
        # redelivery decides again, and its QUEUED write and reuse are idempotent.
        twin_key = _record_key(match.record)
        try:
            twin = await self.graph_provider.get_document(
                twin_key, CollectionNames.RECORDS.value, raise_on_error=True
            )
        except Exception as e:
            raise IndexingError(
                f"Could not re-read duplicate {twin_key} after queueing {_record_key(doc)}",
                details={"record_id": _record_key(doc), "duplicate_id": twin_key},
            ) from e
        if (
            twin is None
            or not self._still_a_same_collection_copy(twin, doc, md5_checksum, current_collection)
            or await self._twin_connector_gone(twin)
        ):
            # Deleted, or its content or org changed since it was selected: no
            # completion of it will promote this record, and its identity is
            # not this record's to copy.
            self.logger.info("Duplicate %s no longer stands for %s; indexing it itself", twin_key, _record_key(doc))
            return DedupDecision()
        if is_indexed(twin):
            self.logger.info("Duplicate %s finished while %s was being queued; reusing it now", twin_key, _record_key(doc))
            return await self._reuse_finished_duplicate(
                doc,
                DuplicateMatch(record=twin, same_collection=True, is_processed=True),
                before_reusing_status,
                content_rev=content_rev,
                scans_for_secrets=scans_for_secrets,
                mail=mail,
            ) or DedupDecision()
        if will_promote_queued_copies(twin, enrichment_live_after_ms):
            return DedupDecision(skip_indexing=True)
        # Ended without finishing (FAILED, or an end state such as an
        # unsupported type) and already past promoting its copies. Indexed
        # here rather than failed: whether the twin's failure would repeat on
        # this content is not known here, and this record's own message can
        # still find out.
        self.logger.info(
            "Duplicate %s ended %s while %s was being queued; indexing it itself",
            twin_key, twin.get("indexingStatus"), _record_key(doc),
        )
        return DedupDecision()

    async def _twin_connector_gone(self, twin: Mapping[str, Any]) -> bool:
        return await connector_gone(self.graph_provider, twin.get("connectorId"))

    async def _reread_twin(self, match: DuplicateMatch, doc: dict[str, Any]) -> dict[str, Any] | None:
        """The finished twin as it is now, or None when it no longer stands for ``doc``: gone, in the trash, not finished, or
        its content, org or virtual record changed since it was selected. A failed read raises."""
        twin_key = _record_key(match.record)
        try:
            twin = await self.graph_provider.get_document(twin_key, CollectionNames.RECORDS.value, raise_on_error=True)
        except Exception as e:
            raise IndexingError(
                f"Could not re-read duplicate {twin_key} before reusing it for {_record_key(doc)}",
                details={"record_id": _record_key(doc), "duplicate_id": twin_key},
            ) from e
        if (
            not twin
            or not is_live_record(twin)
            or not is_indexed(twin)
            or twin.get("virtualRecordId") != match.record.get("virtualRecordId")
            or twin.get("md5Checksum") != match.record.get("md5Checksum")
            or twin.get("orgId") != match.record.get("orgId")
        ):
            return None
        return twin

    async def _vrid_has_points_in(self, org_id: str, virtual_record_id: str, collection: str | None) -> bool:
        """Whether the org has a point of the virtual record in the collection. A store that cannot answer raises: an unread
        store is never taken for one with points."""
        pipeline = getattr(self.processor, "indexing_pipeline", None)
        vector_db = getattr(pipeline, "vector_db_service", None)
        if vector_db is None or not collection:
            return True
        flt = await vector_db.filter_collection(must={"orgId": org_id, "virtualRecordId": virtual_record_id})
        try:
            return await vector_db.count_points(collection, flt) > 0
        except NotImplementedError:
            page = await vector_db.scroll(
                collection_name=collection, scroll_filter=flt, limit=1, with_payload=["metadata.virtualRecordId"]
            )
            return bool(getattr(page, "points", None))

    def _still_a_same_collection_copy(
        self,
        twin: dict[str, Any],
        doc: dict[str, Any],
        md5_checksum: str,
        current_collection: str | None,
    ) -> bool:
        return (
            # A twin moved to the trash meanwhile is headed for the purge, which takes its vectors.
            is_live_record(twin)
            and twin.get("md5Checksum") == md5_checksum
            and (twin.get("orgId") or "") == (doc.get("orgId") or "")
            and self._resolves_to_same_collection(twin, current_collection)
        )

    async def _reuse_finished_duplicate(
        self,
        doc: dict[str, Any],
        match: DuplicateMatch,
        before_reusing_status: Callable[[], Awaitable[None]] | None = None,
        *,
        content_rev: str | None = None,
        scans_for_secrets: bool = False,
        mail: bool = False,
    ) -> DedupDecision | None:
        """None when the stored copy of the duplicate is not known to be of this record's content."""
        attached_vrid = match.record.get("virtualRecordId")
        keeps_old_copy = False

        if scans_for_secrets and (mail or match.record.get("secretsRedacted") is None):
            # Indexed before redaction existed: reusing it would keep the
            # secrets searchable for good. Rebuilding a shared VRID redacts
            # the twin's copy too. A mail's copy may predate the masking of its
            # decoded text, and nothing on the record says which.
            self.logger.info(
                "Duplicate %s is not known to be scanned for secrets; indexing %s instead of reusing it",
                _record_key(match.record), _record_key(doc),
            )
            return DedupDecision(
                rebuild_shared_vrid=doc.get("virtualRecordId") == attached_vrid
            )

        if match.same_collection and not await self._twin_shares_parser(doc, match.record):
            return DedupDecision()

        if match.same_collection and before_reusing_status is not None:
            # Outside the guard: it writes only this record's own derived data, and can take a while.
            await before_reusing_status()

        org_id = doc.get("orgId") or ""
        current_collection = self._resolve_write_collection(doc) if match.same_collection else None
        # The twin is read again and its copy is taken under the virtual record's guard, which every delete of
        # its points or stored content holds from its holder read on: the twin cannot go between the two.
        async with guard_virtual_record(f"dedup:{_record_key(doc)}", org_id, attached_vrid):
            twin = await self._reread_twin(match, doc)
            if twin is None or await self._twin_connector_gone(twin):
                self.logger.info(
                    "Duplicate %s no longer stands for %s (gone, changed, or its connector is deleting); indexing it itself",
                    _record_key(match.record), _record_key(doc),
                )
                return DedupDecision()
            if match.same_collection and not self._resolves_to_same_collection(twin, current_collection):
                return DedupDecision()
            if DEDUP_ATTACH_TEST_DELAY_SECONDS > 0:
                await asyncio.sleep(DEDUP_ATTACH_TEST_DELAY_SECONDS)
            completed = bool(attached_vrid) and twin.get("indexingStatus") == ProgressStatus.COMPLETED.value
            # A repository file indexed to no points on purpose (a catalog, a text file under ``locale/``) has none to find, and
            # neither will its copy: an empty answer says nothing was lost, and indexing the copy itself would write none either.
            points_expected = not (_has_no_points_at_all(twin) and _has_no_points_at_all(doc))
            if (
                completed and match.same_collection and points_expected
                and not await self._vrid_has_points_in(org_id, attached_vrid, current_collection)
            ):
                # The twin's vectors were deleted under it (a delete or purge that won the guard first): copying its status
                # would leave this record COMPLETED with nothing to find it by.
                self.logger.warning(
                    "Duplicate %s has no vector points for VRID %s; indexing %s instead of reusing it",
                    _record_key(twin), attached_vrid, _record_key(doc),
                )
                return DedupDecision(rebuild_shared_vrid=doc.get("virtualRecordId") == attached_vrid)
            if completed and not await self._vrid_has_stored_content(org_id, attached_vrid):
                # The twin's stored content is gone (e.g. deleted with the connector
                # that indexed it first). Reusing its VRID would leave this record
                # unreadable, and every re-index would skip against the same twin.
                # Indexing instead rewrites the content and re-points the mapping,
                # which heals every record sharing that VRID.
                self.logger.warning(
                    "Duplicate %s has no stored content for VRID %s; indexing %s instead of reusing it",
                    _record_key(twin), attached_vrid, _record_key(doc),
                )
                return DedupDecision(
                    rebuild_shared_vrid=doc.get("virtualRecordId") == attached_vrid
                )

            sink = getattr(self.processor, "sink_orchestrator", None)
            if completed and not await copy_is_of(sink, org_id, attached_vrid, twin.get("md5Checksum")):
                # The duplicate has this content, but it may be finished on the copy of its earlier one.
                return None

            if match.same_collection:
                # The vectors this record needs already exist.
                try:
                    await self._attach_to_finished_twin(
                        twin, doc, content_rev=content_rev,
                        verify_points_in=current_collection if completed and points_expected else None,
                    )
                except AttachAborted as aborted:
                    self.logger.warning("Attach of %s to %s aborted: %s; indexing it itself", _record_key(doc), _record_key(twin), error_text(aborted))
                    return DedupDecision()
            else:
                # With the old copy kept, the twin's vrid is not taken before the run: that write is what dropped the old copy.
                # The record indexes under a vrid of its own and keeps serving its old copy until it commits.
                keeps_old_copy = doc.get("hasIndexedCopy") is True and await keep_old_copy.swap_allowed(self.config_service)
                if not completed:
                    # An EMPTY twin has no content to share, only what may be left of its earlier text.
                    attached_vrid = None
                if attached_vrid and not keeps_old_copy:
                    # Same content, different collection: reuse the content
                    # identity (and with it the stored blob), but leave
                    # indexingStatus alone so this record still gets vectors of its
                    # own in its own collection. A twin with no virtualRecordId has
                    # no identity to lend, and writing its None would blank ours.
                    self._require_persisted(
                        await self.update_record_fields(doc, {"virtualRecordId": attached_vrid}),
                        "Failed to persist duplicate record fields",
                        doc,
                    )
                await self._copy_twin_edges(twin, doc)
        self.logger.debug(
            "Duplicate record %s resolved (same_collection=%s)",
            _record_key(match.record),
            match.same_collection,
        )
        return DedupDecision(
            virtual_record_id=None if (not match.same_collection and keeps_old_copy) else attached_vrid,
            skip_indexing=match.same_collection,
        )

    async def _copy_twin_edges(self, twin: Mapping[str, Any], doc: dict[str, Any]) -> None:
        if follows_its_content(doc.get("connectorName")):
            # Either text can be replaced meanwhile. The copy owes its enrichment (``copy_enrichment_fields``), and the settle
            # copies it with both records held on their revisions.
            return
        self._require_persisted(
            await self.graph_provider.copy_document_relationships(
                _record_key(twin),
                _record_key(doc),
            ),
            "Failed to copy duplicate record relationships",
            doc,
        )
        from app.services.featureflag.platform_settings import (
            is_named_entity_extraction_enabled,
        )

        # With the flag off the copy is skipped, so a deployment that never turned
        # it on cannot fail a duplicate over named entities.
        if not await is_named_entity_extraction_enabled(self.config_service):
            return
        # Fatal like the taxonomy copy: a same-collection duplicate is marked
        # COMPLETED and never indexed, so nothing else would copy the mentions.
        try:
            await self.graph_provider.copy_named_entity_mentions(_record_key(twin), _record_key(doc))
        except Exception as exc:
            raise IndexingError(
                "Failed to copy duplicate record mentions", details={"record_id": _record_key(doc)}
            ) from exc

    async def _attach_to_finished_twin(
        self,
        twin: Mapping[str, Any],
        doc: dict[str, Any],
        *,
        content_rev: str | None = None,
        verify_points_in: str | None = None,
    ) -> None:
        """Make ``doc`` a copy of a finished twin in the same collection.

        Status is written last. The handler acknowledges a redelivered event
        for a COMPLETED record, so writing it first turned any failure in the
        edge copy or the membership sync into a permanent one: the record
        claimed to be indexed while its connectorId was missing from the
        VRID's points.

        With ``verify_points_in``, the VRID must still have points in that
        collection after the membership sync, or ``AttachAborted`` is raised with
        the identity restored: a connector purge deletes points by their
        membership alone, without the virtual record's guard, so one may have
        landed between the VRID write and the sync.
        """
        org_id = doc.get("orgId")
        target_key = _record_key(doc)
        prior_identity = {
            "virtualRecordId": doc.get("virtualRecordId"),
            "summaryDocumentId": doc.get("summaryDocumentId"),
        }
        # An EMPTY twin has no index to share, only what may be left of its earlier text: this record keeps its own identity.
        source = twin if twin.get("indexingStatus") == ProgressStatus.COMPLETED.value else prior_identity
        vrid = twin.get("virtualRecordId") if source is twin else None

        # A QUEUED record with this md5 is what a finishing twin promotes. Left
        # QUEUED for the length of the attach, this one could be promoted to
        # COMPLETED underneath it, and a failure afterwards would then undo the
        # identity of a record nothing retries. IN_PROGRESS takes it out of
        # the promotion's reach; a failed attempt is retried by the handler,
        # as for any record.
        await self.mark_record_status(doc, ProgressStatus.IN_PROGRESS)

        await self._copy_twin_edges(twin, doc)
        sync_attempted = False
        try:
            # Inside the try: a write whose answer is lost has still landed.
            self._require_persisted(
                await self.update_record_fields(
                    doc,
                    {
                        "virtualRecordId": source.get("virtualRecordId"),
                        "summaryDocumentId": source.get("summaryDocumentId"),
                        # Lets this copy be reused as a scanned twin in turn.
                        **(
                            {"secretsRedacted": twin["secretsRedacted"]}
                            if twin.get("secretsRedacted") is not None else {}
                        ),
                    },
                ),
                "Failed to persist duplicate record fields",
                doc,
            )
            await self._clear_pending(doc)
            from app.services.featureflag.platform_settings import named_entities_owed

            entities_owed = await named_entities_owed(self.config_service)
            if vrid:
                # Set first: a sync that raises or is cancelled may already
                # have written some of the points.
                sync_attempted = True
                await self.sync_vector_membership(vrid)
                if verify_points_in and not await self._vrid_has_points_in(org_id or "", vrid, verify_points_in):
                    raise AttachAborted(
                        f"virtual record {vrid} has no points left after the attach",
                        details={"record_id": target_key, "virtual_record_id": vrid},
                    )
            # Before the status: the copy has no `record`/`record_group` point yet, and the taxonomy points it now
            # shares carry only the twin's connectorId/recordGroupId. The handler acknowledges a redelivered event
            # for a COMPLETED record, so a flip handed back after the status was written would never run this again.
            await self._sync_entities_for_attached_copy(doc)
            indexed_at = get_epoch_timestamp_in_ms()
            # A custom source's content can change while this attaches: then the record is not marked.
            same = same_content_conditions(str(target_key), doc.get("connectorName"), doc.get("externalRevisionId"))
            written = await self.update_record_fields(
                doc,
                {
                    # The twin's identity travels with its copy; a twin with none leaves this record's own fields as they are.
                    **parser_identity.copied_identity_fields(source, at=indexed_at, vrid=vrid),
                    "isDirty": False,
                    "indexingStatus": twin.get("indexingStatus"),
                    **indexed_copy_fields(twin.get("indexingStatus")),
                    **indexed_checksum_fields(target_key),
                    **_parsed_like(twin),
                    "processingStartedAt": None,
                    "lastIndexTimestamp": indexed_at,
                    # As the write that ends a run without a twin: else every later event of this revision would run again.
                    **indexed_revision_fields(str(target_key)),
                    # The copy was read the way its twin was.
                    "isVLMOcrProcessed": twin.get("isVLMOcrProcessed") is True,
                    **_parse_note_like(twin, doc),
                    # The copy is searchable now and owes its enrichment: status and owed markers are one write, and
                    # the extraction status is never the twin's pending one. The settle stamps the outcome.
                    **(
                        copy_enrichment_fields(
                            ProgressStatus.COMPLETED.value, twin, indexed_at, entities_owed=entities_owed,
                            owed_markers=await self.graph_provider.accepts_owed_copy_fields(),
                        )
                        if twin.get("indexingStatus") == ProgressStatus.COMPLETED.value
                        # EMPTY duplicates never ran extraction, so this can be missing/None on the source record: don't propagate None.
                        else {
                            "extractionStatus": twin.get("extractionStatus") or ProgressStatus.NOT_STARTED.value,
                            "lastExtractionTimestamp": indexed_at,
                        }
                    ),
                    # The twin's revision: its stage states are this copy's too,
                    # and a stage retry for this record finds them under it.
                    **(
                        {"contentRev": twin.get("contentRev") or content_rev}
                        if twin.get("contentRev") or content_rev
                        else {}
                    ),
                },
                conditions=same,
            )
            if same and not written:
                raise SupersededRun(str(target_key))
            self._require_persisted(written, "Failed to persist duplicate record fields", doc)
        except (Exception, asyncio.CancelledError) as exc:
            # Left holding the twin's VRID after a failure, the record would
            # keep its connectorId on that VRID's points, and a later reindex
            # of it would overwrite the twin's vectors.
            committed = False
            try:
                async with asyncio.timeout(ATTACH_RESTORE_BUDGET_SECONDS):
                    committed = await self._restore_identity_after_failed_attach(
                        target_key, prior_identity, vrid if sync_attempted else None
                    )
            except TimeoutError:
                # The event fails as it would have anyway; its retry redoes the attach from the identity it finds.
                self.logger.error(
                    "Could not restore the previous content identity of %s within %.0fs after a failed duplicate attach; "
                    "it may still hold VRID %s until its retry",
                    target_key, ATTACH_RESTORE_BUDGET_SECONDS, vrid,
                )
            # The duplicate check's deadline cut the wait for the answer of a status write that had landed: the duplicate is
            # indexed, and the TimeoutError would have the handler mark an indexed record FAILED. Any other failure, and a
            # shutdown's cancel, still goes up.
            if isinstance(exc, SupersededRun):
                await settle_refused_run(self.graph_provider, str(target_key))
            if not (committed and isinstance(exc, asyncio.CancelledError) and _cancelled_by_dedup_deadline()):
                raise
        if twin.get("indexingStatus") == ProgressStatus.COMPLETED.value:
            # The attach is committed: the hook gets its own time, as the settle below does.
            extend_dedup_deadline(RECORD_INDEXED_BUDGET_SECONDS + 1.0)
            # Searchable now: a slow hook must not hold that back (the skip path notifies again, harmlessly).
            await notify_record_indexed(
                connector_name=doc.get("connectorName"),
                connector_id=doc.get("connectorId"),
                external_record_group_id=doc.get("externalGroupId"),
                org_id=org_id,
            )
            await run_record_indexed_hook(self.graph_provider, org_id, target_key, vrid)
        await self._settle_owed_inline(doc)

    async def _settle_owed_inline(self, doc: dict[str, Any]) -> None:
        """Settle what the copy owes right after its COMPLETED write. Best effort: the markers and their
        due times (follower job, sweep) carry anything this does not finish."""
        if self.settle_owed_copy is None:
            return
        extend_dedup_deadline(2 * inline_settle_budget_seconds() + 1.0)  # the attach is committed: its deadline no longer applies
        for owed_stage in ("classify", "entities"):
            marker = OWED_FIELDS[owed_stage][0]
            if not doc.get(marker):
                continue
            try:
                # Bounded: this runs inside the event that holds the record's own lease, and the settle's writes wait for that
                # lease for the follower's whole deadline (300 s, pipeline/runtime.py), i.e. for this very event. Without the bound
                # the attach held its index permit for 301 s and then failed the settle with RecordBusy.
                async with asyncio.timeout(inline_settle_budget_seconds()):
                    await self.settle_owed_copy(_record_key(doc), owed_stage)
            except Exception as exc:
                self.logger.warning("Inline settle of %s for %s deferred: %s", owed_stage, _record_key(doc), type(exc).__name__)

    async def _sync_entities_for_attached_copy(self, doc: dict[str, Any]) -> None:
        """Project the copy's taxonomy and its own record points into the entity index.

        ``sync_entities_for_duplicate`` is already best-effort internally; caught again here so a mock/mis-wired sink
        can never turn dedup's own bookkeeping into a failed event. A flip of the weight precision is the exception:
        it goes up, with the record still not COMPLETED, so its redelivery attaches and syncs again.
        """
        if self.sink_orchestrator is None:
            return
        try:
            await self.sink_orchestrator.sync_entities_for_duplicate(doc)
        except PrecisionFlip:
            raise
        except Exception as exc:
            self.logger.warning(
                "Entity vector sync failed for duplicate %s (non-fatal): %s",
                _record_key(doc),
                error_text(exc),
            )

    async def _restore_identity_after_failed_attach(
        self,
        record_key: str,
        prior_identity: dict[str, Any],
        attached_vrid: str | None,
    ) -> bool:
        """Best effort: the event is already failing, and its retry redoes the attach. True when the attach had in fact
        committed (its status write landed), so there is nothing to restore."""
        restored = False
        try:
            current = await self.graph_provider.get_document(
                record_key, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if (current or {}).get("indexingStatus") in (
                ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value,
            ):
                # The status write landed and only its answer was lost. The
                # attach is complete; taking its identity away now would leave
                # a finished record with no VRID and nothing to retry it.
                return True
            left_vrid = (current or {}).get("virtualRecordId")
            leaving = bool(left_vrid) and "virtualRecordId" in prior_identity and left_vrid != prior_identity["virtualRecordId"] and scope_fields_enabled()
            # The record leaves the virtual record it attached to: fenced like any other move off a shared one (see leaving_vrid)
            async with leaving_vrid(self.graph_provider, record_key, left_vrid, self.logger) if leaving else contextlib.nullcontext():
                restored = await run_copy.write_while_held(self.graph_provider, record_key, prior_identity)
            if not restored:
                raise IndexingError("record no longer exists")
        except Exception as e:
            if not restored:
                self.logger.error(
                    "Could not restore the previous content identity of %s after a failed "
                    "duplicate attach; it may still hold VRID %s until its retry: %s",
                    record_key,
                    attached_vrid,
                    error_text(e),
                )
                return False
            # The identity is back and only the fence failed, which leaves the connector not current: the re-sync is still owed.
            self.logger.error(
                "Restored the previous content identity of %s, but could not register the "
                "records still sharing its VRID: %s",
                record_key,
                error_text(e),
            )
        if not attached_vrid:
            return False
        try:
            await self.sync_vector_membership(attached_vrid)
        except Exception as e:
            self.logger.error(
                "Could not re-sync VRID %s after a failed duplicate attach; its points may "
                "still list %s until its retry or the next sync of that VRID: %s",
                attached_vrid,
                record_key,
                error_text(e),
            )
        return False

    async def on_event(
        self, event_data: dict[str, Any], spool_handle: SpoolHandle | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Process an event (``_dispatch_event``); the in-process pipeline's manifest is completed here.

        ``spool_handle`` is the record's spool file when its download was large: the file's content is then not in
        ``payload["buffer"]``. It is an argument of its own and never goes into the payload, which is serialised and
        republished. The caller keeps the handle until this generator is closed.

        The in-process pipeline indexes inside its ``process_*`` generators, so its run ends where they report
        ``INDEXING_COMPLETE``. A run that failed never gets there and keeps its open manifest.
        """
        before = current_paid_run()
        inner = self._dispatch_event(event_data, spool_handle) if spool_handle is not None else self._dispatch_event(event_data)
        completed = False
        try:
            async for event in inner:
                if event.event == IndexingEvent.INDEXING_COMPLETE:
                    completed = True
                    scope = current_paid_run()
                    if scope is not None and scope is not before and scope.in_process and self.config_service is not None:
                        await complete_run(scope, self.config_service, self.logger, sweep=not store_only_active())
                yield event
        except BaseException:
            # A run that failed keeps its open manifest, brought up to date: what it paid for stays protected.
            scope = current_paid_run()
            if scope is not None and scope is not before and self.config_service is not None:
                await abandon_run(scope, self.config_service, self.logger)
            raise
        finally:
            # First, before any await that can raise: nothing later in this task may write to this record's reason.
            release_wait_reason_sink()
            await inner.aclose()
            record_key = (event_data.get("payload") or {}).get("recordId")
            if isinstance(record_key, str):
                await self._finish_stale_fallback_note(record_key, completed=completed)
            # The run's parser identity belongs to this event: a context built later in the task for another record must not read it.
            parser_identity.end_run_identity()

    async def _dispatch_event(
        self, event_data: dict[str, Any], spool_handle: SpoolHandle | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Process events received from Kafka consumer, yielding phase completion events.

        Args:
            event_data: Dictionary containing:
                - event_type: Type of event (create, update, delete)
                - record_id: ID of the record
                - record_version: Version of the record
                - signed_url: Signed URL to download the file
                - connector_name: Name of the connector
                - metadata_route: Route to get metadata
                - gateRoute: the reader the record handler's gate accepted the file for, if any
            spool_handle: the record's spool file, for a large download (see ``on_event``). A file the in-process
                parser of its type can read from disk is read from there and never held whole in memory; any other
                is read into bytes here, before anything else uses it.

        Yields:
            Dict with 'event' key:
            - {'event': 'parsing_complete', 'data': {...}}
            - {'event': 'indexing_complete', 'data': {...}}
        """
        # Initialised here so the finally block can always safely release the
        # reference, regardless of where in the try block an exception occurs.
        file_content: bytes | str | None = None
        forced_record_id: str | None = None
        reported_record_id: str | None = None
        store_only = store_only_active()
        try:
            # Extract event type and record ID
            event_type = event_data.get(
                "eventType", EventTypes.NEW_RECORD.value
            )  # default to create
            # The three guards below used to `return` bare, yielding neither
            # PARSING_COMPLETE nor INDEXING_COMPLETE. The consumers read that as
            # a handler that failed for an unknown reason and retried it to the
            # dead-letter ceiling — three deliveries, no diagnosis, and on Kafka
            # not even a status write, because the handler took its no-error
            # path on the way out. A malformed envelope cannot come good on a
            # retry, so the first two raise a TERMINAL error and are reported
            # once; the third is a real race and drains instead.
            payload = event_data.get("payload")
            if payload is None:
                raise ProcessingError(
                    "Event has no payload",
                    details={"event_type": event_type},
                )
            # The reader the record handler's gate accepted the file for, when it judged one.
            gate_route = event_data.get("gateRoute")
            event_data = payload
            record_id = event_data.get("recordId")
            org_id = event_data.get("orgId")
            virtual_record_id = event_data.get("virtualRecordId")
            self.logger.debug(f"Processing event: {event_type}: for record {record_id} with virtual_record_id {virtual_record_id}")

            if not record_id:
                raise ProcessingError(
                    "Event has no recordId",
                    details={"event_type": event_type},
                )

            with stage("graph.record_read"):
                record = await self.graph_provider.get_document(
                    record_id,
                    CollectionNames.RECORDS.value,
                    # None below drains the message, so it has to mean "deleted" and
                    # nothing else. Without this a graph that is restarting answers
                    # None for every record in flight, each one is drained as though
                    # it had been deleted, and they sit at QUEUED until the stranded
                    # sweep notices an hour later.
                    raise_on_error=True,
                )

            if record is None:
                # Legitimately reachable: a record can be deleted between an
                # event being published and consumed. There is nothing to index
                # and nothing to fail, so drain the message rather than retry it.
                # WARNING, as the record handler's own read: None cannot tell a
                # deletion from an id that never existed (a producer bug).
                self.logger.warning("Record %s not found; dropping its event", record_id)
                yield PipelineEvent(
                    event=IndexingEvent.PARSING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                yield PipelineEvent(
                    event=IndexingEvent.INDEXING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                return

            # A retry repeats the original message, which still holds the id from
            # before its first attempt; the record holds the one that attempt saved.
            virtual_record_id = record.get("virtualRecordId") or virtual_record_id
            run_copy.enter(record_id, record)  # the content was read before this read of the record

            doc: dict[str, Any] = dict(record)
            # Read here, from the node as it was before this event wrote anything: `doc` is rewritten
            # (status, revision) before the vrid is chosen, so a marker read from it would match any event.
            embed_marker = marker_of(record)

            # Extract necessary data
            record_version = event_data.get("version", 0)
            connector = event_data.get("connectorName", "")
            # Resolved by the record handler: the stored mime when the event names none.
            mime_type = event_data.get("mimeType", "unknown")
            # A native Google file stores no extension; it is read as its export, never by its name's suffix.
            extension = file_types.read_extension(mime_type, event_data.get("extension", "unknown"))
            origin = event_data.get("origin", "CONNECTOR" if connector != "" else "UPLOAD")
            record_name = event_data.get("recordName", f"Untitled-{record_id}")

            file_content = event_data.get("buffer")
            # The spool file stands for the content only when the buffer holds none.
            spool = spool_handle if file_content is None else None

            # Connector streaming or JSON API responses may deliver already-parsed
            # Python objects (dict/list) instead of raw bytes.  Serialize them back
            # to a deterministic JSON byte string so every downstream consumer
            # (MD5 hashing, parsers, service pipeline) receives bytes uniformly.
            if isinstance(file_content, (dict, list)):
                file_content = json.dumps(file_content, sort_keys=True, ensure_ascii=False).encode("utf-8")

            # The revision every stage state and record-status write for this content is tied to.
            if spool is not None:
                # Hashed in pieces in a thread: the file is neither read whole nor read on the event loop.
                content_rev = await asyncio.to_thread(content_revision_of_file, spool.path)
                content_len = spool.size
            else:
                content_rev = content_revision(
                    bytes(file_content) if isinstance(file_content, (bytes, bytearray)) else str(file_content or "").encode("utf-8")
                )
                content_len = len(file_content) if file_content else 0
            doc_md5_from_connector = doc.get("md5Checksum")
            self.logger.debug(
                f"[DEBUG] file_content for MD5: type={type(file_content).__name__} len={content_len} "
                f"doc.md5Checksum(from connector)={doc_md5_from_connector}"
            )
            self.logger.debug(f"file_content type: {type(file_content)} length: {content_len}")
            record_type = doc.get("recordType")
            held = None if record_type == RecordTypes.CODE_FILE.value else file_types.inside_envelope(extension, record_name)
            envelope_md5 = None
            if held is not None:
                # A signed envelope (.p7m) is read as the file it holds, under that file's labels. `content_rev` stays
                # the envelope's: it is what the source sent and what a same-bytes update is compared with.
                envelope = await asyncio.to_thread(spool.read_bytes) if spool is not None else file_content
                inner = (
                    await asyncio.to_thread(signed_content, bytes(envelope))
                    if isinstance(envelope, (bytes, bytearray)) else None
                )
                if inner is None:
                    await self.processor._mark_record(
                        record_id, ProgressStatus.FILE_TYPE_NOT_SUPPORTED, reason=signed_file_without_content()
                    )
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                # `md5Checksum` stays the envelope's, like `content_rev`: a source compares it with the checksum of the
                # file it sent, and the held file's would read there as a change on every sync.
                envelope_md5 = await offload_if_large(
                    self._hash_for_dedup, bytes(envelope), record_type, doc.get("mimeType"), doc.get("connectorName"),
                    doc.get("recordName"),
                )
                del envelope
                if spool is not None:
                    # The held file takes the envelope's place in the spool: a large one is still parsed from the
                    # file, on its reader's own memory estimate, like the same file unsigned.
                    await asyncio.to_thread(spool.replace_content, inner)
                else:
                    file_content = inner
                content_len, (extension, mime_type) = len(inner), held
                del inner  # the parse below drops its own reference when it is done; this one would outlive it
            # What this run's parse will be recorded as: the type the event carries now, never the graph's at write time.
            parser_identity.begin_run_identity(None, path_decided=parser_identity.path_decides(
                mime_type, extension, record_name, record_type, event_data.get("filePath"),
                service=self._use_service_pipeline(),
            ))
            type_name, type_path = labels_that_type(
                connector or doc.get("connectorName"), record_name, event_data.get("filePath")
            )
            dispatch, code_ext, reads_as_code_file = self._read_plan(
                record_type, mime_type, extension, type_path, type_name, gate_route
            )
            is_code = _is_code_file(mime_type, code_ext)
            scans_for_secrets = self._scans_for_secrets(
                record_type, reads_as_code_file=reads_as_code_file, connector=connector or doc.get("connectorName"),
                route=dispatch.route if dispatch is not None else None,
            )
            shape_fields = await self._spool_shape_fields(
                dispatch, spool, scans_for_secrets=scans_for_secrets, code_ext=code_ext
            )
            if spool is not None and not self._reads_from_file(dispatch, spool, scans_for_secrets=scans_for_secrets):
                # A parser that cannot read a file takes bytes: with the signed envelope above, the only places a spool
                # file is read whole.
                file_content = await asyncio.to_thread(spool.read_bytes)
                spool = None

            # The same bytes again (an update re-delivered, or queued behind one that already indexed
            # them): nothing to parse or embed. Decided before anything is written, so `reason` and the
            # statuses stay as they are.
            # What the lines route would refuse of these bytes (judged as it will judge them), decided once for the two
            # places that must not keep a copy of such a file: the same-bytes skip and the dedup's twin.
            async def plan_code(planned: bytes) -> CodeFilePlan:
                return await plan_repository_code(
                    self.graph_provider, self.config_service, record_id, doc, record_name, event_data.get("filePath"), code_ext, planned,
                    repository_connector=is_repository_connector(connector or doc.get("connectorName")),
                )

            judged = await self._judge_before_dedup(
                connector or doc.get("connectorName"), dispatch.route if dispatch is not None else None, record_name,
                code_ext, extension, event_data, file_content, doc.get("recordType"),
                scans_for_secrets=scans_for_secrets, reads_as_code_file=reads_as_code_file,
                service=self._use_service_pipeline(),
                bounds_text=dispatch is not None and dispatch.route in _TEXT_ROUTES and file_types.is_bounded_text(code_ext)
                and not needs_preparing(dispatch.file_type),
                plan_code=plan_code,
            )
            lines_skip = judged.skip
            if self._is_same_bytes_update(
                event_type, event_data, record, content_rev, store_only=store_only,
                is_code=is_code or reads_as_code_file or record_type == RecordTypes.CODE_FILE.value,
                is_sql=mime_type in (MimeTypes.SQL_TABLE.value, MimeTypes.SQL_VIEW.value)
                or (dispatch is not None and dispatch.route in (Route.SQL_TABLE, Route.SQL_VIEW)),
                scans_for_secrets=scans_for_secrets,
            ) and lines_skip is None and (parser_ok := await self._parser_gate(
                record, record_id,
                event_labels=(mime_type, extension, record_name, record_type, event_data.get("filePath")),
            ))[0] and await self._skip_same_bytes(
                record, record_id, record_events=event_data.get("recordEvents") is True
            ):
                if parser_ok[1]:
                    await self._adopt_parser_identity(record, record_id, parser_ok[1])
                await self._restore_indexed_fields(
                    record, record_id, file_content, content_rev, spool=spool, md5=envelope_md5
                )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # A successful attempt never clears `reason` (the status writer only
            # sets it when non-empty), so drop the previous failure text here or
            # it outlives a good reindex.
            if doc.get("reason") and not store_only:
                self._require_persisted(
                    await self.update_record_fields(doc, {"reason": None}),
                    "Failed to clear the previous failure reason for record",
                    doc,
                )

            # The blob and the vectors are shared through the duplicate's
            # virtualRecordId, but block nodes are keyed by record, so a deduped
            # code file would otherwise be searchable and yet missing from the
            # code graph. Projected before the duplicate's COMPLETED status is
            # copied over: that status is what tells the edge builder the repo
            # has drained, so it must not precede the blocks. For the same
            # reason a failure propagates instead of leaving a COMPLETED record
            # with no blocks.
            before_reusing_status: Callable[[], Awaitable[None]] | None = None
            if is_code:
                # `_check_duplicate_by_md5` encodes only its own local binding,
                # so a str buffer reaches here unconverted and `decode_source`
                # (tree-sitter indexes by byte offset) would fail on it.
                code_bytes = (
                    file_content.encode("utf-8")
                    if isinstance(file_content, str)
                    else file_content
                )

                async def _project_duplicate_code() -> None:
                    await self.processor.project_code_blocks_to_graph(
                        record_id=record_id,
                        org_id=org_id,
                        record_group_id=doc.get("recordGroupId"),
                        connector_id=doc.get("connectorId"),
                        record_name=record_name,
                        file_path=event_data.get("filePath"),
                        language=_stated_language(connector or doc.get("connectorName"), code_ext),
                        content=code_bytes,
                        propagate_failure=True,
                    )

                before_reusing_status = _project_duplicate_code

            if self._use_service_pipeline():
                # The parsing and extraction services act for the org named in
                # the service token, and refuse a token that names none.
                org_id = org_id or doc.get("orgId")
                if not org_id:
                    raise ProcessingError(
                        f"Record {record_id} has no organisation: neither the event "
                        "nor the stored record carries an orgId",
                        record_id=record_id,
                        details={"event_type": event_type},
                    )

            # The page limit decides before dedup, resume and the IN_PROGRESS write, from the record as it was read.
            page_gate = await self._gate_page_limit(
                record=record, doc=doc, record_id=record_id, org_id=org_id, file_content=file_content,
                content_rev=content_rev, record_type=record_type, mime_type=mime_type, event_data=event_data,
                dispatch=dispatch, store_only=store_only, embed_marker=embed_marker, spool=spool, md5=envelope_md5,
            )
            if page_gate.settled:
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return
            early_md5 = page_gate.md5
            skip_over_limit_twins = page_gate.skip_over_limit_twins
            late_page_limit = page_gate.late_check

            # A repository file its route refuses (the lines route or the code route) is refused before a twin can be attached: a
            # copy of the same bytes indexed earlier (or its label) must never make a refused file share an indexed copy.
            if lines_skip is not None:
                early_skip, skipped_size = lines_skip
                async for event in self.processor._skip_code_file(
                    record_name, record_id, skipped_size, early_skip.skip_cause.value, early_skip.skip_reason,
                    org_id=org_id, virtual_record_id=virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            rebuild_shared_vrid = False
            # Calculate MD5 hash and check for duplicates for ALL record types
            # A store-only run stands on its own: attaching to a finished twin would copy that
            # record's statuses onto one whose statuses must stay as they are.
            with stage("graph.dedup"):
                # A symbols-only file (generated code, no vectors) never takes a twin's copy, nor gives its own (below).
                dedup_decision = DedupDecision() if store_only or judged.symbols_only else await within_dedup_budget(self._check_duplicate_by_md5(
                    file_content, doc, before_reusing_status=before_reusing_status,
                    content_rev=content_rev, scans_for_secrets=scans_for_secrets, md5=early_md5 or envelope_md5,
                    mail=dispatch is not None and dispatch.route in (Route.MSG, Route.EML),
                    skip_over_limit_twins=skip_over_limit_twins, spool=spool,
                    # A user's Force reindex re-parses and re-embeds: it is never settled by a twin, and a twin's
                    # identity is never copied onto it before the decision is made.
                    force_index=refresh_requested(event_data),
                ))
            if dedup_decision.skip_indexing:
                self.logger.debug("Duplicate record detected, skipping processing")
                if embed_marker:
                    await self._discard_embed_marker(doc, embed_marker, org_id)
                await notify_record_indexed(
                    connector_name=doc.get("connectorName"),
                    connector_id=doc.get("connectorId"),
                    external_record_group_id=doc.get("externalGroupId"),
                    org_id=doc.get("orgId"),
                )
                # Noted once the awaits above are done: a failure in them is not a skip.
                note(outcome="skipped", reason="duplicate", duplicate_of=dedup_decision.virtual_record_id)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return
            # In place, a rebuild changes what every holder reads: only while all of them have this content.
            rebuild_shared_vrid = dedup_decision.rebuild_shared_vrid and await others_have_content(
                self.graph_provider, doc.get("virtualRecordId"), record_id, doc.get("md5Checksum"),
            )
            if dedup_decision.virtual_record_id:
                # Different-collection duplicate: content identity was copied
                # onto `doc` inside _check_duplicate_by_md5; pick it up here
                # so the rest of this pipeline indexes under the reused VRID.
                virtual_record_id = dedup_decision.virtual_record_id
            if isinstance(file_content, str):
                file_content = file_content.strip()

            if (not file_content or file_content == b"") and spool is None:
                if is_code and not store_only:
                    # A file emptied to zero bytes is caught here, before parsing (B3).
                    await self.processor._drop_code_blocks(record_id)
                if not store_only:
                    await self._drop_the_previous_vectors_of_an_emptied_record(
                        doc, virtual_record_id, event_type
                    )
                await self.mark_record_status(doc, ProgressStatus.EMPTY)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            metadata_file_match = match_metadata_file_signature(
                file_content if spool is None else await asyncio.to_thread(spool.read_head, SIGNATURE_BYTES)
            )
            if metadata_file_match:
                self.logger.debug(
                    "Skipping OS metadata file (%s): %s",
                    metadata_file_match,
                    record_id,
                )
                await self.mark_record_status(doc, ProgressStatus.FILE_TYPE_NOT_SUPPORTED)
                note(outcome="skipped", reason="metadata_file")  # only once the status is written
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            if not store_only:
                parser_identity.begin_run_identity(parser_identity.parser_identity(
                    mime_type, extension, record_name, record_type, pipeline=self._pipeline_label(),
                    file_path=event_data.get("filePath"), connector_name=connector or doc.get("connectorName"),
                ))

            if refusal := await self.admit_paid_work(doc, event_type):
                # Settled here, as the page limit is: a raise would be retried, or have its sentence replaced by a
                # generic one. Both completion events, so the message is acked once.
                await self.mark_record_status(doc, ProgressStatus.FAILED, reason=refusal)
                note(outcome="refused", reason="not_admitted")
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # Fail fast, before writing IN_PROGRESS, if the parsing service's
            # circuit breaker is already open. This is an in-memory check (no
            # HTTP call) so it doesn't add latency on the happy path, but it
            # stops every incoming record from being written to IN_PROGRESS
            # and burning a parsing-semaphore slot on a service we already
            # know is down.
            # A repository file indexed as its own lines never calls the parsing service, so its outage does not stop it.
            lines_route = self._reads_as_lines(
                connector or doc.get("connectorName"), dispatch.route if dispatch is not None else None, record_name,
                code_ext, extension, event_data, file_content, doc.get("recordType"),
            )
            if self._use_service_pipeline() and not lines_route and self.parsing_client.circuit_open:
                raise ServiceUnavailableError(
                    "Parsing service circuit breaker is open; failing fast",
                    status_code=503,
                    service_name="ParsingService",
                    delivered=False,  # nothing was sent: the record waits for the service, it is not charged an attempt
                )

            if self._use_service_pipeline():
                # Consumer holds MAX_CONCURRENT_INDEXING before invoking us.
                # Parsing slots are requested below via START_PARSING so up to
                # MAX_CONCURRENT_INDEXING records can show IN_PROGRESS while at
                # most MAX_CONCURRENT_PARSING are actively parsing.
                processing_started_at = event_data.get(
                    "_processing_started_at",
                    get_epoch_timestamp_in_ms(),
                )
                await self.update_record_fields(
                    doc,
                    {
                        "parsingStatus": ProgressStatus.IN_PROGRESS.value,
                        "indexingStatus": ProgressStatus.IN_PROGRESS.value,
                        "processingStartedAt": processing_started_at,
                        "contentRev": content_rev,
                    },
                    attempt_start=True,
                )
            else:
                # Legacy inline pipeline: parse+index run in-process without a
                # phase boundary we can hook, keep the historical behaviour.
                await self.mark_record_status(
                    doc, ProgressStatus.IN_PROGRESS, content_rev=content_rev, parsing_starts=True
                )

            # While the parse waits for a parsing slot, the record says so (never on a store-only run). Bound after the
            # attempt's start write, whose processingStartedAt fences the writes to this attempt.
            if not store_only:
                bind_wait_reason_sink(
                    record_id, self.graph_provider, attempt_started_at=doc.get("processingStartedAt"),
                )

            if self.stage_ingress is not None and bool(event_data.get("forceReindex")):
                self.stage_ingress.mark_forced(record_id)
                forced_record_id = record_id
            if self.stage_ingress is not None and event_data.get("recordEvents") is True:
                # The request asked that its outcome be reported: the stage jobs it leads to carry the flag.
                self.stage_ingress.mark_record_events(record_id)
                reported_record_id = record_id

            prev_virtual_record_id = None
            abandoned_virtual_record_id = None
            from app.config.constants.arangodb import (
                RECONCILIATION_ENABLED_EXTENSIONS,
                RECONCILIATION_ENABLED_MIME_TYPES,
            )
            delivery_id = event_data.get(DELIVERY_ID_KEY)
            # Kinds whose stored blocks are not the whole content (code is read from the bytes, SQL
            # tables keep a few rows), runs that do not index, and pushed records never resume or leave a marker.
            resumable_kind = (
                not store_only
                and not is_code
                and not reads_as_code_file
                and mime_type not in (MimeTypes.SQL_TABLE.value, MimeTypes.SQL_VIEW.value)
                and current_run() is None
                and bool(delivery_id)
                and not rebuild_shared_vrid
                and not dedup_decision.virtual_record_id
                # A pushed record's values ride with the downloaded bytes and are not part of the stored blocks, so a
                # resume could not hand them on and would publish an artifact set without them: parse it again.
                and not record_is_push_origin(doc)
            )
            keep_old_copy.end_swap()
            # A run that replaces an indexed copy writes the new set under a fresh vrid and keeps the record on the old one until
            # that set commits (keep_old_copy). Refused unless the fleet is confirmed; then the run keeps the order it always had.
            swap_old_vrid = None
            if (
                not store_only
                and doc.get("virtualRecordId")
                and (doc.get("hasIndexedCopy") is True or doc.get("indexingStatus") == ProgressStatus.COMPLETED.value)
                and await keep_old_copy.swap_allowed(self.config_service)
            ):
                swap_old_vrid = doc.get("virtualRecordId")
            checkpoint = None
            if resumable_kind and may_resume(
                embed_marker,
                delivery_id=delivery_id,
                rev=content_rev,
                node_vrid=keep_old_copy.pending_of(doc) or doc.get("virtualRecordId"),
                force_reindex=bool(event_data.get("forceReindex")),
            ) and not (scans_for_secrets and doc.get("secretsRedacted") is None):
                # A record that must be scanned and was not (blocks stored before the scan applied to it) is parsed again.
                checkpoint = await self.processor.load_checkpoint(embed_marker[EMBED_VRID], org_id, content_rev)
            # The id this run found, against the ones it mints below.
            found_virtual_record_id = virtual_record_id
            if store_only:
                # Nothing is reconciled and nothing is cleaned up: a record with automatic indexing off holds no
                # vectors, so its content is stored under its own id, or a new one when others share it.
                if virtual_record_id and await self._held_by_another_record(record_id, org_id, virtual_record_id):
                    virtual_record_id = new_time_ordered_id()
            elif checkpoint is not None:
                # The same event again: keep the vrid its points are under instead of minting one.
                virtual_record_id = embed_marker[EMBED_VRID]
                if event_type in (EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value) and (
                    mime_type in RECONCILIATION_ENABLED_MIME_TYPES
                    or extension in RECONCILIATION_ENABLED_EXTENSIONS
                ):
                    prev_virtual_record_id = virtual_record_id
            elif rebuild_shared_vrid:
                # Identical content under a VRID that lost its stored content:
                # isolating would fix only this record and leave the others
                # sharing that VRID unreadable, so rebuild it in place.
                virtual_record_id = doc.get("virtualRecordId")
                self.logger.info(
                    f"Rebuilding shared vrid {virtual_record_id} whose stored content is missing"
                )
                prev_virtual_record_id = virtual_record_id
            elif event_type == EventTypes.UPDATE_RECORD.value or event_type == EventTypes.REINDEX_RECORD.value:
                # For reconciliation-enabled types, decide whether to keep or generate new vrid
                is_reconciliation_type = (
                    mime_type in RECONCILIATION_ENABLED_MIME_TYPES
                    or extension in RECONCILIATION_ENABLED_EXTENSIONS
                )
                if is_reconciliation_type:
                    # The stored blocks under this id are what the run diffs against.
                    prev_virtual_record_id = virtual_record_id
                else:
                    abandoned_virtual_record_id = virtual_record_id
                    virtual_record_id = new_time_ordered_id()
            elif virtual_record_id and not dedup_decision.virtual_record_id:
                # A new-record event for a record that has a copy already (sent again after a rebuild, or a retry). The other
                # files that share the copy may have other content by now, so this run does not write over it.
                holders = await self.graph_provider.get_records_by_virtual_record_id(
                    virtual_record_id, raise_on_error=True, visibility=RecordVisibility.ALL,
                )
                if any(holder != record_id for holder in holders):
                    abandoned_virtual_record_id = virtual_record_id
                    virtual_record_id = new_time_ordered_id()

            # A changed file can arrive as any event (a connector save and a resend are newRecord), so the holders decide, not the
            # type: content another record holds is never rewritten. A rebuild, and a run that takes a duplicate's id for another
            # collection, write under it only while every holder is recorded with these bytes.
            same_bytes = rebuild_shared_vrid or (
                virtual_record_id == dedup_decision.virtual_record_id
                and event_type not in (EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value)
            )
            if (
                not store_only
                and virtual_record_id
                and (rebuild_shared_vrid or virtual_record_id == found_virtual_record_id or checkpoint is not None)
                and await self._held_by_another_record(
                    record_id, org_id, virtual_record_id,
                    same_bytes_md5=doc.get("md5Checksum") if same_bytes else None,
                )
            ):
                self.logger.info("Record %s gets its own copy: vrid %s is shared", record_id, virtual_record_id)
                abandoned_virtual_record_id = virtual_record_id
                virtual_record_id = new_time_ordered_id()
                checkpoint = None
                rebuild_shared_vrid = False

            vrid_minted_here = virtual_record_id is None
            if virtual_record_id is None:
                virtual_record_id = new_time_ordered_id()
            # A first index under an id minted just now: the record has never named a vrid, no interrupted run left a marker,
            # and nothing was resumed, swapped, rebuilt or shared. No point can exist under it.
            first_index_vrid = is_first_index_vrid(
                minted_here=vrid_minted_here,
                stored_vrid=doc.get("virtualRecordId"),
                marker=embed_marker,
                resumed=checkpoint is not None,
                store_only=store_only,
                rebuild_shared=rebuild_shared_vrid,
                twin_vrid=dedup_decision.virtual_record_id,
                swap_old_vrid=swap_old_vrid,
                prev_vrid=prev_virtual_record_id,
                abandoned_vrid=abandoned_virtual_record_id,
            )

            leave_old_copy: Callable[[], Awaitable[None]] | None = None
            route_is_pdf_for_limit = dispatch is not None and dispatch.route is Route.PDF and not reads_as_code_file
            swap_new = False
            # The page count is not known yet for a PDF the late check will measure: the record keeps the copy it names until then.
            defer_isolation = _DEFER_ISOLATION and late_page_limit is not None and checkpoint is None and route_is_pdf_for_limit
            # A first index may skip the membership resync after its write if no membership operation touches the vrid meanwhile: the
            # token and the refused mark are taken here, before the first write that names the vrid. A deferred run opens nothing.
            fresh_token = await membership_seq.open_first_index_token(virtual_record_id, deferred=defer_isolation) if first_index_vrid else None
            if swap_old_vrid and checkpoint is None and not rebuild_shared_vrid:
                # A Force reindex of a collection file is sent as newRecord, so the request decides, not only the event type.
                forced = refresh_requested(event_data)
                if virtual_record_id == swap_old_vrid and (
                    forced or event_type in (EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value)
                ):
                    # Kept in place for a diff: only a forced run (it re-embeds everything) and a first pass (no stored
                    # reconciliation metadata to diff against) replace the copy. Both used to purge the old points first.
                    replace = forced
                    if not replace:
                        blob_storage = getattr(self.sink_orchestrator or getattr(self.processor, "sink_orchestrator", None), "blob_storage", None)
                        if blob_storage is not None:
                            # A failed read fails the event (it is retried): it is never read as "no metadata".
                            replace = not await blob_storage.get_reconciliation_metadata(swap_old_vrid, org_id)
                    if replace:
                        prev_virtual_record_id = swap_old_vrid
                        virtual_record_id = new_time_ordered_id()
                if virtual_record_id != swap_old_vrid:
                    swap_new = True
                    # The old copy is released after the commit, not before the parse.
                    abandoned_virtual_record_id = None

            there_before = (doc.get("virtualRecordId"), event_data.get("virtualRecordId"), dedup_decision.virtual_record_id)
            begin_content_write(record_id, in_place=checkpoint is None and virtual_record_id in there_before)

            # Persist the vrid this attempt will index under *before* parsing
            # starts. If this attempt fails partway through (after vectors are
            # written but before indexingStatus=COMPLETED), the retry re-reads
            # this same vrid from the record instead of minting a fresh one
            # (an interrupted embedding resumes under it; a reconciliation-enabled
            # type diffs against its stored blocks) so the orphaned vectors are
            # not abandoned. A type that is not reconciled block by block and
            # is not resuming mints a new vrid below, and its old one is cleaned.
            if swap_new:
                await self._begin_swap(
                    doc, swap_old_vrid, virtual_record_id, org_id, forced=refresh_requested(event_data)
                )
            elif (
                swap_old_vrid
                and checkpoint is not None
                and keep_old_copy.pending_of(doc) == virtual_record_id
            ):
                # The same event again, resuming into the copy it was writing: the pending vrid already names it.
                keep_old_copy.begin_swap(keep_old_copy.SwapRun(_record_key(doc), org_id, swap_old_vrid, virtual_record_id))
            else:
                async def _leave_old_copy(new_vrid: str = virtual_record_id, abandoned: str | None = abandoned_virtual_record_id) -> None:
                    if new_vrid != doc.get("virtualRecordId"):
                        await self.update_record_fields(doc, {"virtualRecordId": new_vrid})
                    if abandoned and abandoned != new_vrid:
                        await self._release_abandoned_vrid(org_id, abandoned)

                if defer_isolation:
                    # The page count is not known yet: the record stays on the copy it names, untouched, until the late check lets the
                    # file through. A keep or a refusal then decides on the record exactly as the event found it, on any delivery.
                    leave_old_copy = _leave_old_copy
                else:
                    await _leave_old_copy()

            if resumable_kind:
                begin_attempt(EmbedAttempt(
                    delivery_id=str(delivery_id),
                    rev=content_rev,
                    vrid=virtual_record_id,
                    prior=embed_marker,
                    resume=checkpoint is not None,
                ))
                progress = current_progress()
                if progress is not None:
                    prior_seconds, prior_uncounted = carried_counters(embed_marker, str(delivery_id))
                    progress.bind(
                        record_id=record_id,
                        delivery_id=str(delivery_id),
                        prior_seconds=prior_seconds,
                        prior_uncounted=prior_uncounted or 0,
                        commit=self._cut_writer(record_id, str(delivery_id)),
                        display=self._display_writer(record_id, str(delivery_id)),
                    )
            else:
                end_attempt()
                if embed_marker:
                    # A marker only an attempt that embeds under it can use; this kind of run never will.
                    self._require_persisted(
                        await self.update_record_fields(doc, cleared_fields()),
                        "Failed to clear the embedding marker of record",
                        doc,
                    )
            mark_fresh_vrid(
                virtual_record_id if first_index_vrid else None,
                token=fresh_token[0] if fresh_token else None,
                mark=fresh_token[1] if fresh_token else None,
            )
            stored_vrid = record.get("virtualRecordId")
            if keeps_stored_row_text(event_type, event_data, stored_vrid, org_id, store_only=store_only):
                # Read only if a table asks.
                offer_previous_rows(PreviousRows(
                    lambda: self.processor.load_stored_blocks(stored_vrid, org_id), self.logger, record_id,
                ))
            else:
                end_previous_rows()
            if checkpoint is not None:
                # No parse permit is taken: the START_DOWNLOAD reservation already covers this record's
                # size until INDEXING_COMPLETE, and the loaded blocks are the parse output it was sized for.
                self.logger.info(
                    "Record %s: resuming from the stored blocks of an interrupted attempt", record_id
                )
                file_content = None
                async for event in self.processor.resume_from_checkpoint(
                    record_id, checkpoint, virtual_record_id, event_type, prev_virtual_record_id,
                ):
                    yield event
                return

            # Ask the consumer for a nested parsing slot only after the record
            # is already IN_PROGRESS under the outer indexing gate. Tier/size
            # are already known here (extension, mime and content_len were
            # read above) so the consumer can route to the matching
            # resource_governor pool instead of re-deriving format itself.
            # content_len is a char count for str content (set before we knew
            # the type); re-derive actual bytes here so XL-cost routing isn't
            # underestimated for non-ASCII text.
            size_bytes = (
                len(file_content.encode("utf-8"))
                if isinstance(file_content, str)
                else content_len
            )
            inspected = InspectedFacts()
            # The reader that runs decides a heavy tier: a PDF labelled txt is parsed by the PDF reader. On the service
            # pipeline that is the parser the service resolves from these labels, not the in-process one.
            reader = (
                file_types.format_tier(file_types.parse_format(mime_type, extension))
                if self._use_service_pipeline()
                else file_types.read_tier(dispatch)
            )
            parse_tier = reader_tier(extension, mime_type, reader)
            if wants_inspection(extension, mime_type, file_content if spool is None else spool):
                # Before the parse slot: the page count and text layer correct the class the record was admitted
                # under (a size is rarely known), so a 1000-page file never waits among the small ones.
                yield PipelineEvent(
                    event=IndexingEvent.START_INSPECT,
                    data=PipelineEventData(
                        record_id=record_id, tier=parse_tier, size_bytes=size_bytes
                    ),
                )
                inspected = await inspect_facts(
                    file_content if spool is None else spool,
                    label=record_name, extension=extension, mime_type=mime_type,
                )
            yield PipelineEvent(
                event=IndexingEvent.START_PARSING,
                data=PipelineEventData(
                    record_id=record_id,
                    tier=parse_tier,
                    size_bytes=size_bytes,
                    **shape_fields,
                    **(
                        {"pages": inspected.pages, "scanned": inspected.scanned}
                        if inspected.pages
                        else {"cells": inspected.cells} if inspected.cells else {}
                    ),
                ),
            )

            if scans_for_secrets:
                # Once, ahead of both pipelines: blocks, embeddings, LLM
                # extraction and read_code all derive from these bytes.
                redacted = await self._redact_code_secrets(doc, record_name, file_content, scanned=judged)
                judged.raw = judged.redacted = judged.result = None  # used: the copies are not held through the parse
                if redacted is None:
                    # Refused like any repository file: the copy it had indexed before (maybe never scanned) goes too.
                    async for event in self.processor._skip_code_file(
                        record_name, record_id, size_bytes, SkipCause.TOO_LARGE.value, FILE_TOO_LARGE,
                        org_id=org_id, virtual_record_id=virtual_record_id,
                    ):
                        if event.event == IndexingEvent.PARSING_COMPLETE:
                            file_content = None
                        yield event
                    return
                file_content = redacted

            route = dispatch.route if dispatch is not None else None
            if dispatch is not None and not lines_route and needs_preparing(dispatch.file_type):
                # Ahead of both pipelines: the password check reads the file as it arrived, and
                # each pipeline then parses the plain package or the decoded text.
                refusal = binary_text_file(code_ext)
                try:
                    prepared = await prepare_file(
                        file_content, dispatch.file_type, extension=extension, mime_type=mime_type
                    )
                except UnsupportedFormatError as e:
                    prepared, refusal = None, e.message
                if prepared is None:
                    await self.processor._mark_record(
                        record_id,
                        ProgressStatus.FILE_TYPE_NOT_SUPPORTED,
                        reason=refusal,
                    )
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                file_content, extension, mime_type = prepared.content, prepared.extension, prepared.mime_type
            elif not lines_route and (extra := file_types.extra_type_of_text(dispatch, code_ext)) is not None:
                with contextlib.suppress(UnsupportedFormatError):
                    prepared = await prepare_file(file_content, extra, extension=extension, mime_type=mime_type)
                    file_content, extension, mime_type = prepared.content, prepared.extension, prepared.mime_type
                    route = Route.MD
            elif route in _TEXT_ROUTES and not lines_route and file_types.is_bounded_text(code_ext) and file_content:
                # A .log/.cfg read as text (the text path, Markdown, the code parser) has the same
                # cap, so its embedding cost is bounded. One whose content is a PDF, an image, JSON
                # and so on reaches its own parser with its own bytes; the hard limit bounds it. A repository file read as
                # lines is kept whole (its line numbers are the file's) and held to the code size limit below instead.
                file_content, _truncated = await bound_text(file_content)

            if self._reads_as_lines(
                connector or doc.get("connectorName"), route, record_name, code_ext, extension, event_data, file_content,
                doc.get("recordType"),
            ):
                # A repository's file is source: its lines are kept as they are, whichever reader its type names.
                # Like any repository text file, it is held to the code size limit and refused when binary.
                lines_bytes = file_content.encode("utf-8") if isinstance(file_content, str) else bytes(file_content)
                if (skip := repository_skip(record_name, event_data.get("filePath"), lines_bytes)
                        or await self._generated_role_skip(plan_code, lines_bytes)) is not None:
                    async for event in self.processor._skip_code_file(
                        record_name, record_id, len(lines_bytes), skip.skip_cause.value, skip.skip_reason,
                        org_id=org_id, virtual_record_id=virtual_record_id,
                    ):
                        if event.event == IndexingEvent.PARSING_COMPLETE:
                            file_content = content_bytes = lines_bytes = None
                        yield event
                    return
                lines_bytes = None  # the copy made for the check is not held through the parse
                async for event in self.processor.process_plain_text_document(
                    recordName=record_name,
                    recordId=record_id,
                    text_binary=decode_text(file_content) if isinstance(file_content, (bytes, bytearray)) else file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    source_lines=packs_source_lines(record_name),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            image_type = dispatch.file_type.key if dispatch is not None and dispatch.file_type else extension
            # A Private AI mode reads a picture with its local OCR here; the parsing service has no OCR step for it.
            local_image_ocr = await self._image_ocr(org_id, record_id, image_type) if route is Route.IMAGE else None

            # ── New service pipeline (opt-in via USE_PARSING_SERVICE=true) ──
            if self._use_service_pipeline() and local_image_ocr is None:
                if isinstance(file_content, str):
                    content_bytes = file_content.encode("utf-8")
                else:
                    content_bytes = file_content

                service_mime_type, service_extension = mime_type, extension
                service_language = None
                if reads_as_code_file:
                    # The parsing service picks a parser from mime and extension
                    # alone, so the decision the in-process code path makes is
                    # made here before the bytes are sent.
                    plan = await plan_repository_code(
                        self.graph_provider, self.config_service, record_id, doc, record_name,
                        event_data.get("filePath"), code_ext, content_bytes, connector_name=connector or doc.get("connectorName"),
                        repository_connector=is_repository_connector(connector or doc.get("connectorName")),
                    )
                    if plan.route is CodeFileRoute.SKIP or (
                        plan.route is CodeFileRoute.TEXT and not is_document_name(record_name)
                    ):
                        # The service would read source with no grammar as Markdown, and download pictures its text mentions.
                        if is_clearable_parse_note(doc.get(INDEXING_NOTE_FIELD)):
                            self.stale_fallback_notes[record_id] = doc  # an in-process run, as below
                        async for event in self.processor.process_code_document(
                            recordName=record_name,
                            recordId=record_id,
                            code_binary=content_bytes,
                            virtual_record_id=virtual_record_id,
                            extension=code_ext,
                            file_path=event_data.get("filePath"),
                            event_type=event_type,
                            prev_virtual_record_id=prev_virtual_record_id,
                        ):
                            if event.event == IndexingEvent.PARSING_COMPLETE:
                                file_content = content_bytes = None
                            yield event
                        return
                    if plan.route in (CodeFileRoute.DELIMITED, CodeFileRoute.STRUCTURED):
                        service_extension = plan.parser
                        service_mime_type = get_mime_type_for_extension(
                            plan.parser, fallback=mime_type
                        )
                    elif plan.route is CodeFileRoute.CODE:
                        # The event may carry no extension, or one that
                        # disagrees with the file's name. The one the grammar
                        # was chosen by is what makes the service pick the code
                        # parser over the text one a text/plain mime implies.
                        service_extension = plan.extension
                        if service_extension in file_types.CODE_LANGUAGE_BY_EXTENSION:
                            # No grammar: the extension alone would also decide another connector's file.
                            service_extension = file_types.LINE_SPAN_SERVICE_EXTENSION
                        if (connector or doc.get("connectorName")) == Connectors.CUSTOM_SOURCE.value:
                            # The service would tell the language by the record's name, which here is a title.
                            service_language = plan.parser
                if route is Route.EML:
                    # The service would read a repository's .eml, stored as text/plain, as text: encoded attachments and all.
                    service_mime_type = MimeTypes.EML.value

                async for event in self._orchestrate_via_services(
                    record_id=record_id,
                    org_id=org_id,
                    virtual_record_id=virtual_record_id,
                    record_name=record_name,
                    mime_type=service_mime_type,
                    extension=service_extension,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    file_content=content_bytes,
                    is_code=is_code,
                    file_path=event_data.get("filePath"),
                    content_rev=content_rev,
                    language=service_language,
                    late_page_limit=late_page_limit,
                    leave_old_copy=leave_old_copy,
                    allow_remote_fetch=not record_is_push_origin(doc),
                    symbols_only=reads_as_code_file and plan.symbols_only,
                    # A mail's text is decoded by the service's reader, where the scan of the bytes above cannot see it.
                    redact_secrets=scans_for_secrets and route in (Route.MSG, Route.EML),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                        page_gate.inspected = None
                    yield event
                return

            # ── Legacy per-format dispatch (existing behaviour) ──────────────
            # In process only: a service run writes its own note, with the status, in ``_persist_parsing_completed``.
            if is_clearable_parse_note(doc.get(INDEXING_NOTE_FIELD)):
                self.stale_fallback_notes[record_id] = doc
            # The same manifest the service pipeline writes: retention is by reference on this path too.
            in_process_run = start_run(content_rev, "index")
            if in_process_run is not None:
                in_process_run.in_process = True
            # The parsing service makes the same check on its own side.
            if spool is not None:
                await asyncio.to_thread(self._raise_if_spooled_office_encrypted, spool, extension, mime_type)
            else:
                raise_if_password_protected_office(
                    file_content, extension=extension, mime_type=mime_type
                )
            if route is Route.GOOGLE_SLIDES:
                self.logger.debug("Processing Google Slides")
                async for event in self.processor.process_pptx_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    pptx_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.GOOGLE_DOCS:
                self.logger.debug("Processing Google Docs")
                async for event in self.processor.process_docx_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    docx_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.GOOGLE_SHEETS:
                self.logger.debug("Processing Google Sheets")
                async for event in self.processor.process_excel_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    excel_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.HTML:
                async for event in self.processor.process_html_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    html_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            # Must precede the PLAIN_TEXT branch: code files routinely arrive as
            # text/plain, and that branch returns early.
            if route is Route.CODE:
                async for event in self.processor.process_code_document(
                    recordName=record_name,
                    recordId=record_id,
                    code_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    extension=code_ext,
                    file_path=event_data.get("filePath"),
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.TXT:
                async for event in self.processor.process_txt_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    txt_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    recordType=record_type,
                    connectorName=connector,
                    origin=origin,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.BLOCKS:
                self.logger.debug("Processing Blocks Container")
                async for event in self.processor.process_blocks(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    blocks_data=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.GMAIL:
                async for event in self.processor.process_gmail_message(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    mail_content=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event
                return

            if route is Route.PDF:
                async for event in self._dispatch_pdf_binary(
                    record_name=record_name,
                    record_id=record_id,
                    record_version=record_version,
                    connector=connector,
                    org_id=org_id,
                    pdf_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    content_rev=content_rev,
                    after_inspection=late_page_limit,
                    inspected=page_gate.inspected,
                    leave_old_copy=leave_old_copy,
                    stored_layer=doc.get(ocr_viewing.OCR_LAYER_DOCUMENT_ID),
                    **({} if spool is None else {"spool": spool}),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                        page_gate.inspected = None
                    yield event

            elif route is Route.EPUB:
                async for event in self.processor.process_epub_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    epub_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.DOCX:
                async for event in self.processor.process_docx_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    docx_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    **self._spool_kw(spool),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.DOC:
                async for event in self.processor.process_doc_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    doc_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.XLSX:
                async for event in self.processor.process_excel_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    excel_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    **self._spool_kw(spool),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.XLS:
                async for event in self.processor.process_xls_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    xls_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.CSV:
                async for event in self.processor.process_delimited_document(
                    recordName=record_name,
                    recordId=record_id,
                    file_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.TSV:
                async for event in self.processor.process_delimited_document(
                    recordName=record_name,
                    recordId=record_id,
                    file_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    extension=ExtensionTypes.TSV.value,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.PPTX:
                async for event in self.processor.process_pptx_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    pptx_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    **self._spool_kw(spool),
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.PPT:
                async for event in self.processor.process_ppt_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    ppt_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.MD:
                async for event in self.processor.process_md_document(
                    recordName=record_name,
                    recordId=record_id,
                    md_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.MDX:
                async for event in self.processor.process_mdx_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    mdx_content=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.SQL_TABLE:
                self.logger.debug(f"Processing SQL Table: {record_id}")
                async for event in self.processor.process_sql_structured_data(
                    recordName=record_name,
                    recordId=record_id,
                    json_content=file_content,
                    virtual_record_id=virtual_record_id,
                    record_type="SQL_TABLE",
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.SQL_VIEW:
                self.logger.debug(f"Processing SQL View: {record_id}")
                async for event in self.processor.process_sql_structured_data(
                    recordName=record_name,
                    recordId=record_id,
                    json_content=file_content,
                    virtual_record_id=virtual_record_id,
                    record_type="SQL_VIEW",
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.JSON:
                async for event in self.processor.process_structured_document(
                    recordName=record_name,
                    recordId=record_id,
                    file_content=file_content,
                    virtual_record_id=virtual_record_id,
                    extension=ExtensionTypes.JSON.value,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.YAML:
                async for event in self.processor.process_structured_document(
                    recordName=record_name,
                    recordId=record_id,
                    file_content=file_content,
                    virtual_record_id=virtual_record_id,
                    extension=ExtensionTypes.YAML.value,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.IMAGE:
                local_ocr = local_image_ocr
                if local_ocr is not None:
                    # A Private AI mode reads the picture's text with its local OCR, as it reads scanned pages.
                    provider, limits = local_ocr
                    image_events = self.processor.process_image_with_ocr(
                        record_id, file_content, virtual_record_id, provider=provider, limits=limits,
                        extension=str(image_type), event_type=event_type, prev_virtual_record_id=prev_virtual_record_id,
                    )
                else:
                    image_events = self.processor.process_image(
                        record_id,
                        file_content,
                        virtual_record_id,
                        event_type=event_type,
                        prev_virtual_record_id=prev_virtual_record_id,
                        image_type=str(image_type) if image_type else None,
                    )
                async for event in image_events:
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route in (Route.MSG, Route.EML):
                async for event in self.processor.process_msg_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    msg_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                    extension=route.value,
                    redact_secrets=scans_for_secrets,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.LIBREOFFICE_DOCX and dispatch.file_type and dispatch.file_type.libreoffice_from:
                async for event in self.processor.process_libreoffice_document(
                    recordName=record_name,
                    recordId=record_id,
                    version=record_version,
                    source=connector,
                    orgId=org_id,
                    binary=file_content,
                    input_ext=dispatch.file_type.libreoffice_from,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            elif route is Route.PLAIN_TEXT:
                async for event in self.processor.process_plain_text_document(
                    recordName=record_name,
                    recordId=record_id,
                    text_binary=file_content,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ):
                    if event.event == IndexingEvent.PARSING_COMPLETE:
                        file_content = content_bytes = None
                    yield event

            else:
                raise UnsupportedFormatError(
                    extension, f"Unsupported file extension: {extension} (mime type {mime_type})"
                )

        finally:
            if forced_record_id is not None and self.stage_ingress is not None:
                self.stage_ingress.clear_forced(forced_record_id)
            if reported_record_id is not None and self.stage_ingress is not None:
                self.stage_ingress.clear_record_events(reported_record_id)
            # Release the file-content reference so the async-generator frame
            # does not keep megabytes of raw bytes alive after aclose().
            # Buffer cleanup from the payload dict is handled by record.py's
            # finally (payload.pop("buffer", None)), which holds the unambiguous
            # reference to the inner payload dict.
            file_content = None

