"""One-time back-fill of ``metadata.unitKind = "symbol"`` onto the symbol points of code files indexed before the field existed.

``codeVectorScope: summary`` leaves out the points whose ``unitKind`` is ``symbol``, ``class`` or ``residue``. Class and residue points
have always carried theirs; a symbol point written before the field has none and would pass. The points are marked in place (a payload
update keyed by the code records' virtual record ids, which come from the graph), so nothing is read from storage or embedded again.

Until it has finished, no ``summary`` search is answered (``retrieval_service``): a mixed answer, with some code files cut to their summary
and some not, is worse than none. The end is recorded in the configuration service (``symbol_unit_kind.MARKER_KEY``). Indexing the code records again writes the field only on
the points it writes again (a point whose text is unchanged keeps what it has), so it is an alternative to this job only for an operator who
also removes those records' points first; the marker is then set by the job all the same.

Runs in the indexing service under a leader lease of its own, so one replica works at a time; a lease lost mid-way ends the pass and the
next one starts over (the update is idempotent). A replica still running the version before this one can write unmarked symbol points
after the marker is set: finish the roll-out before relying on the scope, or mark those records again by running the job anew.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.core.org_context import for_org, system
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
from app.services.vector_db.models import FieldCondition, FilterExpression
from app.services.vector_db.symbol_unit_kind import (
    POSITION_KEY,
    is_backfilled,
    mark_backfilled,
)

if TYPE_CHECKING:
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

LEADER_KEY = "symbol_unit_kind_backfill:leader"
# The record types a file can have: whether one is read as source is decided by its extension and mime, not by its type (a ``.py`` from a
# drive, a folder or a knowledge base upload is a FILE and gets symbol points as a CODE_FILE does).
CANDIDATE_RECORD_TYPES = ["CODE_FILE", "FILE", "ATTACHMENT"]
_PAGE = 200
_RECORD_SUMMARY = "record_summary"


def reads_as_code(record: Any) -> bool:  # noqa: ANN401
    """Whether the indexer reads ``record`` as source, so it has symbol points: the writer's own decision (``EventProcessor._read_plan``)."""
    from app.events.events import EventProcessor
    from app.models.entities import FileRecord

    record_type = getattr(getattr(record, "record_type", None), "value", getattr(record, "record_type", None))
    mime = getattr(getattr(record, "mime_type", None), "value", getattr(record, "mime_type", None)) or ""
    extension = getattr(record, "extension", None) if isinstance(record, FileRecord) else None
    path = getattr(record, "path", None) if isinstance(record, FileRecord) else None
    _, _, reads = EventProcessor._read_plan(record_type, mime, extension, path, getattr(record, "record_name", "") or "", None)
    return bool(reads)


def symbol_points_of(org_id: str, virtual_record_ids: list[str]) -> FilterExpression:
    """The points of these code records that are symbols: not their summary, class headers or residue (so the ones without a ``unitKind``)."""
    return FilterExpression(
        must=[FieldCondition("metadata.orgId", org_id), FieldCondition("metadata.virtualRecordId", values=list(virtual_record_ids))],
        must_not=[FieldCondition(UNIT_KIND_FIELD, values=["class", RESIDUE_UNIT_KIND]), FieldCondition(BLOCK_TYPE_FIELD, _RECORD_SUMMARY)],
    )


async def _position(config_service: Any) -> dict[str, str]:  # noqa: ANN401
    try:
        saved = await config_service.get_config(POSITION_KEY, None, use_cache=False, raise_on_error=True)
    except Exception:
        return {}
    return {k: v for k, v in saved.items() if k in ("org", "after") and isinstance(v, str)} if isinstance(saved, dict) else {}


async def backfill_symbol_unit_kind(
    *, vector_db: Any, collections: list[str], graph_provider: IGraphDBProvider, config_service: Any, logger: Logger,  # noqa: ANN401
    lease: Any = None,  # noqa: ANN401
) -> int:
    """Mark the symbol points of every record the indexer reads as source, in every collection. Returns the number of records done.

    One payload update per collection per page of records (the page's virtual record ids in one filter), not per record, and one refresh
    per collection at the end. The place reached (the org and the last record key) is kept in the configuration service after each page, so
    a restart, a lost lease or a failed update goes on from there (the update is idempotent, so the page in flight is simply done again).
    """
    with system("symbol_unit_kind_backfill"):
        orgs = sorted(
            (str(o.get("_key") or o.get("id") or "") for o in await graph_provider.get_all_orgs(raise_on_error=True)),
        )
    saved = await _position(config_service)
    done = 0
    for org_id in (o for o in orgs if o and o >= saved.get("org", "")):
        with for_org(org_id, job="symbol_unit_kind_backfill"):
            after: str | None = saved.get("after") if org_id == saved.get("org") else None
            while True:
                ids = await graph_provider.page_record_ids_by_type(org_id, CANDIDATE_RECORD_TYPES, after_key=after, limit=_PAGE)
                if not ids:
                    break
                records = await graph_provider.get_typed_records_batch(ids, raise_on_error=True)
                vrids = sorted({r.virtual_record_id for r in records.values() if getattr(r, "virtual_record_id", None) and reads_as_code(r)})
                if vrids:
                    flt = symbol_points_of(org_id, vrids)
                    for collection in collections:
                        await vector_db.set_payload(collection, {UNIT_KIND_FIELD: SYMBOL_UNIT_KIND}, flt, refresh=False)
                    done += len(vrids)
                after = ids[-1]
                if not await config_service.set_config(POSITION_KEY, {"org": org_id, "after": after}):
                    raise RuntimeError("the position of the symbol unit kind back-fill could not be saved")
                if lease is not None and not await lease.refresh():
                    raise RuntimeError("the leader lease of the symbol unit kind back-fill was lost")
    for collection in collections:
        await vector_db.make_searchable(collection)      # one refresh, for the stores that do not show a write at once
    logger.info("symbol unit kind back-fill marked the code records of %d virtual record(s)", done)
    return done


async def run_symbol_unit_kind_backfill_loop(app_container: Any, graph_provider: IGraphDBProvider) -> None:  # noqa: ANN401
    """Until the marker is set: take the lease, run one pass, set the marker. Returns once it is set (by this or another replica)."""
    logger = app_container.logger()
    config_service = app_container.config_service()
    grace = max(0.0, messaging_env.vector_membership_backfill_startup_grace_seconds)
    if grace:
        await asyncio.sleep(grace)
    interval = max(1.0, messaging_env.vector_membership_backfill_interval_seconds)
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
                    await mark_backfilled(config_service)
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Symbol unit kind back-fill failed; it starts over")
                if lock is not None:
                    await lock.close()
                    lock = None
            await asyncio.sleep(interval)
    finally:
        if lock is not None:
            with contextlib.suppress(Exception):
                await lock.release()
                await lock.close()
