"""HTTP client for the Parsing Service.

Usage::

    client = ParsingClient(service_url="http://localhost:8092")
    result = await client.parse(
        file_content=pdf_bytes,
        record_name="report.pdf",
        mime_type="application/pdf",
        extension="pdf",
    )
    block_container = result.block_container
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from docling_core.types.doc.document import DoclingDocument
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.config import file_types
from app.config.constants.service import TokenScopes
from app.exceptions.indexing_exceptions import PasswordProtectedError
from app.models.blocks import BlocksContainer
from app.modules.parsers.pptx.pptx_parser import mark_slides_of_deck
from app.modules.parsers.unread_pictures import unread_pictures_metadata
from app.modules.pipeline.fingerprint import content_revision
from app.services.base_client import (
    BaseServiceClient,
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
    earlier_attempt_delivered,
)
from app.services.docling.client import DoclingNotServing, DoclingUnavailableError
from app.services.llm_gateway.gateway import RateLimited
from app.services.messaging.backpressure import get_default_backpressure_coordinator
from app.services.messaging.config import messaging_env
from app.services.paid_cache.access import ambient_identity
from app.services.paid_cache.orphan import RecordGone, RecordHandBack, current_guard
from app.services.paid_cache.run import current_run
from app.services.paid_calls.issuer import (
    bound_grant_claims,
    current_grant_claims,
    current_grant_ttl_s,
    grant_claims_for,
)
from app.services.parsing.interface import (
    AI_SETTINGS_UNAVAILABLE_REASON,
    DOCLING_UNAVAILABLE_REASON,
    DRAIN_MARK_HEADER,
    STORED_ROWS_PART,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.services.parsing.remote_concurrency import note_parsing_service_throttle, remote_parse_concurrency
from app.services.parsing.wait_reason import note_parsing_capacity_wait
from app.utils.converters.caption_map import apply_caption_map
from app.utils.llm import LLMUnavailableError
from app.utils.table_row_memory import encode_stored_tables, previous_row_texts
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

if TYPE_CHECKING:
    from app.modules.parsers.pdf.docling_processor import DoclingProcessor
    from app.services.messaging.backpressure import BackpressureCoordinator

logger = logging.getLogger(__name__)


class _ParseSuccessPayload(BaseModel):
    """Shape of a successful ``/api/v1/parse`` response body.

    Validated before field access so a malformed payload raises
    ``ParsingClientError`` instead of an ``AttributeError`` deep in ``parse()``.
    """

    success: bool
    block_container: dict[str, Any] | None = None
    raw_document: str | None = None
    provider_used: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _exactly_one_payload(self) -> "_ParseSuccessPayload":
        if (self.block_container is None) == (self.raw_document is None):
            raise ValueError(
                "Exactly one of block_container or raw_document must be set"
            )
        return self


class ParsingClientError(Exception):
    """Raised by ParsingClient when a parsing request fails."""

    def __init__(
        self,
        code: ParseErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
        *,
        queued_reason: str | None = None,
        waits_for_service: bool = False,
        earlier_delivered: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}
        # True only for a refusal that used nothing of the record (the service was busy, or could not read its settings, before
        # any work): the record waits for the service instead of being charged an attempt. Absent means counted.
        self.waits_for_service = waits_for_service
        # An earlier answer of the same call reached the service (read by ``parse`` when it sends the call again after a 410).
        self.earlier_delivered = earlier_delivered
        # What the record waits for once it is queued again (``user_errors.retry_reason`` reads it); None keeps the
        # generic retry text.
        self.queued_reason = queued_reason


MAX_PARSE_READ_TIMEOUT_SECONDS = 2400.0  # Docling's own PDF budget
PARSE_SHARE_OF_RECORD_BUDGET = 0.8


async def _stored_rows_part(record_name: str) -> tuple[str, bytes, str] | None:
    """The stored version's table rows this delivery offered, as a part of the parse request, so the parsing service keeps an
    unchanged row's text as indexing does. ``None`` when none were offered (not an update) or they are too large to send."""
    tables = await previous_row_texts()
    if not tables:
        return None
    raw = encode_stored_tables(tables)
    if raw is None:
        logger.warning("Parse of %s: the stored version's table rows are too large to send; its tables are described again", record_name)
        return None
    return ("stored_rows.json", raw, "application/json")


class ParsingClient(BaseServiceClient):
    """Async HTTP client for the Parsing Service (port 8092)."""

    def __init__(
        self,
        service_url: str | None = None,
        read_timeout: float | None = None,
        max_retries: int = 2,
        retry_delay: float = 2.0,
        backpressure_coordinator: "BackpressureCoordinator | None" = None,
        config_service: object | None = None,
    ) -> None:
        # The record this parse belongs to is cancelled at
        # RECORD_PROCESSING_TIMEOUT, so a read timeout past that (it was a
        # flat 40 minutes, matching Docling) could never fire: the record
        # timed out first and the parse became a cancellation, with the
        # parsing service still grinding on. Held under the record budget
        # with room for the retry and the stages after it.
        if read_timeout is None:
            read_timeout = min(
                MAX_PARSE_READ_TIMEOUT_SECONDS,
                messaging_env.record_processing_timeout * PARSE_SHARE_OF_RECORD_BUDGET,
            )
        super().__init__(
            service_url=service_url or os.getenv("PARSING_SERVICE_URL", "http://localhost:8092"),
            service_name="ParsingService",
            read_timeout=read_timeout,
            max_retries=max_retries,
            retry_delay=retry_delay,
            # With remote places the service's 429 sizes them; the coordinator would also narrow the index pools and
            # pause every read, which takes capacity from records that never call the service.
            backpressure_coordinator=(
                None if remote_parse_concurrency() is not None
                else backpressure_coordinator or get_default_backpressure_coordinator()
            ),
            config_service=config_service,
            service_scope=TokenScopes.DOCUMENT_PARSE,
            # One connection per parse the indexing side may have in flight; the default pool
            # of 10 would hold the rest back whatever PARSING_SERVICE_CONCURRENCY says.
            max_connections=max(10, remote_parse_concurrency() or 0),
        )
        # Docling-backed providers defer block construction to keep the Parsing
        # service stateless; this client completes that phase locally on demand.
        self._docling_processor: DoclingProcessor | None = None
        # A wait on the service's 429 shows on the record being parsed (a no-op where no record is bound).
        self.on_backpressure = self._on_service_backpressure

    def _extra_claims(self) -> dict[str, Any]:
        """The record's plan and identity, bound for this request (``paid_calls.issuer``): the trusted core's grant."""
        return current_grant_claims()

    def _token_ttl(self) -> timedelta | None:
        ttl = current_grant_ttl_s()
        return timedelta(seconds=ttl) if ttl is not None else None

    async def _post_with_grant(
        self, grant: dict[str, Any], record_budget: float, *args: Any, **kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """``_post_multipart`` with the record's grant claims bound, so the token minted below carries them."""
        with bound_grant_claims(grant, record_budget_s=record_budget):
            return await self._post_multipart(*args, **kwargs)

    def _on_service_backpressure(self, _wait: float) -> None:
        note_parsing_service_throttle()
        note_parsing_capacity_wait()

    def _get_docling_processor(self) -> DoclingProcessor:
        if self._docling_processor is None:
            from app.modules.parsers.pdf.docling_processor import (  # noqa: PLC0415
                DoclingProcessor,
            )
            self._docling_processor = DoclingProcessor(
                logger=logger, config=self._config_service
            )
        return self._docling_processor

    async def parse(
        self,
        file_content: bytes,
        record_name: str,
        mime_type: str = "",
        extension: str = "",
        org_id: str | None = None,
        provider: ParserProvider | None = None,
        skip_table_enrichment: bool = False,
        file_path: str | None = None,
        record_id: str | None = None,
        allow_remote_fetch: bool = True,  # noqa: FBT001, FBT002
        language: str | None = None,
        redact_secrets: bool = False,  # noqa: FBT001, FBT002
    ) -> ParseResult:
        """Parse *file_content* by calling the Parsing Service. A 410 (``RECORD_GONE``: the service saw the record's delete
        marker change) is never taken at its word: the record is read first (``orphan.DeliveryGuard.confirm_gone``). Gone:
        ``RecordGone``. Live: the parse is sent again with the markers just read, at most twice (the third request disables
        the service's stop). The read fails: ``RecordHandBack`` (the delivery is handed back; no drain, no immediate re-parse).
        """
        guard = current_guard()
        # Names this record's request for the service's memory guard, so a 429 and the retry of it are one request (and a
        # copy of the same file from another caller is not): the record's id, else a fresh one for this call.
        request_key = (guard.record_id if guard is not None else None) or uuid.uuid4().hex
        earlier_delivered = False
        while True:
            try:
                return await self._parse_once(
                    file_content, record_name, mime_type, extension, org_id, provider,
                    skip_table_enrichment=skip_table_enrichment, file_path=file_path, record_id=record_id,
                    allow_remote_fetch=allow_remote_fetch, language=language, redact_secrets=redact_secrets,
                    extra_fields={**(guard.request_fields() if guard is not None else {}), "request_key": request_key},
                    earlier_delivered=earlier_delivered,
                )
            except ParsingClientError as exc:
                if exc.code != ParseErrorCode.RECORD_GONE or guard is None:
                    raise
                earlier_delivered = earlier_delivered or exc.earlier_delivered
                backend = None
                if guard.backend_of is not None:
                    try:
                        backend = await guard.backend_of()
                    except Exception:
                        backend = None
                verdict = await guard.confirm_gone(backend)
                if verdict == "live":
                    continue
                if verdict == "gone":
                    raise RecordGone(guard.record_id, "the parsing service refused its parse") from exc
                raise RecordHandBack(
                    f"{guard.record_id}: the parsing service refused a deleted record and the record could not be read",
                    delay_s=15.0,
                ) from exc

    async def _parse_once(
        self,
        file_content: bytes,
        record_name: str,
        mime_type: str,
        extension: str,
        org_id: str | None,
        provider: ParserProvider | None,
        *,
        skip_table_enrichment: bool,
        file_path: str | None,
        allow_remote_fetch: bool = True,
        extra_fields: dict[str, str],
        record_id: str | None = None,
        earlier_delivered: bool = False,
        language: str | None = None,
        redact_secrets: bool = False,
    ) -> ParseResult:
        """One request to the Parsing Service.

        Returns a :class:`ParseResult` on success.
        Raises :class:`ParsingClientError` on expected failures, including
        ``PARSE_BACKPRESSURE`` when the service is saturated and its own
        backpressure attempt budget (see ``BaseServiceClient``) is exhausted
        — this is retryable, unlike the other error codes.
        Raises :class:`ServiceCallError` on connection / retry exhaustion.
        """
        extension = file_types.service_extension(mime_type, extension, record_name)

        form_data: dict[str, str] = {
            "record_name": record_name,
            "mime_type": mime_type,
            "extension": extension,
            "skip_table_enrichment": str(skip_table_enrichment).lower(),
        }
        if org_id is not None:
            form_data["org_id"] = org_id
        if provider is not None:
            form_data["provider"] = provider.value
        if file_path:
            form_data["file_path"] = file_path
        if language:
            form_data["language"] = language
        if record_id:
            form_data["record_id"] = record_id
        if not allow_remote_fetch:
            form_data["allow_remote_fetch"] = "false"
        if redact_secrets:
            form_data["redact_secrets"] = "true"
        form_data.update(extra_fields)
        # The record budget this call waits under: the service bounds its stage (and its late writes) by it.
        form_data["record_budget_s"] = str(messaging_env.record_processing_timeout_for(extension, mime_type))
        run = current_run()
        if run is not None and run.refresh:
            # A refreshPaidOutputs run bypasses the stored outputs in the parsing service too.
            form_data["refresh_paid_outputs"] = "true"
            # Names this refresh: the client's own retry of the request carries the same one.
            form_data["refresh_token"] = run.refresh_token

        record_budget = messaging_env.record_processing_timeout_for(extension, mime_type)
        identity = ambient_identity()
        grant = await grant_claims_for(
            self._config_service if hasattr(self._config_service, "get_config") else None,  # type: ignore[arg-type]
            org_id or (identity[0] if identity else None), identity[1] if identity else None,
            content_revision(file_content),
        )
        files = {"file": (record_name, file_content, mime_type or "application/octet-stream")}
        stored_rows = await _stored_rows_part(record_name)
        if stored_rows is not None:
            files[STORED_ROWS_PART] = stored_rows
        try:
            response = await self._post_with_grant(
                grant, record_budget,
                "/api/v1/parse",
                files=files,
                data=form_data,
                operation="parse",
                budget_seconds=record_budget,
                # The client-wide read timeout is sized from the generic
                # record budget and capped at MAX_PARSE_READ_TIMEOUT_SECONDS,
                # which is one Docling *batch* (PDF_PARSING_TIMEOUT_SECONDS),
                # not the sum of them. With USE_PARSING_SERVICE=true the whole
                # page-batch loop is a single /api/v1/parse response, so a
                # large filing hit that cap long before its own budget and no
                # wider retry budget could help it. Per record, per call.
                read_timeout=max(
                    self._timeout.read or 0.0,
                    record_budget * PARSE_SHARE_OF_RECORD_BUDGET,
                ),
                org_id=org_id,
                # A parse the service cut by stopping is sent again once, to a pod that is not stopping. Each send opens
                # its own connection (HTTP/1.1, which allows the header), so a re-send within the call is not pinned to
                # the pod that has just refused or is stopping.
                extra_headers={"Connection": "close"},
                resend_when_marked=DRAIN_MARK_HEADER,
            )
        except ServiceUnavailableError as exc:
            if earlier_delivered:
                exc.delivered = True  # an earlier answer of this call (before a 410 re-send) reached the service: not "nothing was sent"
            raise
        except ServiceBackpressureError as exc:
            if earlier_delivered:
                exc.delivered = True  # carried on the cause the classifier follows
            # The service stayed busy for longer than this call waits: the record is still waiting for a parsing slot.
            raise ParsingClientError(
                code=ParseErrorCode.PARSE_BACKPRESSURE,
                message=str(exc),
                details={"retry_after": exc.retry_after},
                queued_reason=WAITING_FOR_PARSING_CAPACITY,
                waits_for_service=exc.delivered is False and not earlier_delivered,
            ) from exc

        body = response.json()

        if not body.get("success"):
            error = body.get("error") or {}
            code_str = error.get("code", "PARSE_FAILED")
            try:
                code = ParseErrorCode(code_str)
            except ValueError:
                code = ParseErrorCode.PARSE_FAILED
            details = error.get("details") or {}
            if code == ParseErrorCode.PARSE_BACKPRESSURE and details.get("reason") == DOCLING_UNAVAILABLE_REASON:
                message = error.get("message", "Docling is not serving")
                if earlier_attempt_delivered(response):
                    # An earlier answer of this call (a 5xx) may have been Docling failing on the file: counted.
                    raise DoclingUnavailableError(message)
                # The service's Docling never received the file: wait for it, as the in-process path does.
                raise DoclingNotServing(message)
            rate_limited = details.get("rate_limited") is True
            if (
                code == ParseErrorCode.PARSE_BACKPRESSURE
                and (rate_limited or details.get("sent") is False)
                and not (earlier_delivered or earlier_attempt_delivered(response))
            ):
                # The model provider refused before any request left (its circuit is open), or is throttling and named a wait:
                # carried as the cause, so the record waits for it without an attempt (``provider_refusal_wait``,
                # ``provider_rate_limit_wait``), as in process. After an earlier 5xx of this call (which may have sent the
                # file's model calls) it stays counted, like Docling's answer.
                message = error.get("message", "The model provider could not serve")
                retry_after = details.get("retry_after")
                raise ParsingClientError(code=code, message=message, details=details) from (
                    RateLimited(message, provider="", retry_after=retry_after) if rate_limited
                    else LLMUnavailableError(message, sent=False, retry_after=retry_after)
                )
            if code == ParseErrorCode.PARSE_BACKPRESSURE and details.get("reason") == AI_SETTINGS_UNAVAILABLE_REASON:
                # The service deferred before it did any work (it could not read the workspace's AI settings): not the
                # record's doing, unless an earlier answer of this call (a 5xx) may have been the file failing it.
                raise ParsingClientError(
                    code=code,
                    message=error.get("message", "Parsing deferred"),
                    details=details,
                    waits_for_service=not earlier_delivered and not earlier_attempt_delivered(response),
                )
            if code == ParseErrorCode.PASSWORD_REQUIRED:
                # The typed error the legacy pipeline raises for the same file.
                raise PasswordProtectedError(
                    error.get("message", "The file is password-protected"),
                    details=details,
                )
            raise ParsingClientError(
                code=code,
                message=error.get("message", "Parsing failed"),
                details=details,
                earlier_delivered=earlier_attempt_delivered(response),
            )

        try:
            payload = _ParseSuccessPayload.model_validate(body)
        except ValidationError as exc:
            raise ParsingClientError(
                code=ParseErrorCode.PARSE_FAILED,
                message=f"Malformed response from parsing service: {exc}",
            ) from exc

        metadata = payload.metadata
        raw_document = payload.raw_document
        if raw_document is not None:
            # Docling-backed provider deferred block construction (incl. LLM table
            # enrichment) to keep the Parsing service stateless - finish it here.
            try:
                doc = await asyncio.to_thread(DoclingDocument.model_validate_json, raw_document)
            except ValidationError as exc:
                raise ParsingClientError(
                    code=ParseErrorCode.PARSE_FAILED,
                    message=f"Malformed raw_document from parsing service: {exc}",
                ) from exc
            block_container = mark_slides_of_deck(
                doc,
                await self._get_docling_processor().create_blocks(doc, skip_table_enrichment=skip_table_enrichment),
            )
            caption_map = metadata.get("caption_map")
            if isinstance(caption_map, dict) and caption_map:
                apply_caption_map(block_container, caption_map, logger)
            metadata = {**unread_pictures_metadata(doc, block_container), **metadata}
        else:
            block_container = BlocksContainer(**(payload.block_container or {}))

        try:
            provider_used = ParserProvider(payload.provider_used or ParserProvider.DEFAULT.value)
        except ValueError:
            provider_used = ParserProvider.DEFAULT

        return ParseResult(
            block_container=block_container,
            provider_used=provider_used,
            metadata=metadata,
        )

    async def list_providers(self) -> dict[str, list[str]]:
        """Return {format -> [provider_names]} from the service."""
        response = await self._get_json("/api/v1/parse/providers", operation="list_providers")
        if response.status_code != 200:
            raise ServiceCallError(
                f"ParsingService /providers returned {response.status_code}",
                status_code=response.status_code,
                service_name=self.service_name,
            )
        return response.json()
