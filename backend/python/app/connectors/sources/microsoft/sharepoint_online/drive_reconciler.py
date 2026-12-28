"""Removes the stored records of a document library that a complete listing of it no longer has.

A delta enumeration that starts without a token lists every item the library holds and no deletions. It
happens after Graph refuses a delta token (410 resyncRequired), after a stored token is lost, and on a
connector's first run. Whatever was deleted in between is never reported, so it would stay searchable.

Only a listing that ran to the end without an error is an answer to "what is gone", and even then each
record is removed only once the source answers 404 for that very item: an item a listing leaves out is a
candidate, not a deletion. An unlisted record the source still has is noted kept for a full sync in progress,
unless the sync filters now exclude it.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.models.entities import Record

_PAGE = 500


class Unlisted(Enum):
    """What the source says of a stored item that a complete listing left out."""

    GONE = "gone"  # Graph answers 404: the record is removed
    KEPT = "kept"  # still there and in scope: noted kept for a full sync in progress
    UNREAD = "unread"  # no answer: noted kept too, and to be asked again
    OUT_OF_SCOPE = "out_of_scope"  # still there, but the sync filters exclude it: not noted kept


class DriveReconciler:
    def __init__(self, processor: "DataSourceEntitiesProcessor", connector_id: str, logger: Logger) -> None:
        self.processor = processor
        self.connector_id = connector_id
        self.logger = logger

    async def remove_unlisted(
        self, drive_id: str, listed_external_ids: set[str], probe: Callable[[str], Awaitable[Unlisted]],
        *, keep: bool = True, on_failure: Callable[[Record, Exception], None] | None = None,
    ) -> int:
        """Deletes the library's records that the complete listing did not contain and that ``probe``
        (given the record's external id) confirms the source no longer has. Returns how many it did not answer for.

        ``keep``: False in the full sync after which the licence's access limit goes. The access of an item it did not list
        is from before the limit, so none is noted kept, and each counts as not answered for until it is listed again.
        ``on_failure``: a record that could not be deleted is handed to it, and the rest are still looked at."""
        removed = unread = 0
        after_key = None
        while True:
            page = await self.processor.get_records_in_record_group(
                self.connector_id, drive_id, _PAGE, after_key=after_key
            )
            # Pages are keyed on the last record id, so deleting from this page does not shift the next one.
            for record in page:
                if record.external_record_id in listed_external_ids:
                    continue
                verdict = await probe(record.external_record_id)
                if verdict is Unlisted.GONE:
                    try:
                        await self.processor.on_record_deleted(record_id=record.id)
                    except Exception as e:
                        if on_failure is None:
                            raise
                        on_failure(record, e)
                        continue
                    removed += 1
                elif verdict is not Unlisted.OUT_OF_SCOPE:
                    if keep:
                        self.processor.note_kept_records(self.connector_id, [record.id])
                    unread += verdict is Unlisted.UNREAD or not keep
            if len(page) < _PAGE:
                break
            after_key = page[-1].id
        if removed:
            self.logger.info(
                f"Removed {removed} record(s) of library {drive_id} that its complete listing no longer has"
            )
        return unread
