"""One-time back-fill of ``metadata.unitKind = "symbol"`` onto the symbol points of code files indexed before the field existed.

``codeVectorScope: summary`` leaves out the points whose ``unitKind`` is ``symbol``, ``class`` or ``residue``. Class and residue points
have always carried theirs; a symbol point written before the field has none and would pass. The points are marked in place (a payload
update keyed by the code records' virtual record ids, which come from the graph), so nothing is read from storage or embedded again.

Until it has finished, no ``summary`` search is answered (``retrieval_service``): a mixed answer, with some code files cut to their summary
and some not, is worse than none. The end is recorded in the configuration service (``symbol_unit_kind.MARKER_KEY``). Indexing the code records again writes the field only on
the points it writes again (a point whose text is unchanged keeps what it has), so it is an alternative to this job only for an operator who
also removes those records' points first; the marker is then set by the job all the same.

Runs in the indexing service under a leader lease of its own, so one replica works at a time. The pass keeps its position (org and last
record key) in the configuration service after each page, so a lease lost mid-way, a failed update or a restart goes on from there (the
update is idempotent). A process that dies holds the lease until its TTL ends (up to ten minutes), so the next pass may wait that long.

A record the graph cannot give is never skipped silently: its base record is read instead, and if even that read fails the id is kept apart and
retried by the next pass, the walk goes on past it, and the pass ends with an error, so the marker is not set while a record was left unexamined.
The position stays before a page only when more records than the cap could not be read (there is no room to keep them apart). A record the graph
no longer has (a file deleted while its page was in hand) is dropped: it has no virtual record id to mark, and it will not become readable.

A replica still running the version before this one can write unmarked symbol points after the marker is set: finish the roll-out
before relying on the scope. To run the job again, delete the marker AND the position (``symbol_unit_kind.POSITION_KEY``): with only the
marker gone, the saved position is past the last key and the pass sets the marker again at once. Then restart the indexing service: a loop that
has finished returns and does not start another pass by itself. Readers notice the deleted marker within half a minute.

A point is marked only if it has no ``blockType``, as the writer writes symbol points: the text, table, JSON, YAML and CSV points of a
file the indexer read as source but did not split into symbols carry one and stay unmarked. A text point of such a file written before
block types were recorded has none and is marked; it is left out of a ``summary`` search, and indexing the record again does not change that for a block whose content is unchanged (delete the record's points first).

The job can wait and the store's other callers cannot, so it stands aside for them: a page is small, the job rests after each page for
a multiple of the time the page's store calls took (a slow store is given more room, a fast one almost none), and it waits, up to a
limit, while indexing's own vector calls are queued for a permit in this process (``vector_db.traffic``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config import file_types
from app.config.constants.arangodb import RecordTypes
from app.core.org_context import for_org, system
from app.models.blocks import BlockType, GroupSubType
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
    _resolve_indexing_pipeline,
)
from app.modules.transformers.code_units import RESIDUE_UNIT_KIND, SYMBOL_UNIT_KIND
from app.services.messaging.config import messaging_env
from app.services.messaging.utils import MessagingUtils
from app.services.vector_db.const.const import (
    BLOCK_TYPE_FIELD,
    UNIT_KIND_FIELD,
)
from app.services.vector_db.errors import PartialResult
from app.services.vector_db.models import FieldCondition, FilterExpression
from app.services.vector_db.symbol_unit_kind import (
    POSITION_KEY,
    is_backfilled,
    mark_backfilled,
)
from app.services.vector_db.traffic import VectorLane, lane_waiting
from app.utils import error_class

if TYPE_CHECKING:
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

LEADER_KEY = "symbol_unit_kind_backfill:leader"
# The record types a file can have (an attachment is a FILE): whether one is read as source is decided by its extension and mime, not by its
# type (a ``.py`` from a drive, a folder or a knowledge base upload is a FILE and gets symbol points as a CODE_FILE does).
CANDIDATE_RECORD_TYPES = ["CODE_FILE", "FILE"]
# Records per page. Each page is one filter-selected payload update per collection, which the store applies as a whole: a small page
# keeps each update short, so the writes and searches of other callers are not queued behind a long one.
_PAGE = 50
# After a page the job rests for this many times the seconds the page's store calls took, so it takes at most one part in
# (1 + _REST_FACTOR) of the store's time; never longer than _MAX_REST_SECONDS, so the lease (ten minutes) is kept.
_REST_FACTOR = 2.0
_MAX_REST_SECONDS = 30.0
# While indexing's own vector calls wait for a permit in this process the job waits too, asking again every _YIELD_STEP_SECONDS, for at
# most _MAX_YIELD_SECONDS after a page: it must still finish, since no ``summary`` search is answered until it has.
_YIELD_STEP_SECONDS = 1.0
_MAX_YIELD_SECONDS = 20.0
_clock = time.monotonic      # what the store calls of a page are timed by
# The records kept apart as unreadable are saved with the position, up to this many; past it the walk stops advancing instead.
_MAX_HELD = 1000
_MAX_RETRY_WAIT_SECONDS = 3600.0
# The ``blockType`` of every point that is not a code symbol: the writer gives a symbol point none, and the summary, text, table, image and
# SQL points one. A point with any of these is not marked.
NON_CODE_BLOCK_TYPES: tuple[str, ...] = tuple(sorted(
    {b.value for b in BlockType if b is not BlockType.CODE} | {GroupSubType.SQL_TABLE.value, GroupSubType.SQL_VIEW.value}
))


def reads_as_code(record: Any, extension: str | None = None) -> bool:  # noqa: ANN401
    """Whether the indexer reads ``record`` as source, so it has symbol points: the writer's own decision (``EventProcessor._read_plan``),
    from the labels the record's event carries (``extension``, and a code file record's ``file_path``)."""
    from app.events.events import EventProcessor

    def text(value: Any) -> str | None:  # noqa: ANN401
        value = getattr(value, "value", value)
        return value if isinstance(value, str) and value else None

    path = text(getattr(record, "file_path", None))      # a code file record's; a file record's event carries none
    record_type = text(getattr(record, "record_type", None))
    mime = text(getattr(record, "mime_type", None)) or ""
    name = text(getattr(record, "record_name", None)) or ""
    labelled = extension or text(getattr(record, "extension", None))
    gate_route = None
    if record_type == RecordTypes.CODE_FILE.value and "." in name:
        # The record handler's gate accepts a code file by its name's extension alone and may hand the reader a route when its labels name
        # none; the writer reads the file as that route says, so the back-fill asks the gate the same question.
        decision = file_types.gate_decision(
            mime=mime or None, extension=labelled, record_name=name, is_code_file=True,
            code_file_extension=name.rsplit(".", 1)[-1].lower(), file_path=path,
        )
        if decision.supported and decision.refusal is None:
            gate_route = decision.route
    _, _, reads = EventProcessor._read_plan(record_type, mime, labelled, path, name, gate_route)
    return bool(reads)


def symbol_points_of(org_id: str, virtual_record_ids: list[str]) -> FilterExpression:
    """The points of these code records that are symbols and not marked yet: not their summary, class headers or residue, and not a point that
    already carries ``unitKind: symbol`` (so the ones without a ``unitKind``). Marked points are left out so a page done again writes nothing."""
    return FilterExpression(
        must=[FieldCondition("metadata.orgId", org_id), FieldCondition("metadata.virtualRecordId", values=list(virtual_record_ids))],
        must_not=[FieldCondition(UNIT_KIND_FIELD, values=["class", RESIDUE_UNIT_KIND, SYMBOL_UNIT_KIND]), FieldCondition(BLOCK_TYPE_FIELD, values=list(NON_CODE_BLOCK_TYPES))],
    )


async def _position(config_service: Any, collections: list[str], logger: Logger) -> dict[str, Any]:  # noqa: ANN401
    """The saved position, only if it was made for these very collections: a collection that joined later has not seen the earlier pages."""
    try:
        saved = await config_service.get_config(POSITION_KEY, None, use_cache=False, raise_on_error=True)
    except Exception as exc:
        error_class.log_failure(logger, "symbol_unit_kind_backfill.position_unreadable", exc, level=logging.WARNING, include_error_text=False)
        return {}
    if not isinstance(saved, dict) or saved.get("collections") != sorted(collections):
        return {}
    out: dict[str, Any] = {k: v for k, v in saved.items() if k in ("org", "after") and isinstance(v, str)}
    held = saved.get("held")
    if isinstance(held, list):
        out["held"] = [(str(o), str(r)) for o, r in (h for h in held if isinstance(h, (list, tuple)) and len(h) == 2)]
    return out


class UnreadableRecordsError(RuntimeError):
    """Records the graph could not read hold the marker back. ``log_fields`` are safe to log (a count, the first record id, a stable reason); the
    message, which says what to repair, is not logged by the failure line."""

    def __init__(self, message: str, *, count: int | None, first_record_id: str | None, reason: str) -> None:
        super().__init__(message)
        self.log_fields: dict[str, object] = {"held_records": count, "first_record_id": first_record_id, "repair_reason": reason}


class LeaseLostError(RuntimeError):
    """The leader lease was lost while a pass ran: expected when a replica is slow or a deploy rolls; the next pass resumes."""


# the mimes that say nothing about what a file is: with no extension to go by, whether such a record is source cannot be told
_UNINFORMATIVE_MIMES = frozenset({"", "application/octet-stream", "binary/octet-stream"})


_UNINFORMATIVE_WITHOUT_FILE_DOCUMENT = frozenset({"text/plain", "application/unknown"})

_ABSENT: Any = object()


async def _base_record(graph_provider: IGraphDBProvider, record_id: str) -> tuple[Any, str | None, bool] | None:
    """The base record (no type document in the typed batch), the extension of its file document when the graph has one, and whether its way
    of being read could be told (False: no extension to go by and a mime that says nothing; the caller holds the marker back only if the
    record has points). ``_ABSENT`` when the graph has no such record (a file deleted while its page was in hand: it will not become readable, and its
    points cannot be told apart, so nothing is kept for it). None when the read fails: its virtual record id is unknown, so it is held and tried again."""
    from app.models.entities import Record

    try:
        doc = await graph_provider.get_document(record_id, "records", raise_on_error=True)
        if not doc:
            return _ABSENT
        record = Record.from_arango_base_record(doc)
        file_doc = await graph_provider.get_document(record_id, "files", raise_on_error=True)
    except Exception:
        return None
    extension = file_doc.get("extension") if isinstance(file_doc, dict) else None
    mime = getattr(getattr(record, "mime_type", None), "value", getattr(record, "mime_type", None))
    # With no file document the extension the writer saw is lost: a record named without one could be ``text/plain`` source, so a plain
    # text mime (and the record model's default) says nothing either. With a file document that has no extension, the mime does decide.
    says_nothing = _UNINFORMATIVE_MIMES if isinstance(file_doc, dict) else _UNINFORMATIVE_MIMES | _UNINFORMATIVE_WITHOUT_FILE_DOCUMENT
    return record, extension, not (not extension and not reads_as_code(record) and (mime or "") in says_nothing)


async def _has_points(vector_db: Any, collections: list[str], org_id: str, virtual_record_id: str | None) -> bool:  # noqa: ANN401
    if not virtual_record_id:
        return False
    flt = FilterExpression(must=[FieldCondition("metadata.orgId", org_id), FieldCondition("metadata.virtualRecordId", virtual_record_id)])
    for collection in collections:
        if await vector_db.count_points(collection, flt) > 0:
            return True
    return False


async def _verify_marked(vector_db: Any, collection: str, flt: FilterExpression, logger: Logger) -> None:  # noqa: ANN401
    """The points the update matched are all marked: none is left that the same filter (which leaves out marked points) still matches.

    An update that skips a point another write touched meanwhile (OpenSearch's ``conflicts=proceed``) reports success; counting what is left
    does not depend on the store's answer to the update. A store that cannot count is not checked."""
    try:
        remaining = await vector_db.count_points(collection, flt)
    except NotImplementedError:
        logger.warning("The symbol unit kind back-fill could not check a page in %s: the store cannot count its points", collection)
        return
    except PartialResult as exc:
        # The store counted only part of the points: nothing proves the page is whole, so the page is not passed.
        raise RuntimeError(f"the check of a page in {collection} counted only part of its points; the next pass does the page again") from exc
    if isinstance(remaining, int) and remaining > 0:
        raise RuntimeError(
            f"{remaining} symbol point(s) in {collection} were not marked by the update (a write touched them meanwhile); "
            "the position stays before this page and the next pass does it again"
        )


async def _stand_aside(store_seconds: float) -> None:
    """Rest after a page: in proportion to the time its store calls took, then for as long as indexing's vector calls are queued for a
    permit in this process, both bounded. A page that made no store call (no code record in it) and an idle lane cost no wait."""
    rest = min(max(0.0, store_seconds) * _REST_FACTOR, _MAX_REST_SECONDS)
    if rest > 0:
        await asyncio.sleep(rest)
    waited = 0.0
    while waited < _MAX_YIELD_SECONDS and lane_waiting(VectorLane.INDEXING) > 0:
        await asyncio.sleep(_YIELD_STEP_SECONDS)
        waited += _YIELD_STEP_SECONDS


async def backfill_symbol_unit_kind(
    *, vector_db: Any, collections: list[str], graph_provider: IGraphDBProvider, config_service: Any, logger: Logger,  # noqa: ANN401
    lease: Any = None,  # noqa: ANN401
) -> int:
    """Mark the symbol points of every record the indexer reads as source, in every collection. Returns the number of records done.

    One payload update per collection per page of records (the page's virtual record ids in one filter), not per record, and one refresh
    per collection at the end. After each page of the walk the job stands aside for the store's other callers (``_stand_aside``).
    The place reached (the org and the last record key) is kept in the configuration service after each page, so
    a restart, a lost lease or a failed update goes on from there (the update is idempotent, so the page in flight is simply done again).
    """
    with system("symbol_unit_kind_backfill"):
        # a deactivated organisation is visited too: if it is switched on again, its old symbol points must not pass the scope
        listed = [*await graph_provider.get_all_orgs(raise_on_error=True), *await graph_provider.get_all_orgs(active=False, raise_on_error=True)]
        orgs = sorted({str(o.get("_key") or o.get("id") or "") for o in listed} - {""})      # a stable order: the position is an org key
    saved = await _position(config_service, collections, logger)
    done = 0
    store_seconds = 0.0      # the time the store calls of the page in hand took: what the rest after it is measured from
    extensions: dict[str, str | None] = {}
    held: list[tuple[str, str]] = list(saved.get("held", []))      # records the graph could not read, kept apart so the walk goes on past them

    async def mark_page(org_id: str, ids: list[str]) -> list[str]:
        """Mark the symbol points of the code records among ``ids``; returns the ids that could not be decided."""
        nonlocal done, store_seconds
        records = await graph_provider.get_typed_records_batch(ids, raise_on_error=True)
        page_skipped: list[str] = []
        for record_id in ids:
            if record_id not in records:      # the graph cannot build it typed (no type document): read the base record instead
                base = await _base_record(graph_provider, record_id)
                if base is _ABSENT:
                    continue      # no record, so no read to retry: held back only on a failed read
                if base is None:
                    page_skipped.append(record_id)
                    continue
                record, extensions[record_id], decided = base
                if not decided:
                    # Undecidable. A record with no points cannot leak a symbol point (a never indexed or failed one): it holds nothing
                    # back. One with points is held, and the operator is told which.
                    started = _clock()
                    try:
                        has_points = await _has_points(vector_db, collections, org_id, getattr(record, "virtual_record_id", None))
                    finally:
                        store_seconds += _clock() - started      # a store call like the update below: the rest counts it too
                    if has_points:
                        page_skipped.append(record_id)
                    continue
                records[record_id] = record
        vrids = sorted({r.virtual_record_id for r in records.values() if getattr(r, "virtual_record_id", None) and reads_as_code(r, extensions.get(r.id))})
        if vrids:
            flt = symbol_points_of(org_id, vrids)
            started = _clock()
            try:
                for collection in collections:
                    await vector_db.set_payload(collection, {UNIT_KIND_FIELD: SYMBOL_UNIT_KIND}, flt, refresh=True)
                    await _verify_marked(vector_db, collection, flt, logger)
            finally:
                store_seconds += _clock() - started
            done += len(vrids)
        return page_skipped

    async def save_position(org_id: str, after: str) -> None:
        position = {"org": org_id, "after": after, "collections": sorted(collections), "held": [list(h) for h in held[:_MAX_HELD]]}
        if not await config_service.update_config(POSITION_KEY, lambda _current: position):
            raise RuntimeError("the position of the symbol unit kind back-fill could not be saved")

    # The records an earlier pass could not read are tried again first, on their own: the walk below has gone past them.
    for org_id, record_id in list(held):
        with for_org(org_id, job="symbol_unit_kind_backfill"):
            if not await mark_page(org_id, [record_id]):
                held.remove((org_id, record_id))
    reached = (saved.get("org", ""), saved.get("after", ""))
    overflowed = False
    for org_id in (o for o in orgs if o >= saved.get("org", "")):
        if overflowed:
            break
        with for_org(org_id, job="symbol_unit_kind_backfill"):
            after: str | None = saved.get("after") if org_id == saved.get("org") else None
            while True:
                ids = await graph_provider.page_record_ids_by_type(org_id, CANDIDATE_RECORD_TYPES, after_key=after, limit=_PAGE)
                if not ids:
                    break
                store_seconds = 0.0
                fresh = [r for r in await mark_page(org_id, ids) if (org_id, r) not in held]
                if len(held) + len(fresh) > _MAX_HELD:
                    # No room to keep these apart: the position stays before this page (it is not passed), so none of them is dropped.
                    overflowed = True
                    break
                held.extend((org_id, r) for r in fresh)
                after = ids[-1]
                reached = (org_id, after)
                await save_position(*reached)
                if lease is not None and not await lease.refresh():
                    raise LeaseLostError("the leader lease of the symbol unit kind back-fill was lost")
                await _stand_aside(store_seconds)
                # Renewed again after the rest, so the next page has the whole lease and not what the rest left of it.
                if lease is not None and not await lease.refresh():
                    raise LeaseLostError("the leader lease of the symbol unit kind back-fill was lost")
    skipped = [record_id for _, record_id in held]
    if held or saved.get("held"):
        await save_position(*reached)      # the held records outlive this pass (or were just cleared); the walk itself is done
    for collection in collections:
        await vector_db.make_searchable(collection)      # one refresh, for the stores that do not show a write at once
    logger.info("symbol unit kind back-fill marked the code records of %d virtual record(s)", done)
    if overflowed:
        raise UnreadableRecordsError(
            f"the symbol unit kind back-fill found more than {_MAX_HELD} records it could not read from the graph; the position stays before "
            "the page that has more, and the marker is not set. Fix the records named in the log (their isOfType edge, or an extension on "
            "their file document), or delete their vector points, and the next pass goes on",
            count=len(skipped), first_record_id=skipped[0] if skipped else None, reason="too_many_unreadable_records",
        )
    if skipped:
        raise UnreadableRecordsError(
            f"the symbol unit kind back-fill could not read {len(skipped)} record(s) from the graph (first: {skipped[0]}); "
            "the marker is not set, and the next pass looks at them again. For a record id named here: fix its type document "
            "(its isOfType edge) or give its file document an extension, or delete the record's vector points, and the next pass goes on",
            count=len(skipped), first_record_id=skipped[0], reason="unreadable_records",
        )
    return done


async def run_symbol_unit_kind_backfill_loop(app_container: Any, graph_provider: IGraphDBProvider) -> None:  # noqa: ANN401
    """Until the marker is set: take the lease, run one pass, set the marker. Returns once it is set (by this or another replica)."""
    logger = app_container.logger()
    config_service = app_container.config_service()
    grace = max(0.0, messaging_env.vector_membership_backfill_startup_grace_seconds)
    if grace:
        await asyncio.sleep(grace)
    interval = max(1.0, messaging_env.vector_membership_backfill_interval_seconds)
    failed_passes = 0      # consecutive passes that failed: the wait between passes doubles, up to an hour, so a stuck record is not hammered
    lock: VectorMembershipBackfillLeaderLock | None = None
    try:
        while not await is_backfilled(config_service):
            try:
                if lock is None:
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, await MessagingUtils._get_redis_config(app_container), f"symbol-units:{uuid4().hex}", key=LEADER_KEY,
                    )
                pipeline = await _resolve_indexing_pipeline(app_container)
                if pipeline is not None and await lock.try_acquire():
                    collections = await pipeline.collection_locator.all_collections(fresh=True, strict=True)
                    await backfill_symbol_unit_kind(
                        vector_db=pipeline.vector_db_service, collections=list(collections), graph_provider=graph_provider,
                        config_service=config_service, logger=logger, lease=lock,
                    )
                    if sorted(await pipeline.collection_locator.all_collections(fresh=True, strict=True)) != sorted(collections):
                        # a collection joined while the pass ran: it has not been through the earlier pages, and the saved position (made for
                        # the old set) is ignored by the next pass, which starts over with all of them
                        raise RuntimeError("the vector collections changed during the symbol unit kind back-fill; the marker is not set")
                    await mark_backfilled(config_service)
                    return
                failed_passes = 0
            except asyncio.CancelledError:
                raise
            except LeaseLostError:
                logger.warning("Symbol unit kind back-fill lost its lease; the next pass resumes from the saved position")
                if lock is not None:
                    await lock.close()
                    lock = None
            except Exception as exc:
                failed_passes += 1
                error_class.log_failure(
                    logger, "symbol_unit_kind_backfill.pass_failed", exc, include_error_text=False, **getattr(exc, "log_fields", {}),
                )
                if lock is not None:
                    with contextlib.suppress(Exception):
                        await lock.release()      # not only closed: a lease kept to its TTL would make the next pass wait up to ten minutes
                    await lock.close()
                    lock = None
            await asyncio.sleep(min(interval * 2 ** min(failed_passes, 12), _MAX_RETRY_WAIT_SECONDS) if failed_passes else interval)
    finally:
        if lock is not None:
            with contextlib.suppress(Exception):
                await lock.release()
                await lock.close()
