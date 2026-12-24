"""``PaidCalls``: the one interface through which a parse makes a paid model call.

A parser asks for a *purpose* (a closed set, one per measured call site); it never names a model, a prompt or a cache
key. Two implementations exist behind it: ``InProcessPaidCalls`` (the code that was always in the parsing process) and
``RemotePaidCalls`` (HTTP to the trusted core's endpoint, ``paid_calls_main``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from app.exceptions.non_retryable import NonRetryableError

if TYPE_CHECKING:
    from app.modules.ocr.result import OcrResult
    from app.services.paid_calls.caps import Caps


class TablePurpose(enum.StrEnum):
    """Every table-related paid call site, one value each. A free-form prompt has no place here."""

    CSV_HEADER_DETECTION = "csv_header_detection"
    CSV_HEADER_GENERATION = "csv_header_generation"
    CSV_SUMMARY = "csv_summary"
    EXCEL_HEADER_DETECTION = "excel_header_detection"
    EXCEL_HEADER_GENERATION = "excel_header_generation"
    EXCEL_SUMMARY = "excel_summary"
    #: The three cached calls of ``utils/table_enrichment.py``, which the pdfplumber processor, the Docling converter and
    #: ``blocks`` reach through the library (the CSV and Excel parsers also use ``table_rows`` for their row batches).
    TABLE_FIRST = "table_first"
    TABLE_SUMMARY_HEADERS = "table_summary_headers"
    TABLE_ROWS = "table_rows"


class RunOutcome(enum.StrEnum):
    COMPLETED = "completed"
    ABANDONED = "abandoned"


class PathKind(enum.StrEnum):
    """Where a record's paid calls run. Decided once per record, at ``open_run`` (never switched mid-record)."""

    REMOTE = "remote"
    LEGACY = "legacy"


@dataclass(frozen=True)
class RunRef:
    """A record's paid run. ``token`` is the signed opaque id the endpoint issued (empty for a local run)."""

    org_id: str
    record_id: str
    content_rev: str
    path: PathKind
    token: str = ""
    jti: str = ""


@dataclass(frozen=True)
class PageRef:
    """One page's OCR call. ``attempt`` 0 is the first call; 1 is the one larger resend of a cut-off page. Halves of a
    page are separate images and use attempt 0. The token cap behind each attempt is core's choice."""

    page_number: int
    attempt: int = 0


@dataclass(frozen=True)
class VlmMarkdown:
    """Byte-for-byte what the VLM route produces for a page today."""

    page_number: int
    markdown: str
    #: The model's answer was cut off (it is never stored); ``markdown`` then holds the partial text.
    truncated: bool = False
    #: A larger resend is possible for this model (core knows its configuration, the parser does not).
    resend_possible: bool = False
    #: A request went to the model provider for this answer (a stored result is not one). The parser counts it as it
    #: counts its own sends: after a page that went out, a later provider refusal is no longer an uncounted wait.
    sent: bool = False


@dataclass(frozen=True)
class BoxedOcr:
    """A page read by a boxed engine (Azure Document Intelligence, a local vision model)."""

    page_number: int
    result: OcrResult


PageOcr = VlmMarkdown | BoxedOcr


class PaidCallsError(Exception):
    """Base of the interface's errors."""


class PaidCallFailed(PaidCallsError):
    """The paid call failed in core for a reason that is not the record's to retry as a whole (a generic model failure, or a
    table ceiling). Not a ``NonRetryableError``: the site's own handlers treat it as any failed call (a page is retried, a
    table gets plain text)."""


class TableCeilingReached(PaidCallFailed):
    """A table call refused at the record's table ceiling. The table gets plain text like any failed call, but this is not
    the model failing: it never makes "every table failed" an error of the record."""

    def __init__(self, scope: str) -> None:
        super().__init__(f"table ceiling: {scope}")
        self.scope = scope


class TableTooLarge(TableCeilingReached):
    """A table call whose variables exceed what core accepts for one call. Parsers sample without an overall bound (a
    few rows of very wide or very long cells), so this is a property of the table, not a fault of the record: the
    table gets plain text, as at the ceiling, and the record completes."""

    def __init__(self) -> None:
        super().__init__("variables_too_large")


class PaidCallsLeaves(PaidCallsError, NonRetryableError):
    """An error of the interface that must leave the code that made the call. That code is written to survive a failing
    model (a page is retried and given up, a table falls back to plain text); an error of the interface is not a failing
    model. Deriving from ``NonRetryableError`` makes every best-effort handler that already re-raises it let this through."""


class PaidCallsUnavailable(PaidCallsLeaves):
    """The endpoint could not serve and the record opened remote: transient, the record is requeued."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PaidCeilingExceeded(PaidCallsLeaves):
    """A server-side miss ceiling was passed: the record fails with this reason, never a retry loop."""

    def __init__(self, scope: str) -> None:
        super().__init__(f"paid_ceiling: {scope}")
        self.scope = scope


class PaidCallRefused(PaidCallsLeaves):
    """Core refused the call (no ``caps``, a stricter plan, a foreign run, an unknown purpose). Final."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@runtime_checkable
class PaidCalls(Protocol):
    """A record's paid work. ``plan`` is the decision plane (what core says this record may do)."""

    kind: Literal["in_process", "remote"]

    async def open_run(self, grant: GrantContext) -> RunRef: ...

    def plan(self) -> Caps: ...

    async def ocr_page(self, run: RunRef, image: bytes, media_type: str, page: PageRef) -> VlmMarkdown | BoxedOcr: ...

    async def ocr_pages(self, run: RunRef, pdf: bytes, page_numbers: list[int]) -> list[BoxedOcr]: ...

    async def table_model(self, run: RunRef) -> bool: ...

    async def table_purpose(self, run: RunRef, purpose: TablePurpose, variables: dict[str, Any]) -> Any: ...  # noqa: ANN401

    async def close_run(self, run: RunRef, outcome: RunOutcome) -> None: ...


@dataclass(frozen=True)
class GrantContext:
    """What ``open_run`` needs from the verified request. ``token`` is the grant as received (forwarded unchanged)."""

    token: str
    org_id: str
    record_id: str
    content_rev: str
    jti: str
    caps: Caps | None
    writer: str = "parse"
    refresh: bool = False
    stage_deadline_s: float | None = None
    reuse_prior_attempt: bool = False
    refresh_token: str | None = None
