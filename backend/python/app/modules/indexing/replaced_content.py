"""A pushed item's content can be replaced, or taken away, while an earlier version of it is still being indexed.

The writer changes ``externalRevisionId`` and ``storageDocumentId`` in the same write. A run may mark the record
searchable only while the record still names the revision the run read, and a run that lost that drops what it made
for content that is gone. Other connectors are not affected: they get no condition here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.core.org_context import bound_org_id, org_of
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.indexing import run_copy
from app.modules.indexing.connector_off_events import run_life, run_revision
from app.modules.indexing.parse_now_marker import PARSE_NOW_STATUS
from app.services.graph_db.common.push_door import is_custom_source
from app.services.graph_db.common.record_visibility import (
    ENDED_WITHOUT_AN_INDEX,
    HAS_INDEXED_COPY,
    INDEXED_REVISION,
    holds_replaced_text,
    is_live_record,
)
from app.services.graph_db.conditions import EQ, IS_NULL, Cond, holds
from app.services.graph_db.interface.graph_db_provider import REVISION_BOUND_FIELDS
from app.utils.user_errors import CONNECTOR_OFF

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_RECORDS = CollectionNames.RECORDS.value
#: The indexed revision of a copy that may hold the text of another push than the one it was last finished for. No revision reads so.
COPY_OF_ANOTHER_TEXT = "another"


def follows_its_content(connector_name: object) -> bool:
    return connector_name in (Connectors.CUSTOM_SOURCE, Connectors.CUSTOM_SOURCE.value)


def same_content_conditions(record_id: str, connector_name: object, revision: str | None = None) -> list[Cond]:
    """What the write that ends a run also requires. ``revision`` is used when the run noted none when it began.

    With no revision to compare, the condition matches nothing: not knowing what was read is not success.
    """
    if not follows_its_content(connector_name):
        return []
    noted, read = run_revision(record_id)
    revision = read if noted else revision
    life = run_life(record_id)
    born = [] if life is None else [Cond("createdAtTimestamp", EQ, life)]
    return [Cond("externalRevisionId", EQ, revision or ""), *born]


def without_a_copy() -> dict[str, object]:
    """The fields of a record whose text was taken away: it lets go of its indexed copy and of all that described it.

    ``contentRev`` too: the stages after the index compare only that, so one still at work on the old text would
    otherwise put its topics and names back on the record after they were cleared."""
    return {**dict.fromkeys(REVISION_BOUND_FIELDS), "contentRev": None, "virtualRecordId": None, HAS_INDEXED_COPY: False}


async def remove_from_search(graph: IGraphDBProvider, record_id: str) -> bool:
    """Leave a record with no content unsearchable. False when it has content again."""
    return bool(await graph.update_node_fields_if(
        record_id, _RECORDS,
        {
            **without_a_copy(),
            "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "processingStartedAt": None,
            "parsingStatus": ProgressStatus.NOT_STARTED.value, "extractionStatus": ProgressStatus.NOT_STARTED.value,
            "reason": None,
        },
        [Cond("storageDocumentId", IS_NULL)],
    ))


async def settle_refused_run(
    graph: IGraphDBProvider, record_id: str, made: str | None = None,
    release: Callable[[str, str], Awaitable[object]] | None = None,
) -> bool:
    """After the write that ends a run was refused. False when the record is gone or trashed, which is the ordinary
    deletion; True when its content changed, or the record under the id is another one than the run read. ``made`` is the
    copy the run wrote, released when no record is to keep it.

    Nothing is changed or released for a record that does not belong to the organization the job is bound to."""
    record = await graph.get_document(record_id, _RECORDS, raise_on_error=True)
    if record is None or not is_live_record(record):
        return False
    org_id = bound_org_id()
    if not org_id or org_of(record) != org_id:
        return True
    life = run_life(record_id)
    if life is not None and record.get("createdAtTimestamp") != life:  # nothing of this record is this run's to take
        unused = True
    else:
        unused = not record.get("storageDocumentId") and await remove_from_search(graph, record_id)
    if unused and made and release:
        await release(org_id, made)
    return True


def replaced_revision(before: Mapping[str, object], new: str | None) -> dict[str, object]:
    """What a write that replaces the text of ``before`` by the revision ``new`` also stores: the revision its indexed copy was
    made from. A text that comes back finds a copy a run of the one in between may have written over: only its own
    finished run makes that copy one of its own again.

    A parse-on-demand marker goes too, whatever it says and whether or not there is a copy: it speaks of the text it was
    asked for, or of there having been none."""
    stored = before.get("externalRevisionId")
    parsed = {PARSE_NOW_STATUS: None} if before.get(PARSE_NOW_STATUS) and stored != new else {}
    if not (before.get("virtualRecordId") or before.get(HAS_INDEXED_COPY)):
        return parsed
    revision = before.get(INDEXED_REVISION) or stored
    if revision == new != stored:
        revision = COPY_OF_ANOTHER_TEXT
    return {**({INDEXED_REVISION: revision} if revision else {}), **parsed}


def without_derived(before: Mapping[str, object]) -> dict[str, object]:
    """The fields read out of the text of ``before``, emptied by the write that replaces it (``derived_data.drop`` has the
    edges). ``contentRev`` goes with them (see ``without_a_copy``): empty, never the new text's, because the page limit
    takes an equal one as proof that the index is of these bytes."""
    read = ("summaryDocumentId", "lastExtractionTimestamp", "extractedAttributes")
    return {
        **dict.fromkeys(REVISION_BOUND_FIELDS), "contentRev": None, "extractionDeferred": False,
        **{name: None for name in read if before.get(name) is not None},
    }


def _as_read(record: Mapping[str, object], *names: str) -> list[Cond]:
    return [Cond(name, IS_NULL) if record.get(name) is None else Cond(name, EQ, record[name]) for name in names]


def names_another_text(record_id: str, record: Mapping[str, object]) -> bool:
    """Whether the record names another revision than the run of it read. False outside a run."""
    noted, read = run_revision(record_id)
    life = run_life(record_id)
    another_life = life is not None and record.get("createdAtTimestamp") != life
    return noted and (another_life or (record.get("externalRevisionId") or None) != read)


def _on_run_copy(run: run_copy.RunCopy | None) -> list[Cond]:
    return [] if run is None else _as_read(run.expected(), "virtualRecordId")


def _leaves_on(run: run_copy.RunCopy, fields: Mapping[str, object]) -> str | None:
    return (fields["virtualRecordId"] or None) if "virtualRecordId" in fields else run.vrid  # type: ignore[return-value]


async def write_while_read(
    graph: IGraphDBProvider, record_id: str, fields: dict[str, object], conditions: Sequence[Cond],
) -> bool:
    """A run's write to a record whose text can be replaced: only while ``conditions`` hold and the record is on the
    run's copy (``run_copy``). False when the text was replaced or the record is gone, which ends the run; a record taken off its
    copy with its text unchanged raises ``RecordLeftCopy``, and the event is handed back."""
    run = run_copy.held(record_id)
    written = bool(await graph.update_node_fields_if(record_id, _RECORDS, fields, [*conditions, *_on_run_copy(run)]))
    if run is None:
        return written
    if not written:
        record = await graph.get_document(record_id, _RECORDS, raise_on_error=True)
        if record is None or not all(holds(condition, record) for condition in conditions):
            return False
        written = await run_copy.raise_if_left(graph, run, _leaves_on(run, fields), fields.get("indexingStatus"))
    if written:
        run.vrid = _leaves_on(run, fields)
    return written


async def write_end(
    graph: IGraphDBProvider, record_id: str, fields: Mapping[str, object], conditions: Sequence[Cond] = (),
) -> bool:
    """Write a custom source record's status. When it ends the run without an index and the indexed copy is of a text the
    client has replaced, the same statement takes that copy out of search: no moment shows the end and still finds the
    old text. The copy stays in search for a record that waits for its paused source, which is sent again on resume.

    An end is written only while the record still names the revision the run read, as COMPLETED is: the verdict on an earlier
    text says nothing about the one that replaced it, whose own event indexes it.

    In a run it also requires the copy the run indexes (``run_copy``): a record taken off it with its text unchanged
    raises ``RecordLeftCopy``.

    False when the record is gone, its text was replaced or ``conditions`` do not hold. What the copy left behind is ``clean_up_replaced_copy``'s."""
    ends = fields.get("indexingStatus") in ENDED_WITHOUT_AN_INDEX and fields.get("reason") != CONNECTOR_OFF
    run = run_copy.held(record_id)
    for _ in range(5):  # refused only when the content or its index changed since the read
        record = await graph.get_document(record_id, _RECORDS, raise_on_error=True)
        if record is None or not all(holds(condition, record) for condition in conditions):
            return False
        if names_another_text(record_id, record):
            return False
        if run is not None and (record.get("virtualRecordId") or None) != run.vrid:
            if not await run_copy.raise_if_left(graph, run, _leaves_on(run, fields), fields.get("indexingStatus")):
                return False
            run.vrid = _leaves_on(run, fields)
            return True
        hidden = {HAS_INDEXED_COPY: False} if ends and holds_replaced_text(record) else {}
        same = _as_read(record, "externalRevisionId", INDEXED_REVISION)
        if await graph.update_node_fields_if(record_id, _RECORDS, {**fields, **hidden}, [*conditions, *same, *_on_run_copy(run)]):
            if run is not None:
                run.vrid = _leaves_on(run, fields)
            return True
    raise IndexingError(f"The content of record {record_id} kept changing while its status was written")


def _to_clean_up(record: Mapping[str, object] | None) -> bool:
    return (
        record is not None and is_live_record(record) and holds_replaced_text(record)
        and record.get("indexingStatus") in ENDED_WITHOUT_AN_INDEX and record.get(HAS_INDEXED_COPY) is False
    )


async def clean_up_replaced_copy(
    graph: IGraphDBProvider, record_id: str, unindex: Callable[[Mapping[str, object], str], Awaitable[object]],
) -> bool:
    """Remove what a replaced text left (vectors, stored content, summary, topics) once ``write_end`` hid it.

    Call it under the record's lease. The indexed revision is the mark of what is still owed and goes last, so
    ``send_clean_ups`` finds a record whose clean-up failed or never ran."""
    record = await graph.get_document(record_id, _RECORDS, raise_on_error=True)
    org_id = bound_org_id()
    if not _to_clean_up(record) or not org_id or org_of(record) != org_id:
        return False
    unchanged = _as_read(record, "externalRevisionId", "indexingStatus")
    # The id stays for ``unindex``, which takes it off itself: a call that failed before that is repeated whole.
    described = {name: value for name, value in without_a_copy().items() if name != "virtualRecordId"}
    if not await graph.update_node_fields_if(record_id, _RECORDS, described, unchanged):
        return False
    await unindex(record, org_id)
    await graph.update_node_fields_if(record_id, _RECORDS, {INDEXED_REVISION: None}, unchanged)
    return True


#: Where each organisation's walk stopped: (source id, status, record key). Per process; a restart starts over.
_walked: dict[str, tuple[str, str, str]] = {}


async def send_clean_ups(
    graph: IGraphDBProvider, org_id: str, send: Callable[[str, dict[str, object]], Awaitable[object]],
    *, page_size: int, max_pages: int = 20,
) -> int:
    """Send a ``deindexRecord`` for the records whose clean-up is still owed; the consumer then does it under the record's
    lease, and may be told twice. At most ``max_pages`` pages a call: the text is out of search already, so nothing waits for this."""
    sources = sorted(
        str(app.get("_key") or app.get("id"))
        for app in await graph.get_org_apps(org_id, active_only=False, raise_on_error=True) or [] if is_custom_source(app.get("type"))
    )
    lists = [(source, status) for source in sources for status in sorted(ENDED_WITHOUT_AN_INDEX)]
    source, status, after = _walked.pop(org_id, ("", "", ""))
    sent = pages = 0
    for place, at in enumerate(lists):
        if at < (source, status):
            continue
        key = after if at == (source, status) else ""
        while True:
            if pages == max_pages:
                _walked[org_id] = (*at, key)
                return sent
            pages += 1
            if place + 1 < len(lists):  # a list that cannot be read or sent does not hold up the ones after it
                _walked[org_id] = (*lists[place + 1], "")
            page = await graph.get_documents_paginated(
                _RECORDS, limit=page_size, sort_field="_key", raise_on_error=True, after_key=key,
                filters={"connectorId": at[0], "indexingStatus": at[1], "orgId": org_id, HAS_INDEXED_COPY: False},
            )
            for record in page:
                if _to_clean_up(record):
                    record_id = str(record.get("_key") or record.get("id"))
                    await send(record_id, {
                        "orgId": org_id, "connectorId": at[0], "recordId": record_id, "virtualRecordId": record.get("virtualRecordId"),
                    })
                    sent += 1
            if len(page) < page_size:
                break
            key = str(page[-1].get("_key") or page[-1].get("id"))
    _walked.pop(org_id, None)
    return sent
