"""Erasing artifacts (E7): a deleted conversation's, and drafts a cancelled task discarded (T5).

Each artifact's stored bytes go first (every version, through Node storage's
purge), then its graph nodes and edges. A crash in between leaves the graph
nodes, so the next call finds the artifact again, purges an already-absent
document (no error) and deletes the nodes: every call is idempotent and the
caller repeats it until nothing remains.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import org_of
from app.models.entities import (
    ARTIFACT_VERSION_RUN_KEY,
    ArtifactType,
    LifecycleStatus,
    RecordType,
    deserialize_artifact_versions,
)

from .lineage import every_source, parse_provenance
from .registry import DRAFT_DISCARDED_REASON

if TYPE_CHECKING:
    from collections.abc import Callable

    from .models import ArtifactProvenance

logger = logging.getLogger(__name__)

ERASE_PAGE = 50

__all__ = ["ERASE_PAGE", "ArtifactErasureReport", "ArtifactEraser", "ArtifactRedactionReport", "BlobPurger"]


class BlobPurger(Protocol):
    async def purge_document(self, org_id: str, document_id: str) -> int:
        """How many documents this call removed: 0 when it was already gone."""
        ...


@dataclass(frozen=True)
class ArtifactErasureReport:
    artifacts: int
    blobs: int
    remaining: bool


@dataclass(frozen=True)
class ArtifactRedactionReport:
    artifacts: int
    blobs: int
    # The last artifact key this page looked at, where the next page starts; None once every one was looked at.
    next: str | None


def _derived_from(document: dict[str, Any], record_ids: frozenset[str], run_ids: frozenset[str]) -> bool:
    """Whether a version came from a deleted record, or from a run that read one: its provenance names the record or
    the run, or its version or the artifact names the run. A copy carries its source's provenance, so it matches too."""
    if run_ids and (document.get("runId") in run_ids or any(
        v.get(ARTIFACT_VERSION_RUN_KEY) in run_ids for v in deserialize_artifact_versions(document.get("versions"))
    )):
        return True
    # A report names every record in it, also where what it was made from counts as not known.
    named = every_source if document.get("artifactType") == ArtifactType.DASHBOARD_SNAPSHOT.value else _sources
    for entry in parse_provenance(str(_key(document) or ""), document.get("provenance")):
        if entry.run_id in run_ids or record_ids.intersection(named(entry)):
            return True
    return False


def _sources(entry: ArtifactProvenance) -> frozenset[str]:
    return frozenset(entry.source_record_ids or ())


def _key(document: dict[str, Any]) -> str | None:
    key = document.get("_key") or document.get("id")
    return str(key) if key else None


class ArtifactEraser:
    def __init__(self, graph_provider: Any, blobs: BlobPurger, *, page: int = ERASE_PAGE) -> None:  # noqa: ANN401 - IGraphDBProvider
        self._graph = graph_provider
        self._blobs = blobs
        self._page = page

    async def erase_conversation(self, org_id: str, conversation_id: str) -> ArtifactErasureReport:
        """Up to one page of the conversation's artifacts; `remaining` while more exist."""
        documents = await self._graph.get_documents_paginated(
            CollectionNames.ARTIFACTS.value,
            skip=0,
            limit=self._page + 1,
            filters={"orgId": org_id, "conversationId": conversation_id},
            sort_field="_key",
            raise_on_error=True,
        )
        keys = [key for key in map(_key, documents[: self._page]) if key is not None]
        artifacts, blobs = await self._erase(org_id, keys)
        return ArtifactErasureReport(artifacts, blobs, remaining=len(documents) > self._page)

    async def erase_one(self, org_id: str, artifact_id: str) -> bool:
        """One artifact of the org, stored bytes and graph. ``False``: it is another organisation's, and stays."""
        artifacts, _ = await self._erase(org_id, [artifact_id])
        return artifacts == 1

    async def collect_discarded(self, org_id: str, before_ms: int) -> ArtifactErasureReport:
        """Drafts discarded before `before_ms`; one stamped later waits for a later pass."""
        records = await self._graph.get_documents_paginated(
            CollectionNames.RECORDS.value,
            skip=0,
            limit=self._page,
            filters={"orgId": org_id, "reason": DRAFT_DISCARDED_REASON},
            sort_field="_key",
            raise_on_error=True,
        )
        # The discard is the last write to a draft's record, so its update time is the discard time.
        due = [
            key
            for record in records
            if (key := _key(record)) is not None and int(record.get("updatedAtTimestamp") or 0) < before_ms
        ]
        artifacts, blobs = await self._erase(org_id, due)
        return ArtifactErasureReport(artifacts, blobs, remaining=len(records) == self._page and len(due) == len(records))

    async def erase_org(self, org_id: str) -> ArtifactErasureReport:
        """Up to one page of every artifact the org holds, whatever its conversation (CLEANUP-G1).

        Records first, by the ``ARTIFACT`` record type, then any artifact node a crash left without its record.
        """
        records = await self._graph.get_documents_paginated(
            CollectionNames.RECORDS.value,
            skip=0,
            limit=self._page + 1,
            filters={"orgId": org_id, "recordType": RecordType.ARTIFACT.value},
            sort_field="_key",
            raise_on_error=True,
        )
        if records:
            keys = [key for key in map(_key, records[: self._page]) if key is not None]
            artifacts, blobs = await self._erase(org_id, keys)
            return ArtifactErasureReport(artifacts, blobs, remaining=True)
        orphans = await self._graph.get_documents_paginated(
            CollectionNames.ARTIFACTS.value,
            skip=0,
            limit=self._page + 1,
            filters={"orgId": org_id},
            sort_field="_key",
            raise_on_error=True,
        )
        keys = [key for key in map(_key, orphans[: self._page]) if key is not None]
        if keys:
            await self._graph.delete_nodes_and_edges(keys, CollectionNames.ARTIFACTS.value)
        return ArtifactErasureReport(len(keys), 0, remaining=len(orphans) > self._page)

    async def erase_owned_by(
        self, org_id: str, user_key: str, *, stays: Callable[[str], bool] = lambda _conversation: False,
    ) -> ArtifactErasureReport:
        """Up to one page of the artifacts a deleted user owns, but for those made in a conversation that ``stays``;
        `remaining` while more exist."""
        # shortcut: reads every permission edge of the user to find the OWNER ones on artifact records; a store-side
        # filter would be cheaper for a user with many record permissions, add one if purges get slow.
        edges = await self._graph.get_edges_from_node(
            f"{CollectionNames.USERS.value}/{user_key}", CollectionNames.PERMISSION.value, raise_on_error=True,
        )
        owned: list[str] = []
        for edge in edges or []:
            to = str(edge.get("_to") or "")
            collection, _, key = to.partition("/")
            if edge.get("role") != "OWNER" or collection != CollectionNames.RECORDS.value or not key:
                continue
            record = await self._graph.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True)
            if record is not None and record.get("recordType") == RecordType.ARTIFACT.value:
                # A failed read raises: an artifact whose conversation is not known would be erased.
                artifact = await self._graph.get_document(key, CollectionNames.ARTIFACTS.value, raise_on_error=True)
                conversation = (artifact or {}).get("conversationId")
                if conversation and stays(str(conversation)):
                    continue
                owned.append(key)
                if len(owned) > self._page:
                    break
        artifacts, blobs = await self._erase(org_id, owned[: self._page])
        return ArtifactErasureReport(artifacts, blobs, remaining=len(owned) > self._page)

    async def redact_records(
        self, org_id: str, record_ids: list[str], run_ids: list[str], *, after: str | None = None,
    ) -> ArtifactRedactionReport:
        """One page of the org's artifacts, in key order after ``after`` (an artifact deleted meanwhile moves no
        other one past the cursor): each one made from a deleted record, or by a run that read
        one, loses its stored bytes (every version) and stays as a tombstone (``SOURCE_REMOVED``: id, name, owner and
        versions' numbers, no content). The owner makes it again by running the turn again. Already tombstoned ones
        are passed over, so a call repeats safely; a storage or graph failure raises before the artifact is marked, so
        the caller's retry finds it again."""
        # shortcut: reads every artifact of the org, as no graph store indexes provenance; add a per-record index if
        # an org's artifacts make record deletes slow.
        documents = await self._graph.get_documents_paginated(
            CollectionNames.ARTIFACTS.value,
            limit=self._page + 1,
            filters={"orgId": org_id},
            sort_field="_key",
            after_key=after,
            raise_on_error=True,
        )
        records, runs = frozenset(record_ids), frozenset(run_ids)
        artifacts = blobs = 0
        for document in documents[: self._page]:
            key = _key(document)
            if (
                key is None
                or document.get("lifecycleStatus") == LifecycleStatus.SOURCE_REMOVED.value
                or not _derived_from(document, records, runs)
            ):
                continue
            # A failed read raises: an outage is not a missing record, whose storage document would then never be purged.
            record: dict[str, Any] | None = await self._graph.get_document(
                key, CollectionNames.RECORDS.value, raise_on_error=True,
            )
            if record is not None and org_of(record) != org_id:
                logger.warning("artifacts.redact_refused reason=foreign_org artifact=%s", key)
                continue
            blobs += await self._take_content(org_id, key, record)
            artifacts += 1
        more = len(documents) > self._page
        return ArtifactRedactionReport(artifacts, blobs, next=_key(documents[self._page - 1]) if more else None)

    async def take_content(self, org_id: str, artifact_id: str) -> bool:
        """What `redact_records` does to an artifact made from a deleted record, for one that is known to be; False for one
        that is not the org's."""
        record = await self._graph.get_document(artifact_id, CollectionNames.RECORDS.value, raise_on_error=True)
        if record is not None and org_of(record) != org_id:
            logger.warning("artifacts.redact_refused reason=foreign_org artifact=%s", artifact_id)
            return False
        _ = await self._take_content(org_id, artifact_id, record)
        return True

    async def _take_content(self, org_id: str, key: str, record: dict[str, Any] | None) -> int:
        document_id = str((record or {}).get("externalRecordId") or "")
        purged = bool(document_id and await self._blobs.purge_document(org_id, document_id))
        await self._graph.update_node(
            key, CollectionNames.ARTIFACTS.value,
            {"lifecycleStatus": LifecycleStatus.SOURCE_REMOVED.value, "sizeInBytes": 0, "contentHash": None},
        )
        return int(purged)

    async def _erase(self, org_id: str, keys: list[str]) -> tuple[int, int]:
        artifacts = blobs = 0
        for key in keys:
            # A failed read raises, as in `redact_records`: the stored bytes are found only through the record.
            record: dict[str, Any] | None = await self._graph.get_document(
                key, CollectionNames.RECORDS.value, raise_on_error=True,
            )
            if record is not None and org_of(record) != org_id:
                logger.warning("artifacts.erase_refused reason=foreign_org artifact=%s", key)
                continue
            document_id = str((record or {}).get("externalRecordId") or "")
            if document_id and await self._blobs.purge_document(org_id, document_id):
                blobs += 1
            await self._graph.delete_nodes_and_edges([key], CollectionNames.RECORDS.value)
            await self._graph.delete_nodes_and_edges([key], CollectionNames.ARTIFACTS.value)
            artifacts += 1
        return artifacts, blobs
