"""Core abstractions for the parsing service.

IParser    -- protocol every parser implementation must satisfy
ParserProvider -- enum of parser backends (docling_service, ocr, native, …)
ParseResult    -- typed output carrying BlocksContainer + provenance metadata
ParseError     -- structured error surfaced by the parsing service
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import BlocksContainer


class ParserProvider(str, Enum):
    """Identifies which backend implementation performed the parse."""

    DEFAULT = "default"
    DOCLING = "docling"


class ParseResult(BaseModel):
    """Output of a successful parse operation.

    Exactly one of ``block_container`` or ``raw_document`` is populated:

    * ``block_container`` -- final blocks, already constructed by the provider
      (used by non-Docling providers, which build blocks directly).
    * ``raw_document`` -- serialized ``DoclingDocument`` JSON from a Docling-backed
      provider that only parsed the content; block construction (incl. LLM table
      enrichment) is deferred to the caller so Docling/Parsing stay stateless.
    """

    block_container: BlocksContainer | None = None
    raw_document: str | None = None
    provider_used: ParserProvider | None = None
    # Free-form parser-specific metadata (page_count, ocr_pages, was_fallback, …)
    metadata: dict[str, Any] = Field(default_factory=dict)
    model_config = {"arbitrary_types_allowed": True}

    @model_validator(mode="after")
    def _exactly_one_payload(self) -> "ParseResult":
        if (self.block_container is None) == (self.raw_document is None):
            raise ValueError(
                "Exactly one of block_container or raw_document must be set"
            )
        return self


@runtime_checkable
class IParser(Protocol):
    """Contract every parser provider implementation must satisfy.

    Implementations are *not* required to subclass anything — structural
    subtyping (duck-typing checked at runtime via isinstance) is enough.
    """

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        """Parse *content* into a :class:`ParseResult`.

        Args:
            content:     Raw file bytes (or JSON bytes for ``application/blocks``).
            record_name: Human-readable filename used for logging and Docling
                         document-name hints.
            config:      Optional caller-supplied overrides (e.g. ``skip_table_enrichment``).

        Returns:
            :class:`ParseResult` on success.

        Raises:
            :class:`ParseError` on unrecoverable failure.
            Any other exception on unexpected errors (caller treats these as
            ``PARSE_FAILED``).
        """
        ...  # pragma: no cover

    def supported_formats(self) -> list[str]:
        """Return the format keys (mime-type or extension) this parser handles."""
        ...  # pragma: no cover


# ``details.reason`` of a ``PARSE_BACKPRESSURE`` answer whose cause is that Docling never received the file.
DOCLING_UNAVAILABLE_REASON = "docling_unavailable"
# A 424 PARSE_BACKPRESSURE answered before any work: the parser could not read the workspace's AI settings.
AI_SETTINGS_UNAVAILABLE_REASON = "ai_settings_unavailable"

# The response header (value ``1``) with which the parsing service marks a 503 as its own stopping.
DRAIN_MARK_HEADER = "X-Parsing-Draining"

# The parse request's part carrying the stored version's table rows (``table_row_memory.encode_stored_tables``) on an update.
STORED_ROWS_PART = "stored_rows"


class ParseErrorCode(str, Enum):
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    PARSE_FAILED = "PARSE_FAILED"
    EMPTY_CONTENT = "EMPTY_CONTENT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    INVALID_INPUT = "INVALID_INPUT"
    NO_PROVIDER_PROVIDED = "NO_PROVIDER_PROVIDED"
    # The parsing service is saturated (admission gate timed out) and is
    # explicitly asking the caller to slow down — unlike every other code
    # here, this is retryable and must never be treated as a content
    # failure or count against a circuit breaker.
    PARSE_BACKPRESSURE = "PARSE_BACKPRESSURE"
    # The file is encrypted and needs a password to open. A fact about the
    # file: answered with a 422 and never retried.
    PASSWORD_REQUIRED = "PASSWORD_REQUIRED"
    # The record's delete marker changed while the service was parsing it (a stop, not a fact about the file): answered
    # with a 410. The caller confirms with the graph before it drains, and never retries it as a transient error.
    RECORD_GONE = "RECORD_GONE"
    # The service is stopping and could not finish this parse before it stops: answered with a 503 marked
    # ``X-Parsing-Draining: 1``. Not a fact about the file; the caller sends it again.
    PARSE_DRAINING = "PARSE_DRAINING"
    # The parsing pod has too little memory for this kind of file, whatever else it is doing: answered with a 422 that
    # carries ``details.user_reason``. A fact about the pod's sizing, not the file; the record fails once and is not re-sent.
    POD_MEMORY_TOO_SMALL = "POD_MEMORY_TOO_SMALL"


class ParseError(Exception):
    """Structured error raised by parser implementations."""

    def __init__(
        self,
        code: ParseErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "details": self.details,
        }


class UnsupportedFormatError(ParseError):
    """A file type PipesHub recognises but cannot index: it fails the same way
    on every attempt, so it is reported once and never retried."""

    # Raised in-process too (the legacy indexing path), where the message error
    # classifier retries exceptions it does not recognise; a 4xx status_code is
    # what it reads as "do not retry", matching the 422 the parsing route sends.
    status_code = 422

    def __init__(self, extension: str, message: str) -> None:
        super().__init__(ParseErrorCode.UNSUPPORTED_FORMAT, message, details={"extension": extension})


class UnreadableFileError(ParseError, NonRetryableError):
    """A file that is damaged or is not what its name says: it fails the same way on every attempt.

    A ``NonRetryableError`` so the message error classifier stops at it wherever it sits in the
    exception chain (it is usually raised while handling the library's own error, which the
    classifier would otherwise judge by). ``details["user_reason"]`` is the reason stored on the
    record, and the class pickles whole, so it survives the trip back from a parse worker.
    """

    status_code = 422

    def __init__(self, extension: str, user_reason: str) -> None:
        ParseError.__init__(
            self,
            ParseErrorCode.PARSE_FAILED,
            user_reason,
            details={"extension": extension, "user_reason": user_reason},
        )

    def __reduce__(self) -> tuple[type[UnreadableFileError], tuple[str, str]]:
        return (type(self), (self.details["extension"], self.message))


class NeverTextFileError(UnreadableFileError):
    """A file that is of its type but is not read: over the size limit, or a mail that cannot be parsed. Its bytes are never
    indexed as text instead: a mail's source is text and holds its encoded attachments."""


def damaged_file_reason(extension: str) -> str:
    """What to tell someone whose file could not be read because it is damaged or mislabelled."""
    ext = extension.lstrip(".").lower()
    return (
        f"This .{ext} file is damaged or isn't really a .{ext} file. Open it in the app that made "
        "it, save a fresh copy, and upload it again."
    )
