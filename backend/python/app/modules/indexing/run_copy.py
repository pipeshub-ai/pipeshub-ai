"""The copy an indexing run's record holds, so that a run whose record was taken off its copy cannot finish.

A connector can drop a record's copy while the record is being indexed (``drop_indexed_copies``): the record then gets a new
virtual record, because what was read before may no longer be served. The run remembers the virtual record stored before its
download and every one it moves the record to. Its writes to the record apply only while the record still holds that one: a
checksum or a wait behind a duplicate would let another record's completion mark this one indexed with what was read. Otherwise
``RecordLeftCopy`` has the event delivered again, and the content is read anew.

A run that replaces an indexed copy has the same guard in its own commit (``swap_commit``).
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.exceptions.indexing_exceptions import IndexingError
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    is_live_record,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_VRID = "virtualRecordId"


class RecordLeftCopy(RequeueWithoutAttempt, IndexingError):
    """The record was taken off the copy this run indexes: handed back, so the next delivery reads the source again. Not counted
    as an attempt: it says nothing about the file, and a record that ended FAILED for it would not be queued for its new readers.
    An ``IndexingError`` too, so no reader on the way out wraps it as a bad file."""

    pauses_consumer = False
    give_up_label = "the record kept being taken off its copy while it was indexed"

    def __init__(self, record_id: str) -> None:
        RequeueWithoutAttempt.__init__(self, log_level=logging.INFO)
        IndexingError.__init__(self, f"record {record_id} was taken off its copy while it was being indexed; it is read again", record_id)


@dataclass
class RunCopy:
    """Mutable, so a move made in a child task is seen by the run that awaits it."""

    record_id: str
    vrid: str | None
    before_download: bool = False
    off: bool = False  # the record was switched off when the run read it, and the run has stored no status since

    def expected(self) -> dict[str, str | None]:
        return {_VRID: self.vrid}


_run: ContextVar[RunCopy | None] = ContextVar("run_copy", default=None)


def _is_off(record: Mapping[str, Any]) -> bool:
    return record.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value


def switched_off_since(record_id: str, record: Mapping[str, Any]) -> bool:
    """Whether indexing of the record was switched off during the run, on the same copy. A run asked for on a record that is off
    already (an explicit reindex) may still end it."""
    run = held(record_id)
    return run is not None and not run.off and _is_off(record)


def begin(record_id: str, record: Mapping[str, Any]) -> None:
    """Call with the record as it was read before its content is."""
    _run.set(RunCopy(record_id, record.get(_VRID) or None, before_download=True, off=_is_off(record)))


def enter(record_id: str, record: Mapping[str, Any]) -> None:
    """Call with the record read once its content is here. Raises when it left the copy it held before the download."""
    run = _run.get()
    if run is None or run.record_id != record_id or not run.before_download:
        _run.set(RunCopy(record_id, record.get(_VRID) or None, off=_is_off(record)))  # called without a download of ours before it
    elif (record.get(_VRID) or None) != run.vrid:
        raise RecordLeftCopy(record_id)


def held(record_id: str) -> RunCopy | None:
    run = _run.get()
    return run if run is not None and run.record_id == record_id else None


def moved(record_id: str, vrid: str | None) -> None:
    run = held(record_id)
    if run is not None:
        run.vrid = vrid or None


def status_stored(record_id: str) -> None:
    """The run stored a status of its own: from here on a switched-off record was switched off by someone else."""
    run = held(record_id)
    if run is not None:
        run.off = False


def end() -> None:
    _run.set(None)


def raise_if_dropped(record_id: str, record: Mapping[str, Any]) -> None:
    """For a status the run gives its record: raises when the record was taken off the run's copy and waits for a new one, which
    the run says nothing about. A record another run moved and indexed is not handed back."""
    run = held(record_id)
    if run is None or not is_live_record(record) or (record.get(_VRID) or None) == run.vrid:
        return
    if record.get(HAS_INDEXED_COPY) is False:
        raise RecordLeftCopy(record_id)


async def raise_if_left(graph: IGraphDBProvider, run: RunCopy, wrote: str | None, status: object = None) -> bool:
    """After a conditional write matched nothing. ``wrote``: the virtual record it would have left the record on; ``status``: the
    indexing status it wrote, if any. True when the record has both (an earlier try of this write landed), False when it is gone
    or in the trash; raises when it left the copy."""
    doc = await graph.get_document(run.record_id, CollectionNames.RECORDS.value, raise_on_error=True)
    if doc is None or not is_live_record(doc):
        return False
    stored = doc.get(_VRID) or None
    if stored == run.vrid:
        return False
    if stored != wrote or (status is not None and doc.get("indexingStatus") != status):
        raise RecordLeftCopy(run.record_id)
    return True


async def write_while_held(graph: IGraphDBProvider, record_id: str, fields: dict[str, Any], expected: Mapping[str, Any] | None = None) -> bool:
    """Update a record in one write that applies only while it holds the run's copy; a plain update outside a run. ``expected``:
    more fields the write requires as they were read. False when one of them changed on the same copy."""
    run = held(record_id)
    if run is None:
        if expected:
            return bool(await graph.update_node_fields_if_match(record_id, CollectionNames.RECORDS.value, fields, dict(expected)))
        return bool(await graph.update_node(record_id, CollectionNames.RECORDS.value, fields))
    wrote = (fields[_VRID] or None) if _VRID in fields else run.vrid
    written = bool(await graph.update_node_fields_if_match(record_id, CollectionNames.RECORDS.value, fields, {**(expected or {}), **run.expected()}))
    if not written:
        written = await raise_if_left(graph, run, wrote, fields.get("indexingStatus"))
    if written:
        run.vrid = wrote
    return written
