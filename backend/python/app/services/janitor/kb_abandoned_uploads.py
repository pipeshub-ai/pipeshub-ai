"""Remove knowledge base uploads that no record ever came to name.

An upload whose request failed after its file was stored, and before (or without) a record, leaves a storage
document that nothing links to. Each org's upload folder is paged in path order; a document older than
``abandonedUploadHours`` that no record or file of the org names, live or trashed, is handed to the
``deleteStoredDocuments`` consumer, which checks the links again just before it purges.

Each org remembers the creation time it has been checked through, so a document is looked at once after it turns
old enough; the first pass of an org starts at 0 and covers every older upload.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.services.owed_files import save_owed_files, withdraw_owed_files
from app.connectors.services.vector_cleanup_events import (
    STORED_DOCUMENTS_REASON_ABANDONED_UPLOAD,
    STORED_DOCUMENTS_RECHECK_ANY_LINK,
    build_stored_document_cleanup_events,
)
from app.core.org_context import for_org
from app.services.janitor.settings import HOUR_MS
from app.services.janitor.task import BatchResult, JanitorContext
from app.services.storage_documents import StorageDocuments
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.messaging.interface.producer import IMessagingProducer

RECORD_EVENTS_TOPIC = "record-events"
PAGE_SCAN = 2000
LINK_CHECK_BATCH = 200
LOGGED_IDS = 20
# A document created up to this long before the last checked-through time is looked at again: a row's createdAt is
# stamped before its insert commits, so a page read at the boundary can miss one that commits just after.
RECHECK_OVERLAP_MS = HOUR_MS


async def unlinked_documents(graph: IGraphDBProvider, org_id: str, ids: list[str]) -> list[str]:
    """Those of ``ids`` that no record or file of the org names, live or trashed. A failed read raises."""
    linked: set[str] = set()
    for start in range(0, len(ids), LINK_CHECK_BATCH):
        linked |= await graph.get_linked_document_ids(ids[start:start + LINK_CHECK_BATCH], org_id=org_id)
    return [d for d in ids if d not in linked]


async def remove_unlinked(
    ctx: JanitorContext, producer: IMessagingProducer | None, org_id: str, document_ids: list[str], *, task: str,
) -> bool:
    """Hand files that no record names to the consumer that removes them; False when it could not be told, or not of all."""
    if producer is None:
        ctx.logger.warning("janitor %s: the message producer is not ready; nothing removed", task)
        return False
    events = build_stored_document_cleanup_events(
        org_id=org_id,
        document_ids=document_ids,
        connector_id=None,
        reason=STORED_DOCUMENTS_REASON_ABANDONED_UPLOAD,
        recheck=STORED_DOCUMENTS_RECHECK_ANY_LINK,
    )
    try:
        await save_owed_files(ctx.raw_config_service, events)
        results = await producer.send_messages(RECORD_EVENTS_TOPIC, [(org_id, e) for e in events])
    except Exception as exc:
        ctx.logger.warning(
            "janitor %s: could not publish the removal of %d upload(s) of org %s: %s",
            task, len(document_ids), org_id, error_text(exc),
        )
        await withdraw_owed_files(ctx.raw_config_service, events, ctx.logger)
        return False
    if not all(results):
        ctx.logger.warning(
            "janitor %s: the broker refused %d of %d removal event(s) for org %s; the page is read again",
            task, sum(1 for ok in results if not ok), len(events), org_id,
        )
        await withdraw_owed_files(ctx.raw_config_service, events, ctx.logger)
        return False
    return True


class KbAbandonedUploads:
    name = "kbAbandonedUploads"
    interval_seconds = 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = ("abandonedUploadHours",)

    def __init__(
        self,
        *,
        storage_factory: Callable[[JanitorContext], StorageDocuments] | None = None,
        producer: Callable[[JanitorContext], IMessagingProducer | None] | None = None,
    ) -> None:
        self._storage_factory = storage_factory or (lambda ctx: StorageDocuments(ctx.raw_config_service, ctx.logger))
        self._producer = producer or (lambda ctx: getattr(ctx.app_container, "messaging_producer", None))

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("no graph provider")
        cursor = dict(ctx.cursor)
        checked: dict[str, int] = {str(k): int(v) for k, v in (cursor.get("checkedThrough") or {}).items()}
        org_ids = await self._org_ids(graph)
        checked = {o: t for o, t in checked.items() if o in org_ids}
        # The cursor names the org it is in, not the list, so it stays small however many orgs there are.
        resume = cursor.get("org") if isinstance(cursor.get("org"), str) else None
        org_id = next((o for o in org_ids if resume is None or o >= resume), None)
        if org_id is None:
            return BatchResult(cursor={"checkedThrough": checked})
        if org_id != resume:
            cursor.update(after=None, cutoff=None)
        next_org = next((o for o in org_ids if o > org_id), None)
        item = f"org:{org_id}"
        if ctx.attempts.blocked(item):
            return self._moved_on(BatchResult(skipped=1), checked, next_org)
        after = cursor.get("after") or None
        cutoff = cursor.get("cutoff")
        if after is None or cutoff is None:
            cutoff = ctx.now_ms - ctx.settings.age_ms("abandonedUploadHours")
        last = checked.get(org_id, 0)
        created_after = max(0, last - RECHECK_OVERLAP_MS) if last else 0

        with for_org(org_id, job=f"janitor.{self.name}"):
            try:
                items, nxt = await self._storage_factory(ctx).page_kb_uploads(
                    org_id, created_after=created_after, created_before=int(cutoff), after=after, scan=PAGE_SCAN,
                )
            except Exception as exc:
                # One org whose storage keeps failing must not hold back the orgs after it.
                ctx.attempts.fail(item)
                if not ctx.attempts.blocked(item):
                    raise
                ctx.logger.warning(
                    "janitor %s: org %s failed %d times; skipping it until its attempts reset: %s",
                    self.name, org_id, ctx.attempts.max_attempts, error_text(exc),
                )
                return self._moved_on(BatchResult(failed=1), checked, next_org)
            ctx.attempts.ok(item)
            ids = list(dict.fromkeys(i["_id"] for i in items))
            try:
                unlinked = await unlinked_documents(graph, org_id, ids)
            except Exception as exc:
                ctx.logger.warning(
                    "janitor %s: could not read which of %d upload(s) of org %s are linked; nothing removed: %s",
                    self.name, len(ids), org_id, error_text(exc),
                )
                return BatchResult(processed=len(ids), failed=len(ids))

        result = BatchResult(processed=len(ids), skipped=len(ids) - len(unlinked))
        if unlinked:
            if ctx.dry_run:
                ctx.logger.info(
                    "janitor %s dry-run: org %s has %d upload(s) no record names, e.g. %s",
                    self.name, org_id, len(unlinked), unlinked[:LOGGED_IDS],
                )
            elif not await remove_unlinked(ctx, self._producer(ctx), org_id, unlinked, task=self.name):
                result.failed = len(unlinked)
                return result
            result.deleted = len(unlinked)

        if nxt is not None:
            result.more = True
            result.cursor = {"org": org_id, "after": nxt, "cutoff": int(cutoff), "checkedThrough": checked}
            return result
        checked[org_id] = int(cutoff)
        return self._moved_on(result, checked, next_org)

    @staticmethod
    def _moved_on(result: BatchResult, checked: dict[str, int], next_org: str | None) -> BatchResult:
        result.more = next_org is not None
        result.cursor = {**({"org": next_org} if next_org else {}), "checkedThrough": checked}
        return result

    @staticmethod
    async def _org_ids(graph: Any) -> list[str]:  # noqa: ANN401
        # External orgs are accounts a connector synced (Salesforce makes one per account); nobody uploads to them.
        orgs = await graph.get_all_orgs(active=False, raise_on_error=True)
        return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})
