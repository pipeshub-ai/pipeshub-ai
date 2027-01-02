"""What to say about a record that exists but whose content is not indexed.

Search only finds embedded content, so a record whose ``indexingStatus`` is
anything but ``COMPLETED`` is invisible to it, and reading it by id has nothing
to return. Said badly, both read as "this does not exist", and a model that
hears that names a neighbouring record or reports that the work was never done.

Every caller here has already passed the same permission check that guards an
indexed record. Nothing in this module reads a store, so it cannot reveal a
record the caller may not see.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Final

from app.config.constants.arangodb import ProgressStatus
from app.models.entities import shown_web_url
from app.models.source_dates import RecordDates

# The typed answer of a knowledge read whose records exist, may be read, and are still being indexed (KN-09).
INDEX_NOT_READY: Final = "index_not_ready"

# Statuses whose record should become readable without anyone acting on it.
_PENDING = frozenset({
    ProgressStatus.NOT_STARTED.value,
    ProgressStatus.QUEUED.value,
    ProgressStatus.IN_PROGRESS.value,
})

# Statuses whose content a read parses on request (``ParseNow``, ``app/modules/pipeline/parse_now.py``, uses this set).
READABLE_ON_REQUEST = frozenset({
    *_PENDING,
    ProgressStatus.AUTO_INDEX_OFF.value,
    ProgressStatus.FAILED.value,
})

# What a read by id says of a record that never has text of its own, by the kind it is described as. Its fields are
# the whole record, so the read gave everything there is: it is neither missing nor waiting for indexing.
FIELDS_ONLY: Final = "FIELDS_ONLY"
# The same record when its own fields could not be loaded: what is shown of it is not the whole record.
FIELDS_NOT_LOADED: Final = "FIELDS_NOT_LOADED"
_NO_OWN_CONTENT = {
    "FOLDER": "it is a folder, so it has no text of its own; list what is in it to find what it holds",
    FIELDS_ONLY: "it is a release or iteration (a version, milestone, sprint or cycle), which has fields and no text",
}

_WHY = {
    ProgressStatus.AUTO_INDEX_OFF.value:
        "automatic indexing is off for it, so it stays unindexed until someone indexes it",
    "FOLDER": "it is a folder, with no readable content of its own",
    "CHAT_CONTENT":
        "it was attached to or made in a chat and is read from that chat; it is never indexed, "
        "so asking again will not change this",
    ProgressStatus.PAUSED.value: "indexing of its source is paused",
    ProgressStatus.FAILED.value: "indexing it failed",
    ProgressStatus.PASSWORD_PROTECTED.value:
        "it is password-protected, so its text cannot be read",
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value: "its file type cannot be indexed",
    ProgressStatus.EMPTY.value: "it had no text to index",
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value:
        "indexing it needs a multimodal model, and none is enabled",
}


def is_not_indexed(status: str | None) -> bool:
    """True for a known status other than ``COMPLETED``; unknown says nothing."""
    return bool(status) and status != ProgressStatus.COMPLETED.value


def is_index_pending(status: str | None) -> bool:
    """True while indexing will make the record readable without anyone acting on it."""
    return status in _PENDING


def is_readable_on_request(status: str | None) -> bool:
    """True when reading the record by id parses its content now, though it is not indexed."""
    return status in READABLE_ON_REQUEST


def index_not_ready_line(name: str | None) -> str:
    """The plain line for a readable record that is still being indexed (KN-09)."""
    return (
        f"{name or 'This record'} is still being indexed, so its contents cannot be searched yet; "
        "try again in a few minutes."
    )


def _since(seconds: int | None) -> str:
    if seconds is None:
        return ""
    return f"; asked for {seconds // 60} min ago" if seconds >= 60 else f"; asked for {seconds} s ago"


def _preparing_note(status: str, preparing: str, waited: int | None) -> str:
    """What a read that found the record's content still being prepared tells the model: the preparation keeps
    running, a later read joins it, and how to answer if it is not ready by the end of the turn."""
    if preparing == "deferred":
        return (
            f"Content not prepared yet: this record exists, and its content is not indexed yet (status: {status}); "
            "this call could only prepare a few records at once. This is not an error: read it again by its ID in a "
            "call of its own."
        )
    return "\n".join([
        f"Content being prepared: this record exists, and its content is being prepared for reading "
        f"(status: {status}{_since(waited)}). This is not an error: the preparation keeps running after this call, "
        "and a large file or a busy queue can take several minutes.",
        "Read it again by its ID a little later, after any other work; that read waits for the same preparation "
        "and does not start another. Try at most twice more before answering.",
        "If it is still not ready, answer from what you have: name this record with its link, say its content is "
        "still being prepared and that asking again once it is ready may include it. Do not guess its content.",
    ])


def not_indexed_note(
    status: str | None, *, preparing: str | None = None, name: str | None = None, listing: bool = False,
    waited: int | None = None,
) -> str:
    """One paragraph telling the model the record exists but cannot be read; a pending one leads with the plain
    line the person can be told (KN-09).

    ``preparing`` is set when the record is being parsed for this read: ``waiting``
    (not ready in time) or ``deferred`` (not started: the call asked for too many).
    ``waited`` is how many seconds ago that parse was asked for.
    Both are keyword-only: each is an optional string, and a name taken for a
    ``preparing`` state would drop the line silently.

    ``listing`` is set where the record is only found or listed (search, lookup, navigate), not read. There a
    record whose content a read parses on request is described as readable: told "cannot be read", the model
    answered from the name or from memory instead of reading it."""
    shown = status or "unknown"
    if listing and preparing is None and shown in READABLE_ON_REQUEST:
        why = _WHY.get(shown) if shown not in _PENDING else None
        return "\n".join([
            # KN-09: the plain line the person can be told still leads; search cannot see it yet.
            *([index_not_ready_line(name)] if shown in _PENDING else []),
            f"Not indexed: this record exists, but its content is not indexed yet (status: {shown})"
            + (f"; {why}." if why else "."),
            "Search cannot find its text, but its content can be read now: read this record by its "
            "ID (knowledgegraph__fetch_record, or pipeshub_get_record_content over MCP) before "
            "answering from it. The first read prepares the content: usually within a minute, though a large file "
            "or a busy queue can take several. If that read returns no content, use its name, link and dates.",
        ])
    if preparing in ("waiting", "deferred"):
        return _preparing_note(shown, preparing, waited)
    if not listing and shown == FIELDS_NOT_LOADED:
        return (
            "This record exists. It is a release or iteration (a version, milestone, sprint or cycle), but its own fields, "
            "such as its status and its start and target dates, could not be loaded just now. Do not say that one is not "
            "set: read this record again by its ID, and if that does not help, say it could not be read."
        )
    if not listing and shown in _NO_OWN_CONTENT:
        return (
            f"This record exists and was read: {_NO_OWN_CONTENT[shown]}. The fields above are all it holds: answer "
            "from them, and say so when one that was asked for is not there."
        )
    why = "it is waiting to be indexed, so asking again shortly may work" if shown in _PENDING else _WHY.get(shown)
    lines = [
        *([index_not_ready_line(name)] if shown in _PENDING else []),
        f"Not indexed: this record exists, but its content is not indexed yet (status: {shown})"
        + (f"; {why}." if why else "."),
        "Search cannot find its text and its content cannot be read, so a search that misses it "
        "does not mean it does not exist. Use its name, link and dates, and say its content "
        "could not be read.",
    ]
    return "\n".join(lines)


def _date(epoch_ms: Any) -> str | None:  # noqa: ANN401
    if not isinstance(epoch_ms, (int, float)) or isinstance(epoch_ms, bool) or epoch_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, OverflowError, OSError):
        return None


def record_metadata_lines(doc: dict[str, Any], frontend_url: str | None = None) -> list[str]:
    """Identity lines for a raw records-collection document.

    The fallback for when the typed record (``Record.to_llm_context()``)
    cannot be loaded: a record whose type has no type collection, or a graph
    read that failed.
    """
    record_id = doc.get('_key') or doc.get('id') or ''
    lines = [f"Record ID: {record_id}"]
    pairs = [
        ("Name", doc.get("recordName")),
        ("Connector", doc.get("connectorName")),
        ("Type", doc.get("recordType")),
        ("External ID", doc.get("externalRecordId")),
    ]
    lines.extend(f"{label}: {value}" for label, value in pairs if value)
    dates = RecordDates.from_graph(doc)
    if dates.origin is None:
        date_pairs = [
            ("Created At", _date(doc.get("sourceCreatedAtTimestamp") or doc.get("createdAtTimestamp"))),
            ("Last Updated At", _date(doc.get("sourceLastModifiedTimestamp") or doc.get("updatedAtTimestamp"))),
        ]
        lines.extend(f"{label}: {value}" for label, value in date_pairs if value)
    else:
        lines.extend(dates.header_lines(lambda ms: _date(ms) or "N/A"))
    web_url = shown_web_url(
        doc.get("webUrl"), doc.get("hideWeburl"), doc.get("connectorName"), record_id or None, frontend_url,
        connector_id=doc.get("connectorId"),
    ) if doc.get("webUrl") else None
    if web_url:
        lines.append(f"Web URL: {web_url}")
    return lines
