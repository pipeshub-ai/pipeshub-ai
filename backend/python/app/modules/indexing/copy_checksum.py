"""Whether a finished file may hand its stored copy to another file with the same checksum.

The answer is what the copy itself names: the record's checksum can be saved without a run (a sync), and the copy is what is shared. Every place that points a record at another record's copy asks here
(``tests/unit/modules/indexing/test_copy_checksum.py`` lists them)."""
from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    MimeTypes,
    ProgressStatus,
)
from app.exceptions.storage_exceptions import StoredRecordTooLargeError
from app.modules.indexing.connector_off_events import (
    revision_indexed,
    run_checksum,
)
from app.modules.indexing.page_limit import normalise_md5
from app.modules.indexing.record_diagnostics import (
    FAILED_AT,
    INDEXING_ATTEMPTS,
    REBUILD_CLAIM,
    is_number,
    is_open,
)
from app.services.graph_db.common.record_visibility import holds_replaced_text
from app.services.graph_db.conditions import EQ, IS_NULL, ONE_OF, Cond

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

#: The record whose run stores its content under an id that was there before the run: other records may hold it.
_in_place: ContextVar[str | None] = ContextVar("run_writes_in_place", default=None)


def begin_content_write(record_id: str, *, in_place: bool) -> None:
    _in_place.set(record_id if in_place else None)


async def copy_is_of(sink: object | None, org_id: str | None, virtual_record_id: str, md5: object) -> bool | None:
    """Whether the stored copy names ``md5``. None when it names no checksum, or can never be read (gone, or larger than a reader takes): not
    shown to be of this content, so it is not given to another record. Any other failed read raises. Without a store to ask there is
    nothing to compare: True, as before."""
    blob_storage = getattr(sink, "blob_storage", None)
    if blob_storage is None:
        return True
    # Imported here: the store imports this module.
    from app.modules.transformers.blob_storage import StorageDocumentNotFoundError

    try:
        stored = await blob_storage.get_record_from_storage(virtual_record_id, org_id, head_only=True)
    except (StoredRecordTooLargeError, StorageDocumentNotFoundError) as exc:
        logger.warning("The stored copy of %s cannot be read (%s); it is not shared", virtual_record_id, type(exc).__name__)
        return None
    named = stored.get("md5_hash") if isinstance(stored, dict) else None
    if named and named != md5:
        logger.info("The stored copy of %s is not of the content its record names now; it is not shared", virtual_record_id)
    return bool(md5) and named == md5 if named else None


#: Records whose checksum is taken of cleaned text, as ``EventProcessor._normalize_content_for_dedup`` decides it: the source's own is of the bytes.
_HASHED_AS_HTML = frozenset({"CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST", "COMMENT", "INLINE_COMMENT"})


def _checksum_may_be_of_cleaned_text(record: Mapping[str, Any]) -> bool:
    mime_type = str(record.get("mimeType") or "").lower()
    return (
        "html" in mime_type or "json" in mime_type or mime_type == MimeTypes.BLOCKS.value or record.get("recordType") in _HASHED_AS_HTML
        or str(record.get("recordName") or "").lower().endswith(".json")
    )


#: A rebuild sends a record with one of these and does not reset it: the status says that the stored copy may be of the content before, and
#: nothing else on the record does.
KEPT_BY_A_REBUILD = (
    ProgressStatus.PASSWORD_PROTECTED.value, ProgressStatus.AUTO_INDEX_OFF.value, ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
)


def _last_run_failed(record: Mapping[str, Any]) -> bool:
    """Whether the last run did not index the file. A rebuild resets FAILED, and the time of the failure stays; the other statuses here it
    does not reset. A run that began and has no end yet (the file waits for another one with the same content) counts too: a rebuild starts
    the count of attempts again only for a file whose last run ended; a restore starts it again for any file. A file with automatic indexing
    off is QUEUED while a rebuild sends it, and the rebuild's claim is what still says so."""
    failed, indexed, attempts = record.get(FAILED_AT), record.get("lastIndexTimestamp"), record.get(INDEXING_ATTEMPTS)
    return (
        record.get("indexingStatus") in (ProgressStatus.FAILED.value, *KEPT_BY_A_REBUILD)
        or record.get(REBUILD_CLAIM) is not None
        or (is_number(failed) and not (is_number(indexed) and indexed > failed))
        or (is_number(attempts) and attempts > 0 and is_open(record))
    )


async def may_finish_on(
    graph: IGraphDBProvider, virtual_record_id: str, record_id: str, stored: Mapping[str, Any], record: Mapping[str, Any],
) -> bool:
    """Whether a rebuild of the vectors may finish ``record`` on its stored copy: not when the copy is of other content.

    Where the two checksums cannot be compared (the copy names none, the source's is no md5, or one may be of cleaned text) the record's
    last run decides: after one that did not index the file, the copy is of the content before. An unchanged record is not parsed again
    only because its copy is old. When another holder of the copy has other content, the copy may be of that, and does not count.
    A record without a checksum was saved with content that no run has read yet, unless its revision is the one that was indexed."""
    if holds_replaced_text(record):
        return False
    named, held = normalise_md5(stored.get("md5_hash")), normalise_md5(record.get("md5Checksum"))
    if named and named == held:
        return True
    if named and held and not _checksum_may_be_of_cleaned_text(record):
        return False
    if not record.get("md5Checksum") and not revision_indexed({}, record):
        return False
    return not _last_run_failed(record) and await others_have_content(graph, virtual_record_id, record_id, record.get("md5Checksum"))


#: The statuses a rebuild leaves a record it sends in: it is sent first and marked QUEUED after, so both can be seen while it is handled.
SENT_BY_A_REBUILD = (ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value)


def compared_state(record: Mapping[str, Any]) -> dict[str, str | None]:
    """What the record had when it was compared with the stored copy."""
    return {field: record.get(field) for field in ("md5Checksum", "indexingStatus")}


def still_as_compared(compared: Mapping[str, str | None]) -> list[Cond]:
    """The conditions a write that finishes the record adds: a save since then can be of newer content."""
    return [
        Cond(field, IS_NULL) if value is None
        else Cond(field, ONE_OF, SENT_BY_A_REBUILD) if value in SENT_BY_A_REBUILD
        else Cond(field, EQ, value)
        for field, value in compared.items()
    ]


def changed_since(compared: Mapping[str, str | None], record: Mapping[str, Any]) -> bool:
    now = compared_state(record)
    return any(now[field] != value and not {now[field], value} <= {*SENT_BY_A_REBUILD} for field, value in compared.items())


async def others_have_content(graph: IGraphDBProvider, virtual_record_id: str, record_id: str, md5: str | None) -> bool:
    """Whether every other holder of the stored copy, trashed or not, has this checksum. One that names none counts as other content."""
    holders = await graph.get_nodes_by_filters(
        CollectionNames.RECORDS.value, {"virtualRecordId": virtual_record_id}, ["_key", "md5Checksum"], raise_on_error=True,
    )
    return all(holder["_key"] == record_id or (md5 and holder.get("md5Checksum") == md5) for holder in holders)


@contextlib.asynccontextmanager
async def holding_for_write(graph: IGraphDBProvider, org_id: str | None, virtual_record_id: str | None, record_id: str) -> AsyncIterator[None]:
    """Around the write of a run's content. Written in place, the content reaches every holder of the id, so the holders are read here
    once more: a parse lies between the choice of the id and this write. The guard is the one a record takes the id under, so none joins
    between this read and the write, and one that joins later sees what the new copy names. With a holder of other content the run is
    handed back, and its next delivery takes an id of its own."""
    if _in_place.get() != record_id or not virtual_record_id:
        yield
        return
    from app.modules.indexing.vrid_guard import guard_virtual_record
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    async with guard_virtual_record(f"store:{record_id}", org_id, virtual_record_id):
        if not await others_have_content(graph, virtual_record_id, record_id, run_checksum(record_id)):
            raise VirtualRecordBusy(f"another record with other content took the virtual record {virtual_record_id}")
        yield
