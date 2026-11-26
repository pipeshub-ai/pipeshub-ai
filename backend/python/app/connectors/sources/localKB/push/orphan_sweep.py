"""The janitor task that removes push documents no record refers to.

A push stores the new content as a document before the graph write names it. When the outcome of that write is
unknown, or the cleanup of a replaced document cannot be published, the document is left behind on purpose (see
``service.py``); this sweep finds those. A candidate is a live document filed in the KB's push folder, tagged with the
KB and with the record key it is named after, and older than ``dataRetention.abandonedUploadHours``. It is an orphan
when its record is gone or names another document. A trashed record that still names it keeps it: the purge owns
that one.

Orphans go to the ``deleteStoredDocuments`` consumer, which skips any document a record of the KB still lists, so a
record that took the document after this read keeps it. The graph is only read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.services.vector_cleanup_events import (
    build_stored_document_cleanup_events,
)
from app.connectors.sources.localKB.push.service import STORAGE_PATH
from app.core.org_context import for_org
from app.services.graph_db.push_claim import KB_DELETING_STATUS
from app.services.janitor.task import BatchResult
from app.services.storage_documents import StorageDocuments

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext
    from app.services.messaging.interface.producer import IMessagingProducer
    from app.services.storage_documents import ConnectorDocument, StorageDocumentInfo

RECORD_EVENTS_TOPIC = "record-events"
GRACE_KEY = "abandonedUploadHours"
PAGE_SIZE = 200
LOGGED_IDS = 10


def _first_at_or_after(items: list[str], start: object) -> str | None:
    if not isinstance(start, str):
        return items[0] if items else None
    return next((i for i in items if i >= start), None)


def _first_after(items: list[str], current: str) -> str | None:
    return next((i for i in items if i > current), None)


def _is_push_document(doc: ConnectorDocument, kb_id: str) -> bool:
    key = doc.tags.get("pushRecordKey")
    return doc.tags.get("connectorId") == kb_id and bool(key) and key == doc.document_name


def _still_ours(info: StorageDocumentInfo | None, key: str, kb_id: str) -> bool:
    return (
        info is not None and not info.is_deleted
        and info.tags.get("pushRecordKey") == key and info.tags.get("connectorId") == kb_id
    )


class PushOrphanSweep:
    name = "pushOrphans"
    interval_seconds = 6 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = True
    setting_keys: tuple[str, ...] = (GRACE_KEY,)

    def __init__(
        self,
        *,
        storage: StorageDocuments | None = None,
        producer: IMessagingProducer | None = None,
        page_size: int = PAGE_SIZE,
    ) -> None:
        self._storage = storage
        self._producer = producer
        self.page_size = page_size

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """One page of one KB's push folder; the cursor is ``{orgId, kbId, after}``, in id order."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        cursor = ctx.cursor
        orgs = await self._org_ids(graph)
        org_id = _first_at_or_after(orgs, cursor.get("orgId"))
        if org_id is None:
            return BatchResult(cursor={}, more=False)
        next_org = _first_after(orgs, org_id)
        same_org = org_id == cursor.get("orgId")
        with for_org(org_id, job=f"janitor.{self.name}"):
            kbs = await self._kb_ids(graph, org_id)
            kb_id = _first_at_or_after(kbs, cursor.get("kbId") if same_org else None)
            if kb_id is None:
                return self._moved_on(BatchResult(), org_id=None, kb_id=None, after=None, next_org=next_org)
            after = cursor.get("after") if same_org and kb_id == cursor.get("kbId") else None
            item = f"kb:{kb_id}"
            page_next: str | None = None
            if ctx.attempts.blocked(item):
                result = BatchResult(skipped=1)
            else:
                try:
                    result, page_next = await self._sweep_page(ctx, graph, org_id, kb_id, after if isinstance(after, str) else None)
                except Exception as exc:
                    ctx.attempts.fail(item)
                    if not ctx.attempts.blocked(item):
                        raise
                    ctx.logger.warning(
                        "Push orphan sweep: KB %s of org %s failed %d times; skipping it until its attempts reset: %s",
                        kb_id, org_id, ctx.attempts.max_attempts, exc,
                    )
                    result = BatchResult(failed=1)
                else:
                    ctx.attempts.ok(item)
            if page_next:
                return self._moved_on(result, org_id=org_id, kb_id=kb_id, after=page_next, next_org=next_org)
            return self._moved_on(result, org_id=org_id, kb_id=_first_after(kbs, kb_id), after=None, next_org=next_org)

    @staticmethod
    def _moved_on(
        result: BatchResult, *, org_id: str | None, kb_id: str | None, after: str | None, next_org: str | None,
    ) -> BatchResult:
        if org_id is not None and kb_id is not None:
            result.cursor = {"orgId": org_id, "kbId": kb_id, **({"after": after} if after else {})}
        elif next_org is not None:
            result.cursor = {"orgId": next_org}
        else:
            result.cursor = {}
        result.more = bool(result.cursor)
        return result

    async def _org_ids(self, graph: IGraphDBProvider) -> list[str]:
        orgs = [
            *await graph.get_all_orgs(active=False, raise_on_error=True),
            *await graph.get_all_orgs(active=False, is_external=True, raise_on_error=True),
        ]
        return sorted({str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")})

    async def _kb_ids(self, graph: IGraphDBProvider, org_id: str) -> list[str]:
        apps = await graph.get_org_apps(
            org_id, active_only=False, app_type=Connectors.KNOWLEDGE_BASE.value, raise_on_error=True,
        )
        # A KB being deleted has its storage removed by the delete itself.
        return sorted({
            str(a.get("_key") or a.get("id")) for a in apps
            if (a.get("_key") or a.get("id")) and a.get("status") != KB_DELETING_STATUS
        })

    def _storage_for(self, ctx: JanitorContext) -> StorageDocuments:
        return self._storage or StorageDocuments(ctx.app_container.config_service(), ctx.logger)

    async def _sweep_page(
        self, ctx: JanitorContext, graph: IGraphDBProvider, org_id: str, kb_id: str, after: str | None,
    ) -> tuple[BatchResult, str | None]:
        storage = self._storage_for(ctx)
        docs, page_next = await storage.page_connector_documents(
            org_id, kb_id, path=f"{STORAGE_PATH}/{kb_id}", after=after, limit=self.page_size,
        )
        cutoff = ctx.now_ms - ctx.settings.age_ms(GRACE_KEY)
        candidates = {
            d.document_id: d.document_name for d in docs
            if _is_push_document(d, kb_id) and d.created_at is not None and d.created_at <= cutoff
        }
        result = BatchResult(processed=len(docs))
        if not candidates:
            return result, page_next
        rows = await graph.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "id", sorted({k for k in candidates.values() if k}),
            return_fields=["id", "externalRecordId"], raise_on_error=True,
        )
        named = {str(r.get("id") or r.get("_key")): r.get("externalRecordId") for r in rows}
        unreferenced = [doc_id for doc_id, key in candidates.items() if named.get(str(key)) != doc_id]
        if not unreferenced:
            return result, page_next
        infos = await storage.info_many(org_id, unreferenced)
        orphans = [d for d in unreferenced if _still_ours(infos.get(d), str(candidates[d]), kb_id)]
        if not orphans:
            return result, page_next
        result.deleted = len(orphans)
        if ctx.dry_run:
            ctx.logger.info(
                "Push orphan sweep (dry-run): %d orphaned document(s) in KB %s of org %s, e.g. %s",
                len(orphans), kb_id, org_id, orphans[:LOGGED_IDS],
            )
            return result, page_next
        await self._publish(ctx, org_id, kb_id, orphans)
        ctx.logger.info(
            "Push orphan sweep: cleanup of %d orphaned document(s) in KB %s of org %s published, e.g. %s",
            len(orphans), kb_id, org_id, orphans[:LOGGED_IDS],
        )
        return result, page_next

    async def _publish(self, ctx: JanitorContext, org_id: str, kb_id: str, orphans: list[str]) -> None:
        producer = self._producer or getattr(ctx.app_container, "messaging_producer", None)
        if producer is None:
            raise RuntimeError("the message producer is not ready")
        messages: list[tuple[str | None, dict[str, Any]]] = [
            (kb_id, event)
            for event in build_stored_document_cleanup_events(org_id=org_id, document_ids=orphans, connector_id=kb_id)
        ]
        results = await producer.send_messages(RECORD_EVENTS_TOPIC, messages)
        refused = sum(1 for ok in results if not ok)
        if refused:
            raise RuntimeError(f"the broker refused {refused} of {len(messages)} document cleanup event(s)")
