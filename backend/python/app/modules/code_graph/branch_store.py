"""Where a tracked branch's diff is kept (CG34): one blob document, named by a pointer sync point.

The document is immutable; a rebuild stores a new one, swaps the pointer by compare-and-set on the document it
replaces, and only then purges the old one. So a reader sees the old diff or the new one, never a pointer to nothing:
a purge that fails leaves an unnamed document (garbage), never a wrong pointer. Documents sit under
``code-branch-diffs/``, outside every record purge, so connector, record-group and org deletes must call ``remove``.
"""
from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.branch_diff import (
    MAX_ARTIFACT_BYTES,
    BranchDiff,
    BranchDiffFormatError,
    decode,
    encode,
)

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["SYNC_POINT_TYPE", "BranchDiffStore", "BranchDiffStoreError", "PointerMoved", "document_path", "pointer_key"]

SYNC_POINT_TYPE = "codeBranchDiff"
_SYNC_POINTS = CollectionNames.SYNC_POINTS.value
_log = logging.getLogger(__name__)


class BranchDiffStoreError(Exception):
    """The diff could not be stored or read; never read as "no diff"."""


class PointerMoved(BranchDiffStoreError):
    """Another build swapped the pointer since this one read it; this build's document was purged."""


def _branch_hash(branch: str) -> str:
    return hashlib.sha256(branch.encode()).hexdigest()[:16]


def pointer_key(record_group_id: str, branch: str) -> str:
    return f"{record_group_id}/code-branch/{_branch_hash(branch)}"


def document_path(record_group_id: str, branch: str) -> str:
    return f"code-branch-diffs/{record_group_id}/{_branch_hash(branch)}"


class BranchDiffStore:
    def __init__(self, graph_provider: IGraphDBProvider, blob_store: BlobStorage) -> None:
        self._graph = graph_provider
        self._blob = blob_store

    async def read_pointer(self, org_id: str, record_group_id: str, branch: str) -> dict[str, Any] | None:
        """The branch's pointer; None when no diff was ever published. A store failure raises."""
        row = await self._graph.get_sync_point(pointer_key(record_group_id, branch), _SYNC_POINTS, raise_on_error=True)
        if row is None:
            return None
        # The org is checked on the document's header at load (record group ids are unique across orgs).
        if row.get("branch") != branch:
            raise BranchDiffStoreError("branch pointer belongs to another branch")
        return row

    async def publish(self, diff: BranchDiff, *, expected_document_id: str | None) -> str:
        """Store ``diff`` and point the branch at it, if the pointer still names ``expected_document_id`` (None: none).

        Returns the new document id. ``PointerMoved`` when another build won; ``BranchDiffStoreError`` when storage failed.
        """
        h = diff.header
        data = encode(diff)
        document_id, _size = await self._blob.save_binary_to_storage(
            h.org_id, h.record_group_id, f"branch-{_branch_hash(h.branch)}.json.gz", "gz", "application/gzip", data,
            document_path=document_path(h.record_group_id, h.branch),
        )
        if not document_id:     # save_binary_to_storage answers every failure with (None, None)
            raise BranchDiffStoreError("branch diff was not stored")
        key = pointer_key(h.record_group_id, h.branch)
        fields = {
            "documentId": document_id, "branchHead": h.branch_head, "mergeBase": h.merge_base,
            "baseGeneration": h.base_generation, "builtAtMs": h.built_at_ms,
        }
        try:
            swapped = await self._graph.update_sync_point_if(
                sync_point_key=key, expected={"documentId": expected_document_id}, sync_point_data=fields,
                collection=_SYNC_POINTS)
            if not swapped and expected_document_id is None:
                swapped = await self._graph.create_sync_point_if_absent(
                    sync_point_key=key, collection=_SYNC_POINTS, sync_point_data={
                        "orgId": h.org_id, "connectorId": h.connector_id, "syncDataPointType": SYNC_POINT_TYPE,
                        "branch": h.branch, "keepOnFullSync": True, **fields})
        except BaseException:
            await self._purge_quietly(h.org_id, document_id)
            raise
        if not swapped:
            await self._purge_quietly(h.org_id, document_id)
            raise PointerMoved(key)
        if expected_document_id:
            await self._purge_quietly(h.org_id, expected_document_id)
        return document_id

    async def load(self, org_id: str, record_group_id: str, branch: str) -> BranchDiff | None:
        """The branch's current diff; None when none was published. Unreadable storage or a document of another
        format raises: a branch answer is never the base's by accident."""
        pointer = await self.read_pointer(org_id, record_group_id, branch)
        document_id = pointer.get("documentId") if pointer else None
        if not document_id:
            return None
        data = await self._blob.read_binary_from_storage(org_id, document_id, max_bytes=MAX_ARTIFACT_BYTES)
        diff = decode(data)
        h = diff.header
        if (h.org_id, h.record_group_id, h.branch) != (org_id, record_group_id, branch):
            raise BranchDiffFormatError("stored diff is of another repo or branch")
        return diff

    async def remove(self, org_id: str, record_group_id: str, branch: str) -> None:
        """Stop serving the branch, then purge its document (a branch deleted upstream may have held a secret)."""
        pointer = await self.read_pointer(org_id, record_group_id, branch)
        if pointer is None:
            return
        key, document_id = pointer_key(record_group_id, branch), pointer.get("documentId")
        # The retired id is kept until the purge lands, so a remove that failed after the swap is finished by the next one.
        retired = document_id or pointer.get("retiredDocumentId")
        if document_id and not await self._graph.update_sync_point_if(
                sync_point_key=key, expected={"documentId": document_id},
                sync_point_data={"documentId": None, "retiredDocumentId": document_id}, collection=_SYNC_POINTS):
            raise PointerMoved(key)
        document_id = retired
        if document_id:
            await self._blob.purge_document(org_id, document_id)
        await self._graph.remove_sync_point(key, _SYNC_POINTS)

    async def _purge_quietly(self, org_id: str, document_id: str) -> None:
        try:
            await self._blob.purge_document(org_id, document_id)
        except Exception as exc:  # an unnamed document is garbage, not a wrong answer
            _log.warning("code_branch.purge_failed org_id=%s document_id=%s error_class=%s",
                         org_id, document_id, type(exc).__name__)
