"""Where a tracked branch's diff is kept: one blob document, named by a pointer sync point.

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
    DiffHeader,
    TooDivergent,
    decode,
    encode,
)

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "STATUS_READY", "STATUS_TOO_DIVERGENT", "SYNC_POINT_TYPE", "BranchDiffStore", "BranchDiffStoreError", "PointerMoved", "document_path", "pointer_key"]

SYNC_POINT_TYPE = "codeBranchDiff"
STATUS_READY, STATUS_TOO_DIVERGENT = "ready", "too_divergent"
_SYNC_POINTS = CollectionNames.SYNC_POINTS.value
_log = logging.getLogger(__name__)
_UNREADABLE = object()


class BranchDiffStoreError(Exception):
    """The diff could not be stored or read; never read as "no diff"."""


class PointerMoved(BranchDiffStoreError):
    """Another build swapped the pointer since this one read it; this build's document was purged."""


def _branch_hash(branch: str) -> str:
    return hashlib.sha256(branch.encode()).hexdigest()[:16]


def pointer_key(org_id: str, record_group_id: str, branch: str) -> str:
    # Org first, as connector sync point keys are: one org's call can never name another org's pointer.
    return f"{org_id}/{record_group_id}/code-branch/{_branch_hash(branch)}"


def document_path(record_group_id: str, branch: str) -> str:
    return f"code-branch-diffs/{record_group_id}/{_branch_hash(branch)}"


class BranchDiffStore:
    def __init__(self, graph_provider: IGraphDBProvider, blob_store: BlobStorage) -> None:
        self._graph = graph_provider
        self._blob = blob_store

    async def read_pointer(self, org_id: str, record_group_id: str, branch: str) -> dict[str, Any] | None:
        """The branch's pointer; None when no diff was ever published. A store failure raises."""
        row = await self._graph.get_sync_point(pointer_key(org_id, record_group_id, branch), _SYNC_POINTS,
                                               raise_on_error=True)
        if row is None:
            return None
        if row.get("branch") != branch:
            raise BranchDiffStoreError("branch pointer belongs to another branch")
        return row

    async def publish(self, diff: BranchDiff, *, expected_document_id: str | None) -> str:
        """Store ``diff`` and point the branch at it, if the pointer still names ``expected_document_id`` (None: none).

        Returns the new document id. ``PointerMoved`` when another build won; ``BranchDiffStoreError`` when storage failed;
        ``TooDivergent`` (recorded on the pointer, the old document purged) when the diff is over the caps.
        """
        h = diff.header
        try:
            data = encode(diff)
        except TooDivergent:
            await self.mark_too_divergent(h, expected_document_id=expected_document_id)
            raise
        document_id, _size = await self._blob.save_binary_to_storage(
            h.org_id, h.record_group_id, f"branch-{_branch_hash(h.branch)}.json.gz", "gz", "application/gzip", data,
            document_path=document_path(h.record_group_id, h.branch),
        )
        if not document_id:     # save_binary_to_storage answers every failure with (None, None)
            raise BranchDiffStoreError("branch diff was not stored")
        try:
            swapped = await self._swap(h, expected_document_id, {"documentId": document_id, "status": STATUS_READY})
        except BaseException:
            # The swap's answer was lost, so it may have committed or may still commit. Purge only the document the
            # pointer can no longer name: the old one once the pointer names ours, ours once another build won. While the
            # pointer still names the old one, or cannot be read, keep both (garbage at worst, never a pointer to nothing).
            named = await self._named_document(h)
            if named is _UNREADABLE or named == expected_document_id:
                unnamed = None
            else:
                unnamed = expected_document_id if named == document_id else document_id
            if unnamed:
                await self._purge_quietly(h.org_id, unnamed)
            raise
        if not swapped:
            await self._purge_quietly(h.org_id, document_id)
            raise PointerMoved(pointer_key(h.org_id, h.record_group_id, h.branch))
        if expected_document_id:
            await self._purge_quietly(h.org_id, expected_document_id)
        return document_id

    async def mark_too_divergent(self, header: DiffHeader, *, expected_document_id: str | None) -> None:
        """Record that the branch is past the caps, so it is never answered from an older diff; purge that diff."""
        if not await self._swap(header, expected_document_id, {"documentId": None, "status": STATUS_TOO_DIVERGENT}):
            raise PointerMoved(pointer_key(header.org_id, header.record_group_id, header.branch))
        if expected_document_id:
            await self._purge_quietly(header.org_id, expected_document_id)

    async def _swap(self, h: DiffHeader, expected_document_id: str | None, state: dict[str, Any]) -> bool:
        key = pointer_key(h.org_id, h.record_group_id, h.branch)
        fields = {**state, "branchHead": h.branch_head, "mergeBase": h.merge_base,
                  "baseGeneration": h.base_generation, "builtAtMs": h.built_at_ms}
        # ``removing`` set: a remove is under way; only that remove (or its re-run) may touch the row.
        swapped = await self._graph.update_sync_point_if(
            sync_point_key=key, expected={"documentId": expected_document_id, "removing": None},
            sync_point_data=fields, collection=_SYNC_POINTS)
        if not swapped and expected_document_id is None:
            swapped = await self._graph.create_sync_point_if_absent(
                sync_point_key=key, collection=_SYNC_POINTS, sync_point_data={
                    "orgId": h.org_id, "connectorId": h.connector_id, "syncDataPointType": SYNC_POINT_TYPE,
                    "branch": h.branch, "keepOnFullSync": True, **fields})
        return swapped

    async def _named_document(self, h: DiffHeader) -> object:
        try:
            row = await self._graph.get_sync_point(pointer_key(h.org_id, h.record_group_id, h.branch), _SYNC_POINTS,
                                                   raise_on_error=True)
        except Exception as exc:
            _log.warning("code_branch.pointer_unreadable org_id=%s error_class=%s", h.org_id, type(exc).__name__)
            return _UNREADABLE
        return row.get("documentId") if row else None

    async def load(self, org_id: str, record_group_id: str, branch: str) -> BranchDiff | None:
        """The branch's current diff; None when none was published. Unreadable storage or a document of another
        format raises: a branch answer is never the base's by accident."""
        return await self._load(org_id, record_group_id, branch, retry=True)

    async def _load(self, org_id: str, record_group_id: str, branch: str, *, retry: bool) -> BranchDiff | None:
        pointer = await self.read_pointer(org_id, record_group_id, branch)
        if pointer is not None and pointer.get("status") == STATUS_TOO_DIVERGENT and not pointer.get("removing"):
            raise TooDivergent("the branch is past the diff caps")
        document_id = pointer.get("documentId") if pointer else None
        if not document_id:
            return None
        try:
            data = await self._blob.read_binary_from_storage(org_id, document_id, max_bytes=MAX_ARTIFACT_BYTES)
        except Exception:
            # A rebuild may have swapped the pointer and purged this document since it was read: follow the pointer
            # once. An unchanged pointer means the read itself failed, which raises.
            if retry and ((await self.read_pointer(org_id, record_group_id, branch)) or {}).get("documentId") != document_id:
                return await self._load(org_id, record_group_id, branch, retry=False)
            raise
        diff = decode(data)
        h = diff.header
        if (h.org_id, h.record_group_id, h.branch) != (org_id, record_group_id, branch):
            raise BranchDiffFormatError("stored diff is of another repo or branch")
        return diff

    async def remove(self, org_id: str, record_group_id: str, branch: str) -> None:
        """Stop serving the branch, then purge its document (a branch deleted upstream may have held a secret).

        Callers run one remove of a branch at a time: the row delete is by key, so an older remove finishing after a newer
        one and a fresh publish would delete the fresh pointer (its document then unnamed garbage)."""
        pointer = await self.read_pointer(org_id, record_group_id, branch)
        if pointer is None:
            return
        key, document_id = pointer_key(org_id, record_group_id, branch), pointer.get("documentId")
        # The retired id is kept until the purge lands, so a remove that failed after the swap is finished by the next one.
        # The swap runs even with no document: ``removing`` makes every publish refuse the row until it is deleted, so a
        # first build racing this remove can never point the row at a document the delete below would orphan.
        retired = document_id or pointer.get("retiredDocumentId")
        if not await self._graph.update_sync_point_if(
                sync_point_key=key, expected={"documentId": document_id},
                sync_point_data={"documentId": None, "retiredDocumentId": retired, "removing": True},
                collection=_SYNC_POINTS):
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
