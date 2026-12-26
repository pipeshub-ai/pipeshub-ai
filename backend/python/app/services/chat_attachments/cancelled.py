"""``chatCancelledUploads``: what a chat upload that did not finish left in the stores, erased from its write-ahead marker.

An upload writes a marker naming the ids it will write under before its first store write, adds each stored file's
document id as soon as storage answers with it, and deletes the marker once it has answered. So a marker still there
names an upload that failed, was cancelled, or ended with its process, and everything it may have written.

A store may commit a write after the upload's own undo (a write already on the wire when it was cancelled), and nothing
bounds how long that takes. So a marker is not dropped after one erase: it stays until two passes in a row, at least
``SETTLE_MS`` apart, find nothing left under it. A record a message carries is never erased (an upload that answered
but whose marker delete failed); one no message carries yet is erased only once a client could no longer send it
(``abandonedUploadHours``, the window ``chatAbandonedUploads`` keeps too).

It ships live, unlike the janitor's discovery sweeps: it only erases under ids an upload itself chose and wrote down.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from app.config.configuration_service import delete_config_or_raise
from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import for_org, org_of
from app.services.chat_attachments.abandoned import (
    CarriedLookup,
    NodeCarriedLookup,
    recorded_uploaders,
)
from app.services.janitor.task import BatchResult, JanitorContext

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.config.configuration_service import ConfigurationService
    from app.services.chat_attachments.erasure import AttachmentBlobs

logger = logging.getLogger(__name__)

TASK_NAME = "chatCancelledUploads"
MARKER_PREFIX = f"/services/janitor/{TASK_NAME}/uploads/"
# A marker this young may belong to an upload still running (its budget and its late undo end well within it), and a
# pass that found nothing is trusted only once another this much later finds nothing too.
SETTLE_MS = 15 * 60 * 1000
# A marker that never settles (a commit that keeps landing) is dropped, logged, at this age after one more pass that
# completes, so markers cannot pile up. A pass that fails keeps it, and so does one that left a record a client may
# still send: dropped then, it takes with it the only ids that name what is still stored, and a record awaiting a
# message is not one the abandoned-upload sweep discovers. That wait ends at ``abandonedUploadHours`` (at most a year),
# when the pass erases the record and the marker can go.
MARKER_EXPIRY_MS = 7 * 24 * 60 * 60 * 1000
# Markers swept per batch.
PAGE = 50
_DAY_MS = 24 * 60 * 60 * 1000


class UploadMarkerError(Exception):
    """The marker was not stored: an upload must not write what nothing could later find to erase."""


class _Config(Protocol):
    async def update_config(self, key: str, mutate: Any, **kwargs: Any) -> bool: ...  # noqa: ANN401
    async def get_config(self, key: str, default: Any = None, **kwargs: Any) -> Any: ...  # noqa: ANN401
    async def list_keys_in_directory(self, directory: str) -> list[str]: ...
    async def delete_config(self, key: str) -> bool: ...


def org_prefix(org_id: str) -> str:
    return f"{MARKER_PREFIX}{org_id}/"


async def _save(config: ConfigurationService | _Config, key: str, value: dict[str, Any]) -> None:
    try:
        saved = await config.update_config(key, lambda _current: value, keep_in_cache=False)
    except Exception as exc:
        logger.warning("chat_attachment.upload_marker_not_saved error=%s", type(exc).__name__)
        raise UploadMarkerError from exc
    if not saved:
        logger.warning("chat_attachment.upload_marker_not_saved error=refused")
        raise UploadMarkerError


@dataclass
class UploadMarker:
    """One upload's write-ahead marker."""

    config: ConfigurationService | _Config
    key: str
    value: dict[str, Any] = field(default_factory=dict)

    async def stored(self, record_id: str, document_id: str) -> None:
        """Name the document a file was stored as. Storage chooses the id, so it is known only once the file is
        stored; a process that ends before this leaves that one document unnamed. Raises ``UploadMarkerError``."""
        for upload in self.value["uploads"]:
            if upload[0] == record_id:
                upload[2] = document_id
        await _save(self.config, self.key, self.value)

    async def finish(self) -> None:
        """The upload answered. A failed delete is logged, not raised: the sweep leaves what a message carries."""
        try:
            await delete_config_or_raise(cast("Any", self.config), self.key)
        except Exception as exc:
            logger.warning("chat_attachment.upload_marker_not_dropped error=%s", type(exc).__name__)


async def begin_upload(
    config_service: ConfigurationService | _Config,
    org_id: str,
    uploads: Sequence[tuple[str, str]],
    now_ms: int,
) -> UploadMarker:
    """Store the marker of an upload about to write under these (record id, virtual record id) pairs.

    Raises ``UploadMarkerError`` when it was not stored.
    """
    marker = UploadMarker(
        config_service,
        f"{org_prefix(org_id)}{uuid.uuid4()}",
        {
            "orgId": org_id,
            "uploads": [[record_id, virtual_record_id, ""] for record_id, virtual_record_id in uploads],
            "createdAt": now_ms,
        },
    )
    await _save(config_service, marker.key, marker.value)
    return marker


def _uploads(raw: object) -> list[tuple[str, str, str]]:
    if not isinstance(raw, list):
        return []
    return [
        (str(entry[0]), str(entry[1] or ""), str(entry[2] or ""))
        for entry in raw
        if isinstance(entry, list) and len(entry) == 3 and isinstance(entry[0], str) and entry[0]
    ]


@dataclass(frozen=True)
class Sweep:
    found: int
    """Stored documents, mapping nodes and graph nodes this sweep removed."""
    pending: int
    """Records no message carries yet that a client could still send: left, so the marker is not settled."""


async def sweep_upload(
    graph: Any,  # noqa: ANN401 - IGraphDBProvider
    blobs: AttachmentBlobs,
    carried: CarriedLookup,
    org_id: str,
    marker: dict[str, Any],
    *,
    unsent_expired: bool,
) -> Sweep:
    """Erase what the marker's upload left, bytes first and the graph last. Idempotent.

    ``CarriedLookupError`` when Node cannot say which of the upload's live records a message carries: nothing is
    erased then.
    """
    uploads = _uploads(marker.get("uploads"))
    erasable: list[str] = []
    live: set[str] = set()
    records: dict[str, dict[str, Any]] = {}
    for record_id, _virtual_record_id, _document_id in uploads:
        # A failed read must raise: read as None it is a record that is gone, and its stored file is purged.
        record = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        if record is None:
            erasable.append(record_id)
        # The ids are the upload's own; a record of another org or source under one is never this upload's.
        elif org_of(record) != org_id or record.get("connectorName") != Connectors.ATTACHMENTS.value:
            logger.warning("chat_attachment.upload_erase_refused record=%s", record_id)
        else:
            live.add(record_id)
            records[record_id] = record
    pending = 0
    if live:
        sent = await carried(org_id, sorted(live), recorded_uploaders(records.items()))
        unsent = sorted(live - sent)
        live -= sent
        if unsent_expired:
            erasable.extend(unsent)
        else:
            pending = len(unsent)
    found = 0
    mappings: list[str] = []
    for record_id, virtual_record_id, document_id in uploads:
        if record_id not in erasable:
            continue
        if document_id:
            found += await blobs.purge_document(org_id, document_id)
        if not virtual_record_id:
            continue
        sharing = await graph.get_records_by_virtual_record_id(virtual_record_id, raise_on_error=True) or []
        # Content is deduplicated: a record other than the upload's may read these documents since.
        if any(key not in erasable for key in sharing):
            continue
        found += await blobs.purge_virtual_record_documents(org_id, virtual_record_id)
        mapping = await graph.get_document(
            virtual_record_id, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, raise_on_error=True,
        )
        if mapping is not None:
            mappings.append(virtual_record_id)
    if mappings:
        await graph.delete_nodes_and_edges(mappings, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value)
        found += len(mappings)
    for record_id in erasable:
        is_live = record_id in live
        # The rollback deletes RECORDS first: its FILES node outlives it when the second delete fails.
        if is_live or await graph.get_document(record_id, CollectionNames.FILES.value, raise_on_error=True) is not None:
            await graph.delete_nodes_and_edges([record_id], CollectionNames.FILES.value)
            found += 1
        if is_live:
            await graph.delete_nodes_and_edges([record_id], CollectionNames.RECORDS.value)
    return Sweep(found, pending)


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
    setting_keys: tuple[str, ...] = ("abandonedUploadHours",)

    def __init__(self, blobs: AttachmentBlobs | None = None, carried: CarriedLookup | None = None) -> None:
        self._blobs = blobs
        self._carried = carried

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
            last = await self._sweep_org(ctx, graph, org_id, result)
        if last is not None:
            result.more, result.cursor = True, {"orgs": orgs, "index": index, "after": last}
        elif index + 1 < len(orgs):
            result.more, result.cursor = True, {"orgs": orgs, "index": index + 1}
        else:
            result.cursor = {}
        return result

    async def _sweep_org(self, ctx: JanitorContext, graph: Any, org_id: str, result: BatchResult) -> str | None:  # noqa: ANN401
        """Sweep up to ``PAGE`` of the org's settled markers after the cursor's; the last key swept when the page
        filled, since a marker outlives its sweep and the next batch must go on past it."""
        config = cast("_Config", ctx.raw_config_service)
        prefix = org_prefix(org_id)
        after = ctx.cursor.get("after") if isinstance(ctx.cursor.get("after"), str) else None
        unsent_expiry_ms = ctx.settings.age_ms("abandonedUploadHours")
        blobs: AttachmentBlobs | None = None
        swept = 0
        for key in sorted(await config.list_keys_in_directory(prefix)):
            if after is not None and key <= after:
                continue
            if swept >= PAGE:
                return after
            marker = await config.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True)
            if not isinstance(marker, dict):
                continue
            result.processed += 1
            age = ctx.now_ms - int(marker.get("createdAt") or 0)
            if age < SETTLE_MS:
                continue
            swept += 1
            after = key
            item = f"upload:{_marker_id(key, prefix)}"
            if ctx.attempts.blocked(item):
                result.skipped += 1
                continue
            if ctx.dry_run:
                result.deleted += 1
                continue
            try:
                blobs = blobs or self._blob_store(ctx)
                dropped = await self._settle(ctx, config, graph, blobs, org_id, key, marker, age, unsent_expiry_ms)
            except Exception as exc:  # one upload's failure must not stop the page
                ctx.attempts.fail(item)
                result.failed += 1
                ctx.logger.warning("Janitor %s: upload %s not swept (%s); retried later", self.name, item,
                                   type(exc).__name__)
                continue
            ctx.attempts.ok(item)
            result.deleted += int(dropped)
        return None

    async def _settle(
        self, ctx: JanitorContext, config: _Config, graph: Any, blobs: AttachmentBlobs, org_id: str,  # noqa: ANN401
        key: str, marker: dict[str, Any], age: int, unsent_expiry_ms: int,
    ) -> bool:
        """One pass over one marker; True when the marker was dropped."""
        carried = self._carried or NodeCarriedLookup(cast("Any", ctx.raw_config_service))
        sweep = await sweep_upload(
            graph, blobs, carried, org_id, marker, unsent_expired=age >= unsent_expiry_ms,
        )
        if age >= MARKER_EXPIRY_MS and not sweep.pending:
            # Counts only: the ids name a person's uploads.
            logger.warning(
                "chat_attachment.upload_marker_expired uploads=%d age_days=%d found=%d",
                len(_uploads(marker.get("uploads"))), age // _DAY_MS, sweep.found,
            )
            await delete_config_or_raise(cast("Any", config), key)
            return True
        clean_at = marker.get("cleanAt")
        if sweep.found or sweep.pending:
            if clean_at is not None:
                marker.pop("cleanAt")
                await _save(config, key, marker)
            return False
        if not isinstance(clean_at, int):
            marker["cleanAt"] = ctx.now_ms
            await _save(config, key, marker)
            return False
        if ctx.now_ms - clean_at < SETTLE_MS:
            return False
        await delete_config_or_raise(cast("Any", config), key)
        return True


__all__ = [
    "MARKER_EXPIRY_MS",
    "MARKER_PREFIX",
    "SETTLE_MS",
    "TASK_NAME",
    "ChatCancelledUploadsTask",
    "Sweep",
    "UploadMarker",
    "UploadMarkerError",
    "begin_upload",
    "sweep_upload",
]
