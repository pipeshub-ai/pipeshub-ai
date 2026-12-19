"""Where a record's source timestamps come from, and how the model is told.

A connector's record carries the source system's own created and modified
times. A knowledge-base upload carries what the upload gave it: the file's
last-modified time when the uploader sent one, otherwise the upload time.
Neither is a date the document states, so the model is not shown either as
the document's creation date. With CONTENT_DOCUMENT_DATES on, a date the
upload's content states replaces them (app.modules.indexing.content_dates).
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors, OriginTypes
from app.utils.time_conversion import format_day_for_llm

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class SourceTimestampOrigin(str, Enum):
    UPLOAD = "upload"
    FILE = "file"
    CONTENT = "content"


SOURCE_TIMESTAMP_ORIGIN_FIELD = "sourceTimestampOrigin"
# What the upload had set, kept when the content's dates replace it.
UPLOAD_SOURCE_CREATED_FIELD = "uploadSourceCreatedAtTimestamp"
UPLOAD_SOURCE_MODIFIED_FIELD = "uploadSourceLastModifiedTimestamp"
UPLOAD_SOURCE_ORIGIN_FIELD = "uploadSourceTimestampOrigin"

CONTENT_DOCUMENT_DATES_ENV_VAR = "CONTENT_DOCUMENT_DATES"
# A time_range flag: leave out an upload dated only by its upload instead of
# bounding it by that upload (upload_times_undated). A timeline places records
# by date, so its period and span searches set it.
DATED_ONLY_TIME_RANGE_KEY = "dated_only"

# The source's own time for the content version a record holds, stored with the externalRevisionId it was read for. A time
# counts only while that revision is the record's current one: a time read for older content is never served or used.
SOURCE_VERSION_TIME_FIELD = "sourceVersionTimestamp"
SOURCE_VERSION_REVISION_FIELD = "sourceVersionRevisionId"
# Present while a read of the version time is owed for the current revision; its value orders the reads (newest first).
SOURCE_VERSION_PENDING_FIELD = "sourceVersionPendingAt"
SOURCE_VERSION_FIELDS = (SOURCE_VERSION_TIME_FIELD, SOURCE_VERSION_REVISION_FIELD, SOURCE_VERSION_PENDING_FIELD)
# A day an uploader stated for a knowledge-base file, stored like every time as epoch ms: 00:00 UTC of that day (date-only).
# The API answers it as YYYY-MM-DD (``statedDocumentDate``), formatted in UTC, so a client west of UTC does not see the day
# before. How it was stated: "user" for a person's session or personal token, "app" for an app or service token. Who stated it
# (a user id) is kept but never answered to readers. Never a version time.
STATED_DOCUMENT_TIMESTAMP_FIELD = "statedDocumentTimestamp"
STATED_DOCUMENT_DATE_BY_FIELD = "statedDocumentDateBy"
STATED_DOCUMENT_DATE_VIA_FIELD = "statedDocumentDateVia"
STATED_DOCUMENT_DATE_FIELDS = (STATED_DOCUMENT_TIMESTAMP_FIELD, STATED_DOCUMENT_DATE_BY_FIELD, STATED_DOCUMENT_DATE_VIA_FIELD)
DAY_MS = 86_400_000
# Every stored date-only field (epoch ms at 00:00 UTC of its day). The API and UI edge format each in UTC, under its name with
# "Timestamp" replaced by "Date" (``date_only_api_name``). Node twin: enterprise_search/utils/date-only-fields.ts.
DATE_ONLY_FIELDS = frozenset({STATED_DOCUMENT_TIMESTAMP_FIELD})

# A source time later than this past now is garbage, read again rather than kept.
VERSION_TIME_MAX_AHEAD_MS = 86_400_000
# A source time below this (1973-03-03) is taken for seconds sent as ms, and read again rather than kept.
VERSION_TIME_MIN_MS = 10**11
# The days a stated date may name, as stored: 1900-01-01 through 9999-12-31 (00:00 UTC).
STATED_DAY_MIN_MS = -2_208_988_800_000
STATED_DAY_MAX_MS = 253_402_214_400_000

# Node stamps a file sent without a last-modified time while it receives the
# upload, a moment before it stamps the record's createdAtTimestamp.
UPLOAD_CLOCK_WINDOW_MS = 120_000


def _enum_value(value: object) -> object:
    return getattr(value, "value", value)


def epoch_ms(value: object) -> int | None:
    """A stored timestamp, or None for a missing, zero or non-numeric one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def _whole_ms(value: object) -> int | None:
    """An integer, or a float with no fraction (a store may hand one back); None for anything else (bool, NaN, text)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def version_time(value: object, *, now_ms: int | None = None) -> int | None:
    """The one check every source version time passes, sent or stored: epoch ms, or None when it is no plausible one (not
    a whole number, before VERSION_TIME_MIN_MS, so likely seconds, or more than a day ahead). None means "read again
    later", never "the source has none"."""
    ms = _whole_ms(value)
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    if ms is None or ms < VERSION_TIME_MIN_MS or ms > now + VERSION_TIME_MAX_AHEAD_MS:
        return None
    return ms


class VersionTimeState(str, Enum):
    """What a record says about its source version time: a time, none for this revision (the source keeps none),
    or pending (a read is owed: no revision bound, another revision bound, or a marker set)."""

    TIME = "time"
    NONE = "none"
    PENDING = "pending"


def version_time_state(doc: Mapping[str, Any]) -> VersionTimeState:
    """The state of a records-collection document (camelCase). An empty or missing revision never matches."""
    if doc.get(SOURCE_VERSION_PENDING_FIELD) is not None:
        return VersionTimeState.PENDING
    bound, current = doc.get(SOURCE_VERSION_REVISION_FIELD), doc.get("externalRevisionId")
    if not (isinstance(bound, str) and bound and bound == current):
        return VersionTimeState.PENDING
    stored = doc.get(SOURCE_VERSION_TIME_FIELD)
    if stored is None:
        return VersionTimeState.NONE
    return VersionTimeState.TIME if version_time(stored) is not None else VersionTimeState.PENDING


def served_version_time(doc: Mapping[str, Any]) -> int | None:
    """The version time a reader may show: the stored one in state time, else None."""
    if version_time_state(doc) is not VersionTimeState.TIME:
        return None
    return version_time(doc.get(SOURCE_VERSION_TIME_FIELD))


def stated_day_ms(value: object) -> int | None:
    """A stored date-only value: epoch ms at 00:00 UTC of a day from 1900-01-01 on (before 1970 is negative, 1970-01-01
    is 0), or None for anything else (text, a fraction, NaN, a time within a day). Node twin: ``isoDay``."""
    ms = _whole_ms(value)
    if ms is None or ms % DAY_MS or not STATED_DAY_MIN_MS <= ms <= STATED_DAY_MAX_MS:
        return None
    return ms


def iso_day(ms: int) -> str:
    """The day of a date-only value as YYYY-MM-DD, read in UTC whatever the process's time zone."""
    return datetime.fromtimestamp(ms / 1000, tz=UTC).date().isoformat()


def date_only_ms(day: object) -> int | None:
    """A YYYY-MM-DD day (an API body) as the epoch ms stored for it, 00:00 UTC; None when it is no calendar day."""
    if not isinstance(day, str) or len(day) != 10:
        return None
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        return None
    return int(datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC).timestamp() * 1000)


def date_only_api_name(field: str) -> str:
    return field.removesuffix("Timestamp") + "Date"


def is_kb_upload(connector_name: object, origin: object) -> bool:
    return (
        _enum_value(connector_name) == Connectors.KNOWLEDGE_BASE.value
        and _enum_value(origin) == OriginTypes.UPLOAD.value
    )


def upload_origin(source_ms: object, uploaded_ms: object) -> SourceTimestampOrigin:
    """Whether a timestamp an upload set is the upload time or the file's own.

    Unknown counts as the upload time: it is then shown as one, never as a
    date of the document.
    """
    source, uploaded = epoch_ms(source_ms), epoch_ms(uploaded_ms)
    if source is None or uploaded is None or abs(uploaded - source) <= UPLOAD_CLOCK_WINDOW_MS:
        return SourceTimestampOrigin.UPLOAD
    return SourceTimestampOrigin.FILE


def parse_origin(value: object) -> SourceTimestampOrigin | None:
    try:
        return SourceTimestampOrigin(_enum_value(value))
    except ValueError:
        return None


def _inferred_origin(created: int | None, modified: int | None, uploaded: int | None) -> SourceTimestampOrigin:
    """The origin of an upload stored before it was kept, told apart by clock.

    It describes the latest version's time, the one a header shows, as a stored
    origin does. Only the first version's upload time is on record
    (createdAtTimestamp); a later version's time is a file's only if it is older
    than that, since updatedAtTimestamp also moves on a rename.
    """
    if modified is None or modified == created:
        return upload_origin(created, uploaded)
    if uploaded is not None and modified < uploaded - UPLOAD_CLOCK_WINDOW_MS:
        return SourceTimestampOrigin.FILE
    return SourceTimestampOrigin.UPLOAD


def content_dates_replace() -> frozenset[SourceTimestampOrigin]:
    """The upload-set timestamps a date the content states replaces.

    ``CONTENT_DOCUMENT_DATES``: unset or anything else is off; ``true`` replaces
    only the upload time standing in for a date; ``all`` also replaces the file
    last-modified time the uploader sent.
    """
    raw = os.getenv(CONTENT_DOCUMENT_DATES_ENV_VAR, "").strip().lower()
    if raw == "all":
        return frozenset({SourceTimestampOrigin.UPLOAD, SourceTimestampOrigin.FILE})
    if raw == "true":
        return frozenset({SourceTimestampOrigin.UPLOAD})
    return frozenset()


def upload_times_undated() -> bool:
    """Whether a record dated only by its upload counts as undated: bounded only
    by its upload in date filters (written then or earlier) and put last in
    newest-first listings. On with content dates."""
    return bool(content_dates_replace())


@dataclass(frozen=True)
class RecordDates:
    """A record's two source timestamps and what they are.

    ``origin`` is None for a connector's record: the source system's own dates.
    """

    origin: SourceTimestampOrigin | None
    created_ms: int | None
    modified_ms: int | None
    uploaded_ms: int | None = None
    # No stored origin and no upload time to tell the source times by: they are
    # the upload's, but whether the upload's time or the file's is unknown.
    upload_time_unknown: bool = False
    # The source's time for the version held, only when valid for the current revision (``served_version_time``).
    version_ms: int | None = None
    # A knowledge-base day an uploader stated: epoch ms at 00:00 UTC (``STATED_DOCUMENT_TIMESTAMP_FIELD``).
    stated_document_at: int | None = None

    @classmethod
    def resolve(
        cls,
        *,
        connector_name: object,
        origin: object,
        stored_origin: object,
        created_ms: object,
        modified_ms: object,
        uploaded_ms: object,
        version_ms: object = None,
        stated_document_at: object = None,
    ) -> RecordDates:
        created, modified = epoch_ms(created_ms), epoch_ms(modified_ms)
        stated = {"version_ms": epoch_ms(version_ms), "stated_document_at": stated_day_ms(stated_document_at)}
        if not is_kb_upload(connector_name, origin):
            return cls(None, created, modified, **stated)
        uploaded = epoch_ms(uploaded_ms)
        stored = parse_origin(stored_origin)
        if stored is not None:
            return cls(stored, created, modified, uploaded, **stated)
        return cls(
            _inferred_origin(created, modified, uploaded), created, modified, uploaded,
            upload_time_unknown=uploaded is None, **stated,
        )

    @classmethod
    def from_graph(cls, doc: Mapping[str, Any]) -> RecordDates:
        """From a records-collection document (camelCase fields)."""
        return cls.resolve(
            connector_name=doc.get("connectorName"),
            origin=doc.get("origin"),
            stored_origin=doc.get(SOURCE_TIMESTAMP_ORIGIN_FIELD),
            created_ms=doc.get("sourceCreatedAtTimestamp"),
            modified_ms=doc.get("sourceLastModifiedTimestamp"),
            uploaded_ms=doc.get("createdAtTimestamp"),
            version_ms=served_version_time(doc),
            stated_document_at=doc.get(STATED_DOCUMENT_TIMESTAMP_FIELD),
        )

    @property
    def upload_time(self) -> int | None:
        """When the version shown was uploaded, as near as the record says."""
        if self.origin is not SourceTimestampOrigin.UPLOAD:
            return self.uploaded_ms
        if self.upload_time_unknown:
            return None
        # A new version sent without a file time keeps its own upload time there.
        later = self.modified_ms if self.modified_ms and self.modified_ms != self.created_ms else None
        return later or self.uploaded_ms or self.created_ms

    def header_lines(self, full: Callable[[int | None], str]) -> list[str]:
        """The date lines of a record header; ``full`` renders a timestamp."""
        if self.origin is None:
            return [f"Created At: {full(self.created_ms)}", f"Last Updated At: {full(self.modified_ms)}", *self._stated_lines(full)]
        lines: list[str] = []
        if self.origin is SourceTimestampOrigin.CONTENT and self.created_ms:
            # Stored at midnight UTC of the day the document states.
            created = format_day_for_llm(self.created_ms, calendar_date=True)
            lines.append(f"Document Date: {created} (stated in the document)")
            modified = format_day_for_llm(self.modified_ms, calendar_date=True) if self.modified_ms else created
            if modified != created:
                lines.append(f"Last Updated: {modified} (stated in the document)")
        elif self.origin is SourceTimestampOrigin.FILE and (self.modified_ms or self.created_ms):
            lines.append(
                f"File Last Modified: {full(self.modified_ms or self.created_ms)} "
                "(the uploaded file's timestamp, not a document date)"
            )
        if self.upload_time:
            lines.append(f"Uploaded At: {full(self.upload_time)} (upload time, not a document date)")
        return lines + self._stated_lines(full)

    def _stated_lines(self, full: Callable[[int | None], str]) -> list[str]:
        lines: list[str] = []
        if self.version_ms:
            lines.append(f"Version Date: {full(self.version_ms)} (when the source saved this version)")
        if self.stated_document_at is not None:  # 0 is 1970-01-01, a day like any other
            lines.append(f"Document Date: {iso_day(self.stated_document_at)} (stated by the uploader)")
        return lines

    def listing_date(self, fallback_ms: object = None) -> tuple[str, int] | None:
        """The key and date a one-line listing shows: ``("modified", ms)`` for a
        connector's record, ``fallback_ms`` when it has no source date."""
        if self.origin is None:
            modified = self.modified_ms or epoch_ms(fallback_ms)
            return ("modified", modified) if modified else None
        if self.origin is SourceTimestampOrigin.CONTENT and self.created_ms:
            return "dated", self.created_ms
        file_ms = self.modified_ms or self.created_ms
        if self.origin is SourceTimestampOrigin.FILE and file_ms:
            return "fileModified", file_ms
        return ("uploaded", self.upload_time) if self.upload_time else None
