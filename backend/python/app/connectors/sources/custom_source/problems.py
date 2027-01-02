"""A source's problems: the rows that carry one, joined with the records that cannot be found in search.

Why an item cannot be found stays on the record alone. Both lists are in ledger id order (a record's key is its row's id), so one
id is the cursor for both. An answer holds ids and reasons, never a title or any content of a record.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app import edition_services
from app.config.constants.arangodb import UNSEARCHABLE_STATUSES, ProgressStatus
from app.connectors.sources.custom_source import contract, graph_writes, rules

if TYPE_CHECKING:
    from app.connectors.sources.custom_source.model import LedgerRow
    from app.services.graph_db.ingest_rows import IngestRows

ENTRY_MESSAGES: dict[str, str] = {
    "invalid_entry": "The entry is not valid.",
    "duplicate_id": "The same id is listed more than once in this request.",
    "version_out_of_range": "The version is out of range.",
    "item_deleted": "This was deleted. To bring it back, send it with restoreOf.",
    "stale_version": "A newer version is already stored.",
    "stale_access_version": "A newer access version is already stored.",
    "version_conflict": "This version is stored with other values. Send a higher version.",
    "access_conflict": "This access version is stored with other values. Send a higher one.",
    "base_version_mismatch": "The stored access version is not the one this change builds on.",
    "kind_conflict": "The kind cannot be changed.",
    "has_children": "It still has things in it.",
    "too_many_grants": "Too many grants. Nothing of this was applied: in a change call, send the removals on their own.",
    "too_many_items": "The source holds as many items as it may.",
    "groups_not_supported": "Groups are not supported.",
    "source_paused": (
        "The source is paused: only what takes access away is accepted. Take people off with \"remove\" alone in "
        "/access/changes, with baseVersion the current access version and a version higher than everything you hold "
        "back. After it is resumed, send the access as it is then, with a higher access version; do not send an old "
        "list again under a new number."
    ),
    "group_id_retired": (
        "This group was deleted and its id cannot be used again. Send it under a new id, and send the access that "
        "named it again with the new id. To take everybody out of a group that may come back, send it without members "
        "instead of deleting it."
    ),
    "org_grants_not_supported": "Organisation grants are not supported.",
    "access_required": "Send access with this entry.",
    "restore_incomplete": "Send the whole entry to restore it.",
    "nothing_to_remove": "There is nothing to remove.",
    "attribute_invalid": "An attribute does not fit the source's schema.",
    "content_ref_invalid": (
        "The content reference has expired or is not for this item. "
        "Upload the file again: ask /uploads, then push with the new contentRef."
    ),
    "content_missing": "Send content with a new item.",
    "upload_not_found": "Upload not found.",
    "size_mismatch": "The file does not have the size that was announced.",
    "type_not_allowed": "This file type is not allowed.",
    "file_too_large": "The file is too large.",
    "not_uploaded": "The file has not been uploaded.",
    "not_supported_yet": "This is not supported yet.",
    "text_too_large": "The text is too large to send inline. Upload it as a file.",
    "container_not_found": "The container is not stored. Send it first.",
    "parent_in_other_container": "The parent is in another container.",
    "parent_cycle": "The parent is below this entry.",
    "too_deep": "Too many levels.",
    "not_processed": "Not processed in time. Send it again.",
    "access_applying": "A change of access is still being applied. Send it again later.",
    "entity_deleting": "It is being deleted. Send it again later.",
    "too_many_uploads": "Too many unfinished uploads. Send it again later.",
}

PROBLEM_MESSAGES: dict[str, str] = {
    "indexing_failed": "The item could not be indexed.",
    "hash_mismatch": "The file received does not have the sha256 you sent. Upload it again.",
    "not_in_sync": "The last full sync did not include this, so nobody reads through it. Send it again to open it.",
    "not_removed": "The last full sync did not include this, and it is too large to remove at once. It is still here.",
    "unresolved": "Its access could not be applied in full.",
    "group_not_defined": "A group it names has not been sent, or was deleted: nobody reads it through that group.",
    "parent_not_defined": "Its parent has not been sent yet.",
    "repeated_large_list": "The same large list of people is sent many times. Use a group or a container.",
    "resend_needed": "Send this entry again, with its whole access.",
}


# For a record that holds no reason of its own.
_STATUS_REASONS: dict[str, str] = {
    ProgressStatus.FAILED.value: PROBLEM_MESSAGES["indexing_failed"],
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value: "PipesHub can't read this type of file.",
    ProgressStatus.EMPTY.value: "No text was found in this item, so it isn't searchable.",
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value: (
        "Reading this needs a model that reads images. Ask your admin to add one, then have someone who can read this "
        "item select Retry indexing."
    ),
    ProgressStatus.PASSWORD_PROTECTED.value: "This file is password-protected. Remove the password and send it again.",
}


def indexing_reason(record: dict) -> str | None:
    """Why the record is where indexing left it, as both ``/status`` and ``/problems`` say it."""
    status = record.get("indexingStatus")
    # Nothing gives a reason when it asks for a model: what the record holds is from an earlier run.
    stored = None if status == ProgressStatus.ENABLE_MULTIMODAL_MODELS.value else record.get("reason")
    return stored or (_STATUS_REASONS[status] if status in UNSEARCHABLE_STATUSES else None)


_CURSOR_CHARS = 1024  # a connector id and a ledger id, encoded


class ShownUnreadable(Exception):
    """The state a record is shown with could not be read: the caller is to ask again."""


async def shown_as(records: dict[str, dict], graph: object) -> None:
    """Puts the state a user is to see on records already read for one source. Only state and reason change."""
    shown = edition_services.custom_source_edition().shown_records
    if shown is None or not records:
        return
    pairs = [
        (record, {"id": i, "indexingStatus": record.get("indexingStatus"), "reason": record.get("reason")})
        for i, record in records.items()
    ]
    try:
        await shown([row for _, row in pairs], graph)
    except Exception as e:
        raise ShownUnreadable(type(e).__name__) from e
    for record, row in pairs:
        record["indexingStatus"], record["reason"] = row["indexingStatus"], row["reason"]


class BadQuery(ValueError):
    """A ``limit`` or ``cursor`` this source's list does not take; the text says which."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _iso(millis: int) -> str:
    return datetime.fromtimestamp(millis / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cursor(connector_id: str, after: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([connector_id, after]).encode()).decode()


def _after(cursor: str | None, connector_id: str) -> str | None:
    if cursor is None:
        return None
    # Bounded before it is decoded, and ``after`` reaches a database: ledger ids are short printable ASCII.
    if len(cursor) <= _CURSOR_CHARS:
        try:
            source, after = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        except (ValueError, TypeError, RecursionError):
            pass
        else:
            if source == connector_id and isinstance(after, str) and after.isascii() and after.isprintable():
                return after
    raise BadQuery("The cursor is not valid for this source.")


def _size(text: str | None) -> int:
    if text is None:
        return contract.LIMITS["pageSize"]
    # The length first: ``int`` raises on thousands of digits.
    short = len(text) <= len(str(contract.LIMITS["pageSize"])) and text.isascii() and text.isdigit()
    if short and 1 <= int(text) <= contract.LIMITS["pageSize"]:
        return int(text)
    raise BadQuery(f"limit is 1 to {contract.LIMITS['pageSize']}.")


def _code(row: LedgerRow, *, unsearchable: bool) -> str | None:
    if row.state not in ("live", "undefined"):
        return None
    if row.problem in PROBLEM_MESSAGES:
        return row.problem
    if row.access_state == "unresolved":
        return row.last_error if row.last_error in contract.ENTRY_CODES or row.last_error == rules.NOT_IN_SYNC else "unresolved"
    return "indexing_failed" if unsearchable and row.state == "live" else None


def _message(code: str) -> str:
    # An edition may add codes of its own.
    return PROBLEM_MESSAGES.get(code) or ENTRY_MESSAGES.get(code, "The entry was not saved as asked.")


async def resend_needed(graph: object, org_id: str, connector_id: str) -> int:
    """How many entries of the source wait to be sent again."""
    # imported here: only the routes that answer this load the row stores
    from app.services.graph_db.push_rows import push_rows_for

    return await push_rows_for(graph).count_ready(org_id, connector_id)


async def _ready(graph: object, org_id: str, connector_id: str, after: str | None, limit: int) -> list[str]:
    from app.services.graph_db.push_rows import push_rows_for

    found = await push_rows_for(graph).page_ready(org_id, connector_id, after or "", limit)
    return [entry_id for entry_id, _ in found]


async def page(
    graph: object, store: IngestRows, org_id: str, connector_id: str, cursor: str | None,
    size: str | None,
) -> dict:
    """One page, as both problem routes answer it. It may hold fewer than ``limit`` and still have more after it."""
    limit, after = _size(size), _after(cursor, connector_id)
    # One more than asked from each: the first ``limit`` ids of the two together are then complete.
    rows = {r.id: r for r in (await store.page_problems(org_id, connector_id, after, limit + 1)).rows}
    records = await graph_writes.unsearchable_records(graph, org_id, connector_id, after, limit + 1)
    if (more := edition_services.custom_source_edition().more_unsearchable) is not None:
        try:
            records |= await more(graph, org_id, connector_id, after or "", limit + 1)
        except Exception as e:
            raise ShownUnreadable(type(e).__name__) from e
    ready = set(await _ready(graph, org_id, connector_id, after, limit + 1))
    merged = sorted(rows.keys() | records.keys() | ready)
    ids = merged[:limit]
    if missing := [i for i in ids if i not in rows]:
        rows |= await graph_writes.rows_by_id(graph, store, org_id, connector_id, missing)
    await shown_as({i: records[i] for i in ids if i in records}, graph)
    found = []
    for i in ids:
        row = rows.get(i)
        if not row or (row.org_id, row.connector_id) != (org_id, connector_id):
            continue
        # What the source has to do comes first. It is not told whose address waited, or why.
        again = i in ready and row.state == "live"
        unsearchable = i in records and records[i].get("indexingStatus") in UNSEARCHABLE_STATUSES
        if code := "resend_needed" if again else _code(row, unsearchable=unsearchable):
            since = row.updated_at if again else row.problem_since or row.updated_at
            found.append({
                "entity": row.entity, "id": row.external_id, "code": code,
                "message": indexing_reason(records[i]) if code == "indexing_failed" else _message(code),
                "at": _iso(since or 0),
            })
    following = _cursor(connector_id, ids[-1]) if len(merged) > limit else None
    return {"problems": found, "nextCursor": following, "hasMore": following is not None}
