"""``chatCancelledUploads``: the undo of a cancelled chat upload, finished once no store write it began can still land.

A cancelled upload rolls back its records and purges its documents at once, and again once the store writes it was still
waiting on settle. A write cancelled at that second wait's bound may still commit in the store it reached: the virtual
record's stored documents, its mapping node. Those name the upload's ids, but no record names them any more, so the
records-driven ``chatAbandonedUploads`` never finds them. Before that wait the upload leaves a marker with its ids; once
the marker is older than any such write can run, this task erases everything under those ids, then drops the marker.

It ships live, unlike the janitor's discovery sweeps: it only finishes a rollback the upload already decided on, for ids
the upload itself created.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any, Protocol, cast

from app.config.configuration_service import delete_config_or_raise
from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import for_org, org_of
from app.services.janitor.task import BatchResult, JanitorContext

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.config.configuration_service import ConfigurationService
    from app.services.chat_attachments.erasure import AttachmentBlobs

logger = logging.getLogger(__name__)

TASK_NAME = "chatCancelledUploads"
MARKER_PREFIX = f"/services/janitor/{TASK_NAME}/uploads/"
# Longer than any write a cancelled client can leave in a store's hands: the client stopped at the undo's bound, and what
# the store already received ends within its own request and statement timeouts.
SETTLE_MS = 15 * 60 * 1000
# Markers erased per batch; one exists only for an upload whose store write outlasted its cancel.
PAGE = 50


class _Config(Protocol):
    async def set_config(self, key: str, value: Any, **kwargs: Any) -> bool: ...  # noqa: ANN401
    async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any: ...  # noqa: ANN401
    async def list_keys_in_directory(self, directory: str) -> list[str]: ...
    async def delete_config(self, key: str) -> bool: ...


def org_prefix(org_id: str) -> str:
    return f"{MARKER_PREFIX}{org_id}/"


async def remember_cancelled_upload(
    config_service: ConfigurationService | _Config,
    org_id: str,
    record_ids: Sequence[str],
    stored: Sequence[tuple[str, str]],
    now_ms: int,
) -> bool:
    """Leave the marker this task erases a cancelled upload by. False when the store did not take it (logged)."""
    key = f"{org_prefix(org_id)}{uuid.uuid4()}"
    marker = {
        "orgId": org_id,
        "recordIds": list(dict.fromkeys(record_ids)),
        "documents": [[document_id, virtual_record_id] for document_id, virtual_record_id in stored],
        "createdAt": now_ms,
    }
    try:
        saved = await config_service.set_config(key, marker, keep_in_cache=False)
    except Exception as exc:
        saved = False
        logger.warning("chat_attachment.cancel_marker_failed error=%s", type(exc).__name__)
    if not saved:
        logger.warning("chat_attachment.cancel_marker_not_saved records=%d", len(marker["recordIds"]))
    return bool(saved)


def _strings(raw: object) -> list[str]:
    return [str(item) for item in raw if isinstance(item, str) and item] if isinstance(raw, list) else []


def _documents(raw: object) -> list[tuple[str, str]]:
    if not isinstance(raw, list):
        return []
    return [
        (str(pair[0] or ""), str(pair[1] or ""))
        for pair in raw
        if isinstance(pair, list) and len(pair) == 2
    ]


async def erase_cancelled_upload(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    blobs: AttachmentBlobs,
    org_id: str,
    marker: dict[str, Any],
) -> int:
    """Everything the marker's upload may have left: bytes first, the graph last. Idempotent. Returns blobs purged."""
    record_ids = _strings(marker.get("recordIds"))
    for record_id in list(record_ids):
        record = await graph.get_document(record_id, CollectionNames.RECORDS.value)
        # The ids are the upload's own; a record of another org or source under one is never this upload's.
        if record is not None and (
            org_of(record) != org_id or record.get("connectorName") != Connectors.ATTACHMENTS.value
        ):
            logger.warning("chat_attachment.cancel_erase_refused record=%s", record_id)
            record_ids.remove(record_id)
    purged = 0
    mappings: list[str] = []
    for document_id, virtual_record_id in _documents(marker.get("documents")):
        if document_id:
            purged += await blobs.purge_document(org_id, document_id)
        if not virtual_record_id:
            continue
        sharing = await graph.get_records_by_virtual_record_id(virtual_record_id, raise_on_error=True) or []
        # Content is deduplicated: a record other than the upload's may read these documents since.
        if any(key not in record_ids for key in sharing):
            continue
        purged += await blobs.purge_virtual_record_documents(org_id, virtual_record_id)
        mappings.append(virtual_record_id)
    if mappings:
        await graph.delete_nodes_and_edges(mappings, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value)
    if record_ids:
        await graph.delete_nodes_and_edges(record_ids, CollectionNames.FILES.value)
        await graph.delete_nodes_and_edges(record_ids, CollectionNames.RECORDS.value)
    return purged


def _marker_id(key: str, prefix: str) -> str:
    # A store may list keys under a scope of its own, so the prefix is found, not assumed to start the key.
    at = key.find(prefix)
    return key[at + len(prefix):] if at >= 0 else key


class ChatCancelledUploadsTask:
    name = TASK_NAME
    interval_seconds = 600.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self, blobs: AttachmentBlobs | None = None) -> None:
        self._blobs = blobs

    def _blob_store(self, ctx: JanitorContext) -> AttachmentBlobs:
        if self._blobs is not None:
            return self._blobs
        from app.modules.transformers.blob_storage import BlobStorage

        return cast(
            "AttachmentBlobs",
            BlobStorage(logger=ctx.logger, config_service=ctx.raw_config_service, graph_provider=ctx.graph_provider),
        )

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = cast("Any", ctx.graph_provider)
        if graph is None:
            return BatchResult()
        orgs = ctx.cursor.get("orgs")
        if isinstance(orgs, list) and orgs:
            index = int(ctx.cursor.get("index") or 0)
        else:
            # External orgs are accounts a connector synced; they hold no chats.
            found = await graph.get_all_orgs(active=False, raise_on_error=True)
            orgs = sorted({str(o.get("_key") or o.get("id")) for o in found if o.get("_key") or o.get("id")})
            index = 0
        if index >= len(orgs):
            return BatchResult(cursor={})
        org_id = str(orgs[index])
        result = BatchResult()
        with for_org(org_id, job=f"janitor.{self.name}"):
            full = await self._erase_settled(ctx, graph, org_id, result)
        if full:
            result.more, result.cursor = True, {"orgs": orgs, "index": index}
        elif index + 1 < len(orgs):
            result.more, result.cursor = True, {"orgs": orgs, "index": index + 1}
        else:
            result.cursor = {}
        return result

    async def _erase_settled(self, ctx: JanitorContext, graph: Any, org_id: str, result: BatchResult) -> bool:  # noqa: ANN401
        """Erase up to ``PAGE`` of the org's settled markers; True when that many went and more may be left."""
        config = cast("_Config", ctx.raw_config_service)
        prefix = org_prefix(org_id)
        blobs: AttachmentBlobs | None = None
        erased = 0
        for key in sorted(await config.list_keys_in_directory(prefix)):
            if erased >= PAGE:
                return True
            marker = await config.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
            if not isinstance(marker, dict):
                continue
            result.processed += 1
            if ctx.now_ms - int(marker.get("createdAt") or 0) < SETTLE_MS:
                continue
            item = f"cancelled:{_marker_id(key, prefix)}"
            if ctx.attempts.blocked(item):
                result.skipped += 1
                continue
            if ctx.dry_run:
                result.deleted += 1
                continue
            erased += 1
            try:
                blobs = blobs or self._blob_store(ctx)
                await erase_cancelled_upload(graph, blobs, org_id, marker)
                await delete_config_or_raise(cast("Any", config), key)
            except Exception as exc:  # one upload's failure must not stop the page
                ctx.attempts.fail(item)
                result.failed += 1
                ctx.logger.warning("Janitor %s: cancelled upload %s not erased (%s); retried later", self.name,
                                   item, type(exc).__name__)
                continue
            ctx.attempts.ok(item)
            result.deleted += 1
        return False


__all__ = [
    "MARKER_PREFIX",
    "SETTLE_MS",
    "TASK_NAME",
    "ChatCancelledUploadsTask",
    "erase_cancelled_upload",
    "remember_cancelled_upload",
]
