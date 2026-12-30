"""Record ids of Slack conversational bursts, shared by the Slack Workspace and Slack
Individual connectors, and the removal of the records a regroup leaves behind.

Messages a few minutes apart are stored as one burst record. Which messages share a
burst depends on what one read sees: a re-read with a newer message, another page
boundary or a thread read in full groups the same messages differently. A burst is
named after its first message, so one that only gained or lost later messages keeps its
id and its save replaces the stored copy. A record a regroup leaves behind is one an
earlier read named after a message that is now inside another record; after a save,
those names are looked up and the records found are deleted.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.data_processor.record_people import MAX_LINKED_PEOPLE
from app.models.entities import MessageRecord, RecordType

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

    from app.models.entities import Record


def joins_burst(writers: set[str], msg: dict[str, Any]) -> bool:
    """Whether ``msg`` may join the burst whose writers are ``writers``, noting its writer when it does.

    A record links at most ``MAX_LINKED_PEOPLE`` people: a burst with more writers would leave some with no author edge,
    and nothing stored would tell that record from one whose writers are all linked. A new writer past that starts a
    new burst instead."""
    uid = msg.get("user")
    if uid and uid not in writers:
        if len(writers) >= MAX_LINKED_PEOPLE:
            return False
        writers.add(uid)
    return True


def channel_burst_id(channel_id: str, first_ts: str) -> str:
    return f"burst_{channel_id}_{first_ts}"


def thread_burst_id(channel_id: str, thread_ts: str, first_ts: str) -> str:
    return f"thread_burst_{channel_id}_{thread_ts}_{first_ts}"


def thread_group_id(channel_id: str, thread_ts: str) -> str:
    """The external group id of a thread's records."""
    return f"thread_{channel_id}_{thread_ts}"


def channel_record_ids(channel_id: str, ts: str) -> tuple[str, str]:
    """The ids a channel record starting at this message is stored under: a single, a burst."""
    return ts, channel_burst_id(channel_id, ts)


def thread_record_ids(channel_id: str, thread_ts: str, ts: str) -> tuple[str]:
    """The id a thread record starting at this message is stored under: every one is a burst."""
    return (thread_burst_id(channel_id, thread_ts, ts),)


def bursts_to_write(bursts: list[Any], *, replies_complete: bool | None) -> list[Any]:
    """The bursts a read of a thread's replies (all of them, or those after the sync point)
    can write. A read that stopped part way may have cut its last burst short; written, it
    would replace the stored burst of the same first reply, which an earlier read may have
    stored longer, and drop the replies not read. It waits for a read that gets them all."""
    return bursts if replies_complete else bursts[:-1]


def burst_revision(messages: Sequence[dict[str, Any]]) -> str:
    """Changes with the burst's messages, so a burst that keeps its id but gains or loses
    messages is indexed again."""
    all_ts = "|".join(sorted(m.get("ts", "") for m in messages))
    return hashlib.md5(all_ts.encode(), usedforsecurity=False).hexdigest()[:8]


def is_tombstone(msg: dict[str, Any]) -> bool:
    """A deleted message that Slack still lists because its thread has replies. Slack
    does not document this subtype: it is read only to leave the message out of the
    records, never to delete anything else."""
    return msg.get("subtype") == "tombstone"


def live_messages(msgs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages a record may hold: not deleted."""
    return [m for m in msgs if not is_tombstone(m)]


def reconcile_window_start(
    msgs: Sequence[dict[str, Any]], oldest: str | None, gap_seconds: float,
) -> str | None:
    """The ts of the first message read after ``oldest`` that starts a burst for sure:
    the first one more than ``gap_seconds`` after the message before it (or after
    ``oldest``). The messages before it may continue a burst that started before the
    read, so a reconcile leaves them and their records alone. None when there is none."""
    stamps = sorted(float(m["ts"]) for m in msgs if m.get("ts"))
    previous = float(oldest) if oldest else None
    by_value = {float(m["ts"]): m["ts"] for m in msgs if m.get("ts")}
    for value in stamps:
        if previous is None or value - previous > gap_seconds:
            return by_value[value]
        previous = value
    return None


def saved_records(
    records_with_permissions: Iterable[tuple[Record, Any]], saved: Iterable[Record] | None,
) -> list[Record]:
    """The records of a batch that ``on_new_records`` reports saved (its return value). One
    it quarantined or skipped is not among them, and neither is any when it reports nothing,
    so the messages of those keep the records they are stored in."""
    saved_ids = {id(r) for r in saved or ()}
    return [r for r, _ in records_with_permissions if id(r) in saved_ids]


def _message_ranges(records: Iterable[Record]) -> list[tuple[float, float]]:
    return [
        (float(r.start_ts), float(r.end_ts)) for r in records
        if isinstance(r, MessageRecord) and r.start_ts and r.end_ts
    ]


def unsaved_ts(msgs: Sequence[dict[str, Any]], saved: Iterable[Record]) -> set[str]:
    """The ts of the messages read that no saved message record spans."""
    ranges = _message_ranges(saved)
    return {
        ts for ts in (m.get("ts") for m in msgs)
        if ts and not any(start <= float(ts) <= end for start, end in ranges)
    }


def regrouped_record_ids(
    msgs: Sequence[dict[str, Any]],
    written: Iterable[Record],
    stored_ids: Callable[[str], Iterable[str]],
) -> list[str]:
    """Ids an earlier read may have stored these messages under, as the first message of a
    record, other than the records just written. Only messages inside a written message
    record count: one whose record was not built keeps what is stored."""
    written = list(written)
    written_ids = {r.external_record_id for r in written}
    ranges = _message_ranges(written)
    found: list[str] = []
    for msg in msgs:
        ts = msg.get("ts")
        if not ts or not any(start <= float(ts) <= end for start, end in ranges):
            continue
        found.extend(i for i in stored_ids(ts) if i not in written_ids and i not in found)
    return found


def _ts_ms(ts: str) -> int:
    return int(float(ts) * 1000)


class SlackRegroupMixin:
    """Deletes the records a regroup left behind. The host connector provides
    ``connector_id``, ``logger``, ``data_entities_processor`` and ``_full_sync_read_failed``
    (SlackFullSyncKeepMixin)."""

    async def _save_and_delete_regrouped(
        self,
        records: list[tuple[Record, Any]],
        msgs: Sequence[dict[str, Any]],
        stored_ids: Callable[[str], Iterable[str]],
        external_record_group_id: str,
        *,
        unsaved: set[str],
        delete: bool = True,
        before_delete: Callable[[Record], Awaitable[None]] | None = None,
    ) -> bool:
        """Save a batch built from ``msgs``, then (``delete``) delete the records a regroup
        left behind in this group. ``unsaved`` gathers, across the batches of one read, the
        messages no saved record holds; a stored record spanning one of them is neither
        overwritten nor deleted, and a full sync in progress notes it kept. Returns False
        when a record to delete could not be looked up or deleted (see
        ``_delete_regrouped_records``)."""
        records = await self._hold_back_overwrites(records, external_record_group_id, unsaved)
        saved = saved_records(records, await self.data_entities_processor.on_new_records(records)) if records else []
        unsaved |= unsaved_ts(msgs, saved)
        if not delete:
            return True
        return await self._delete_regrouped_records(
            regrouped_record_ids(msgs, saved, stored_ids), external_record_group_id, unsaved,
            before_delete=before_delete,
        )

    async def _hold_back_overwrites(
        self, records: list[tuple[Record, Any]], external_record_group_id: str, unsaved: set[str],
    ) -> list[tuple[Record, Any]]:
        """The batch without the message records that would overwrite a stored record of the
        same id reaching past their last message onto an ``unsaved`` message (a burst read
        whole before, now cut short where a later batch of this read saved nothing), and
        without the file and link records under them. The stored record stays as it is. Only
        a record with an unsaved message after its end is looked up; a failed lookup holds
        it back too."""
        # Slack ts carry microseconds: "after the record's end" compares them exactly, since
        # messages in the same millisecond would look equal. The stored span is in ms.
        unsaved_at = [(Decimal(ts), _ts_ms(ts)) for ts in unsaved]
        held: list[str] = []
        for record, _ in records:
            if not isinstance(record, MessageRecord) or not record.end_ts:
                continue
            end = Decimal(record.end_ts)
            tail_ms = [ms for exact, ms in unsaved_at if exact > end]
            if not tail_ms:
                continue
            try:
                stored = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=record.external_record_id,
                )
                if (
                    stored is None
                    or stored.record_type != RecordType.MESSAGE
                    or stored.external_record_group_id != external_record_group_id
                    or not stored.source_updated_at
                    or not any(ms <= stored.source_updated_at for ms in tail_ms)
                ):
                    continue
                await self._note_kept_record(stored)
            except Exception as exc:
                # What it would overwrite is unknown, so a full sync in progress unlinks nothing.
                self._full_sync_read_failed = True
                self.logger.warning(f"Could not look up message record {record.external_record_id}; not written: {exc}")
            held.append(record.external_record_id)
            self.logger.debug(
                f"Kept message record {record.external_record_id}: it holds later messages with no saved record"
            )
        if not held:
            return records
        return [
            (r, p) for r, p in records
            if r.external_record_id not in held and r.parent_external_record_id not in held
        ]

    async def _note_kept_record(self, stored: Record) -> None:
        """Note a stored message record and its file and link records kept by the full sync
        in progress, if any, so the unlink after it spares them. If they cannot be listed,
        the full sync unlinks nothing."""
        processor = self.data_entities_processor
        if processor.full_sync_running(self.connector_id) is not True:
            return
        try:
            children = await processor.get_records_by_parent(self.connector_id, stored.external_record_id)
        except Exception:
            self._full_sync_read_failed = True
            raise
        # Read through the channel, whose members this sync read to get here. A file shared into a second channel keeps
        # that share unread: it is settled with the source before a licence access limit lifts (current_shared_groups).
        processor.note_kept_records(self.connector_id, [stored.id, *(r.id for r in children)], access_read=True)

    async def _delete_regrouped_records(
        self, external_ids: Iterable[str], external_record_group_id: str, unsaved: Iterable[str] = (),
        *, before_delete: Callable[[Record], Awaitable[None]] | None = None,
    ) -> bool:
        """Delete the stored message records under these ids in this group (a channel or a
        thread). Call it only after the records now holding their messages were saved, with
        ids found from the saved ones (``saved_records``). A stored record is deleted only
        when every message it may hold has a saved record: its messages are not stored, but
        it spans source_created_at to source_updated_at (first and last message, in ms), and
        one that spans an ``unsaved`` message, or does not say its span, is kept. A failed
        lookup or delete keeps the record, and a full sync in progress then unlinks nothing.
        A single's id is its bare ts, which is unique
        only within a channel, so a record of another group is never deleted.
        ``before_delete`` runs on each record about to be deleted; if it raises, the
        record is kept. Returns False when any record failed this way, so a caller with a
        checkpoint can keep it and try again."""
        unsaved_ms = [_ts_ms(ts) for ts in unsaved]
        processor = self.data_entities_processor
        all_done = True
        for external_id in external_ids:
            try:
                stored = await processor.get_record_by_external_id(
                    connector_id=self.connector_id, external_record_id=external_id,
                )
                if (
                    stored is None
                    or stored.record_type != RecordType.MESSAGE
                    or stored.external_record_group_id != external_record_group_id
                ):
                    continue
                first, last = stored.source_created_at, stored.source_updated_at
                if first is None or last is None or any(first <= ms <= last for ms in unsaved_ms):
                    await self._note_kept_record(stored)
                    self.logger.debug(
                        f"Kept message record {external_id}: a message it may hold has no saved record"
                    )
                    continue
                if before_delete is not None:
                    await before_delete(stored)
                await processor.on_record_deleted(stored.id)
                self.logger.debug(
                    f"Deleted message record {external_id}: its messages are now in another record"
                )
            except Exception as exc:
                # It may be a record kept but not noted kept: a full sync in progress unlinks nothing.
                if processor.full_sync_running(self.connector_id) is True:
                    self._full_sync_read_failed = True
                self.logger.warning(
                    f"Could not delete message record {external_id} left by a regroup; it is kept: {exc}"
                )
                all_done = False
        return all_done
