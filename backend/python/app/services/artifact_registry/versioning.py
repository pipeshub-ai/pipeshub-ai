"""`VersionManager` — the SINGLE writer for an artifact's blob content +
version bookkeeping across MongoDB (via `BlobStorage`) and the graph DB
(`records`/`artifacts` collections).

Centralizing this fixes the pre-existing divergence risk called out in the
plan: previously nothing guaranteed a blob version bump and a
`record.version` bump happened together. Every write here does
blob-then-graph in that order (never the reverse — an orphaned blob version
with no graph pointer is harmless dead storage; a graph version bump with
no matching blob would serve wrong/missing content) and treats a
post-blob-write graph failure as `PENDING_RECONCILE` rather than silently
losing the update — see `mark_pending_reconcile`/`app/sandbox/artifact_cleanup.py`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from uuid import uuid4

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import (
    ARTIFACT_VERSION_RUN_KEY,
    ArtifactRecord,
    ArtifactType,
    ArtifactVersionWriter,
    ArtifactVisibility,
    LifecycleStatus,
    RecordType,
    deserialize_artifact_versions,
    serialize_artifact_versions,
)
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from app.utils.spool import SpoolHandle
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.engines.durable.inputs import input_name
from harness_core.workspace.safe_names import safe_name

from .access import AccessPolicy, looking_up, refuse_as_it_is
from .lineage import stored_provenance
from .models import Actor, ArtifactMetadata, ArtifactVersion, written_by_service_agent

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .models import ArtifactProvenance


def storage_file_name(name: str) -> str:
    """The file name an artifact's bytes are stored under (SEC-FS-02): its own name when that is one plain file
    name, else the same reduction an input gets (``charts/q3.png`` → ``q3.png``, ``..`` → ``input``). The
    artifact keeps the name it was given; only the storage path is made safe."""
    return name if safe_name(name) else input_name(name)

logger = logging.getLogger(__name__)

__all__ = [
    "VersionManager",
    "VersionConflictError",
    "VersionSyncError",
    "VersionMappingNotFoundError",
    "PENDING_RECONCILE_REASON",
    "PENDING_VERSION_RUN_KEY",
    "complete_pending_version",
    "compute_content_hash",
    "resolve_storage_version",
    "to_metadata",
    "to_metadata_from_docs",
]

# Stashed in `records.reason` when the blob write for a version succeeded
# but the graph-side bookkeeping update failed — `artifact_cleanup.py`'s
# periodic loop scans for this marker and retries the graph update from
# the blob's now-authoritative state. Never surfaced to the model.
PENDING_RECONCILE_REASON = "ARTIFACT_VERSION_PENDING_RECONCILE"
# Kept only with that marker: the run that wrote the version it carries ("" for none, absent when not known), which the
# repair puts in that version's `versions` entry so erasing the run finds the version. Cleared with the marker.
PENDING_VERSION_RUN_KEY = "pendingVersionRunId"


class VersionConflictError(Exception):
    """Raised by `add_version` when the caller's `expected_version` no
    longer matches the artifact's current version — a concurrent writer
    won the race. The caller (a tool) should re-fetch and retry, not
    silently overwrite."""


class VersionSyncError(Exception):
    """Raised when the blob write for a new version succeeded but the
    graph-side version bump failed. The blob content is durable (a new
    version exists in storage) but the artifact record still reports the
    OLD version until reconciliation runs — never reported to the caller
    as success."""


class VersionMappingNotFoundError(Exception):
    """Raised by `resolve_storage_version` when the requested registry
    `version` is neither the artifact's current version nor present in its
    `versions` bookkeeping (pre-migration artifact, or an unknown/future
    version). Callers must treat this as "not found", never fall back to
    serving the wrong bytes."""


class VersionNotStoredError(Exception):
    """Storage's current object isn't the version asked for, and no index holds it. Callers answer it as "not found"."""


def compute_content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


StoredBytes = TypeVar("StoredBytes", bytes, bytes | SpoolHandle)


async def _hash_of(content: bytes | SpoolHandle) -> str:
    """`compute_content_hash`, of a file in the spool too, which is never held whole."""
    return await asyncio.to_thread(content.hash_file) if isinstance(content, SpoolHandle) else compute_content_hash(content)


def version_entry(versions: Any, version: int) -> dict:  # noqa: ANN401 - either stored shape
    """The bookkeeping entry of `version`; empty when there is none."""
    return next((e for e in deserialize_artifact_versions(versions) if e.get("registryVersion") == version), {})


async def read_version(
    *,
    version: int,
    current_version: int,
    index: int | None,
    versions: Any,  # noqa: ANN401 - either stored shape
    content_hash: str | None,
    read: Callable[[int | None], Awaitable[StoredBytes]],
    history: Callable[[], Awaitable[list[dict]]],
) -> StoredBytes:
    """The bytes of `version`, which storage keeps at `index` (`resolve_storage_version`), never another's.

    They are compared with the hash the version was saved with: two bumps at once can write the same index. With no
    index, the current object is all storage names for it, and a later version is written there before the graph knows of it,
    for good when that bump is cut short. So the bytes are given only when they are known to be this version's: by the
    hash the version was saved with (`content_hash` is the artifact's, so the first version's only while `current_version`
    is 1: a later version whose bookkeeping was lost leaves the newest one's there).
    Else the first version is looked for where storage puts it when a second one is written, index 0. A file from before
    hashes were kept is given while storage holds no version after this one: it could never be opened again otherwise.

    `read` gives an index's bytes, None the current object's; `history` storage's own list of versions."""
    entries = deserialize_artifact_versions(versions)
    expected = version_entry(entries, version).get("contentHash") or (
        content_hash if not entries and version == current_version == 1 else None
    )
    content = await read(index)
    if expected and await _hash_of(content) == expected:
        return content
    if index is not None:
        if expected:
            raise VersionNotStoredError(f"Storage does not hold version {version} of this file")
        return content
    # Read after the bytes: a version stored since then is in it.
    stored = await history()
    if not expected and len(stored) <= version:
        return content
    if version == 1 and stored:
        content = await read(0)
        if not expected or await _hash_of(content) == expected:
            return content
    raise VersionNotStoredError(f"Storage does not hold version {version} of this file")


def resolve_storage_version(current_version: int, versions: Any, version: int | None) -> int | None:
    """Map a registry `version` number to the storage layer's
    `versionHistory` index, or `None` to mean "whatever is current" (no
    `?version=`): no version was named, or it is the artifact's current one and
    storage has no index for it yet, as for a file with one version. The current
    version of any other file is read by its index too, so a version written
    after it was checked is never what the read returns. For an artifact, None
    is read only through `read_version`, and never signed.

    Pure/no-I/O so both `ArtifactRegistryService._resolve_storage_version`
    (which fetches `versions` from the graph) and the connectors' stream
    route (which already has an `ArtifactRecord` with `.version`/`.versions`
    in hand from `get_record_by_id`) share ONE mapping decision — see the
    plan's explicit "reuse Phase 2's lookup; do NOT re-implement the
    mapping" note.

    `versions` is accepted in either stored shape (JSON string or native
    list) and normalized here rather than at each call site: callers reach
    this with whatever their record source handed them —
    `strategies.py::BlobBackedContentStrategy` reads it straight off a raw
    graph doc, where it is the serialized string.
    """
    if version is None:
        return None
    for entry in deserialize_artifact_versions(versions):
        if entry.get("registryVersion") == version:
            return entry.get("storageVersion")
    if version == current_version:
        return None
    raise VersionMappingNotFoundError(
        f"Version {version} has no recorded storage mapping (current version is {current_version})"
    )


def recover_storage_version(current_version: int, storage_history_len: int, version: int) -> int | None:
    """Positionally map `version` for an artifact whose `versions`
    bookkeeping is missing — but ONLY when the storage history's length
    proves the layout, so this stays a verified inference rather than the
    guess `resolve_storage_version` deliberately refuses to make.

    Node lazily snapshots an artifact's pre-existing content as
    `versionHistory` index 0 on the very first bump and appends each later
    version, so a COMPLETE history for an artifact at registry version N
    holds exactly N entries and registry version V lives at index V-1. Any
    other length means a bump bypassed `versionHistory` (the
    `upload_next_version` directUpload path) and the positional assumption
    does not hold — return None and let the caller 404 rather than serve
    the wrong bytes.
    """
    if storage_history_len != current_version or not 1 <= version <= current_version:
        return None
    return version - 1


def rebuild_version_bookkeeping(current_version: int, existing: object = None) -> list[dict]:
    """The `versions` list implied by a length-verified storage history.
    Carries only the mapping itself — the per-version hash/size/timestamp
    the original entries would have had are unrecoverable, and nothing
    reads them (`resolve_storage_version` uses registryVersion ->
    storageVersion alone). The run an `existing` entry recorded is kept: who
    may open a version depends on it. So is one kept without an index: the
    storage history doesn't hold that version where its length says."""
    unheld = {
        entry.get("registryVersion"): entry
        for entry in deserialize_artifact_versions(existing)
        if entry.get("contentHash") and entry.get("storageVersion") is None
    }
    runs = {
        entry.get("registryVersion"): entry.get(ARTIFACT_VERSION_RUN_KEY)
        for entry in deserialize_artifact_versions(existing)
        if ARTIFACT_VERSION_RUN_KEY in entry
    }
    return [
        unheld.get(v) or {
            "registryVersion": v,
            "storageVersion": v - 1,
            **({ARTIFACT_VERSION_RUN_KEY: runs[v]} if v in runs else {}),
        }
        for v in range(1, current_version + 1)
    ]


async def recover_and_persist_version_mapping(
    *, graph_provider: Any, blob_store: Any, artifact_id: str, org_id: str,
    document_id: str, current_version: int, version: int,
) -> int | None:
    """Resolve `version` for an artifact that lost its bookkeeping, and
    repair the graph so the next read needs no recovery at all.

    Bookkeeping goes missing when a version bump's blob write succeeds but
    its graph write does not — the artifact keeps working at HEAD while
    every already-rendered card pinning an older version turns into a hard
    404. Persisting is best-effort: a failed repair still serves this
    request, it just leaves the next one to recover again.
    """
    try:
        history = await blob_store.get_document_version_history(org_id, document_id)
    except Exception:
        logger.warning(
            "version recovery: could not read storage history for artifact=%s document=%s",
            artifact_id, document_id, exc_info=True,
        )
        return None

    storage_version = recover_storage_version(current_version, len(history), version)
    if storage_version is None:
        logger.warning(
            "version recovery: refusing to infer a mapping for artifact=%s version=%d — "
            "storage history has %d entries but the artifact is at version %d, so the "
            "1:1 layout cannot be assumed.",
            artifact_id, version, len(history), current_version,
        )
        return None

    logger.warning(
        "version recovery: artifact=%s had no `versions` bookkeeping; reconstructed it "
        "from a %d-entry storage history (version %d -> storage %d). This artifact's "
        "bump lost its graph write — see PENDING_RECONCILE.",
        artifact_id, len(history), version, storage_version,
    )
    try:
        artifact_doc = await graph_provider.get_document(artifact_id, CollectionNames.ARTIFACTS.value)
        rebuilt = rebuild_version_bookkeeping(current_version, (artifact_doc or {}).get("versions"))
        await graph_provider.update_node(
            artifact_id, CollectionNames.ARTIFACTS.value,
            {"versions": serialize_artifact_versions(rebuilt)},
        )
    except Exception:
        logger.warning(
            "version recovery: resolved version %d for artifact=%s but could not persist "
            "the reconstructed bookkeeping", version, artifact_id, exc_info=True,
        )
    return storage_version


async def complete_pending_version(
    *, graph_provider: Any, blob_store: Any, org_id: str, record: dict[str, Any],  # noqa: ANN401 - IGraphDBProvider, BlobStorage
) -> bool:
    """Complete the version bump whose graph write failed after its blob write, on the `records` doc ``record`` that
    carries `PENDING_RECONCILE_REASON`: the `artifacts` doc still shows the old hash, size and bookkeeping, and the blob
    layer's `versionHistory` is the ground truth (the write did happen).

    1. Re-downloads the current bytes and re-hashes them (the graph never got the new hash).
    2. Completes the version the marker carries in `records.version`. A marker written before it carried the version
       leaves the last completed one there instead (version 1, or one recorded at an older storage index), which is then
       bumped by one. Stamps that version's `versions` entry at the latest storage index, replacing any entry a
       cut-short repair left, so a re-run changes nothing. The entry names the run the marker carries
       (`PENDING_VERSION_RUN_KEY`) and the record's type, as `add_version` would have: erasing that run finds it.
    3. Writes the artifact, then clears the marker, each only while what it read is unchanged, so a write that lands in
       between is never overwritten; the marker then stays for a later attempt.

    It completes only the version right after the artifact's newest, at a storage index no other version holds (or that
    version again, where a cut-short repair already mapped it at the latest index). Any other state means the artifact
    moved on without this marker: the marker is cleared, if the record still holds it as read, and the artifact is left
    as it is.

    True once repaired. False when left marked (no storage history yet, or something moved since it was read), or when
    a stale marker was cleared. Raises on a store failure, which leaves the marker.
    """
    artifact_id = str(record.get("_key") or record.get("id"))
    document_id = record.get("externalRecordId")
    # Removed with the marker, and only where the marker carries it: this release writes no new field on a record.
    cleared = {"reason": None, **({PENDING_VERSION_RUN_KEY: None} if PENDING_VERSION_RUN_KEY in record else {})}
    # A failed read raises: an outage is not an artifact that is gone, whose marker would then be dropped.
    artifact_doc = await graph_provider.get_document(artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True)
    if not artifact_doc:
        logger.warning("complete_pending_version: no artifacts doc for %s, clearing stale marker", artifact_id)
        await graph_provider.update_node(artifact_id, CollectionNames.RECORDS.value, cleared)
        return False

    version_history = await blob_store.get_document_version_history(org_id, document_id)
    if not version_history:
        return False

    from app.agents.actions.util.blob_staging import fetch_blob_bytes

    content = await fetch_blob_bytes(org_id=org_id, config_service=blob_store.config_service, storage_document_id=document_id)
    content_hash = compute_content_hash(content)
    storage_version = version_history[-1].get("version")
    # The bytes are the latest index's only if no upload landed while they were fetched.
    fetched_from = await blob_store.get_document_version_history(org_id, document_id)
    if not fetched_from or fetched_from[-1].get("version") != storage_version:
        return False
    versions = deserialize_artifact_versions(artifact_doc.get("versions"))

    new_version = int(record.get("version", 1))
    recorded = {
        r: st for e in versions
        if isinstance(r := e.get("registryVersion"), int) and isinstance(st := e.get("storageVersion"), int)
    }
    # No bump makes version 1, and a version recorded at an older index was completed: the marker did not carry the bump.
    carried = new_version != 1 and recorded.get(new_version, storage_version) == storage_version
    if not carried:
        new_version += 1
    newest = max(recorded, default=1)
    # Versions between: a bump whose artifact write and marker were both lost. Where the history holds one entry per
    # version, its length proves where each lives (as the read path's recovery does); otherwise they stay for that path.
    if newest < new_version - 1 and len(version_history) == new_version and all(st == r - 1 for r, st in recorded.items()):
        # An entry kept without an index stays the only one of its version: that index was found not to hold it.
        named = {e.get("registryVersion") for e in versions}
        versions += [e for e in rebuild_version_bookkeeping(new_version - 1) if e["registryVersion"] not in named]
    again = newest == new_version and recorded[new_version] == storage_version
    # The marker's version is the newest, at an index no other version holds; anything else means the record moved
    # back under a version already completed, which the guarded marker write in add_version no longer does.
    if not (newest < new_version or again) or any(r != new_version and st >= storage_version for r, st in recorded.items()):
        log_event(logger, "artifact_version.marker_cleared", level=logging.ERROR, record_id=artifact_id,
                  outcome="failure")
        await graph_provider.update_node_fields_if_match(
            artifact_id, CollectionNames.RECORDS.value, cleared,
            {"version": record.get("version"), "reason": PENDING_RECONCILE_REASON},
        )
        return False
    # The writer and type as add_version records them (the run present, None for no run, when known): an entry a
    # cut-short repair left keeps its own, else the marker's.
    left = next((e for e in versions if e.get("registryVersion") == new_version), {})
    marked = record.get(PENDING_VERSION_RUN_KEY)
    if ARTIFACT_VERSION_RUN_KEY in left:
        run = {ARTIFACT_VERSION_RUN_KEY: left[ARTIFACT_VERSION_RUN_KEY]}
    else:
        run = {ARTIFACT_VERSION_RUN_KEY: marked or None} if marked is not None else {}
    mime_type = left.get("mimeType") or (record.get("mimeType") if carried else None)
    versions = [e for e in versions if e.get("registryVersion") != new_version]
    versions.append({
        "registryVersion": new_version,
        "storageVersion": storage_version,
        "contentHash": content_hash,
        "sizeBytes": len(content),
        "createdAt": record.get("updatedAtTimestamp"),
        **({"mimeType": mime_type} if mime_type else {}),
        **run,
    })

    if not await graph_provider.update_node_fields_if_match(
        artifact_id, CollectionNames.ARTIFACTS.value,
        {"contentHash": content_hash, "sizeInBytes": len(content), "versions": serialize_artifact_versions(versions),
         **({"mimeType": mime_type} if mime_type else {})},
        {"contentHash": artifact_doc.get("contentHash"), "versions": artifact_doc.get("versions")},
    ):
        logger.warning("complete_pending_version: artifact %s changed while it was repaired, left for a later pass", artifact_id)
        return False
    if not await graph_provider.update_node_fields_if_match(
        artifact_id, CollectionNames.RECORDS.value,
        {"version": new_version, "sizeInBytes": len(content), "md5Checksum": None, "isLatestVersion": True, **cleared},
        {"version": record.get("version"), "reason": PENDING_RECONCILE_REASON},
    ):
        logger.warning("complete_pending_version: record %s changed while it was repaired, left for a later pass", artifact_id)
        return False
    logger.info("complete_pending_version: repaired artifact=%s to version=%d", artifact_id, new_version)
    return True


def _type_for_storage(mime_type: str) -> str:
    """Storage takes the types of its table and no other. A type of our own says by its ending what it is written in."""
    return "application/json" if mime_type.startswith("application/vnd.pipeshub.") and mime_type.endswith("+json") else mime_type


# Reports of dashboards lie in a folder of their own in storage, so that a file no report leads to can be found there. Storage
# lists what lies below a folder and not what lies in it, so they are one further down and nothing else is listed with them.
REPORTS_FOLDER = "dashboards/reports/files"


class VersionManager:
    def __init__(self, graph_provider: Any, blob_store: Any, access_policy: AccessPolicy) -> None:
        self._graph_provider = graph_provider
        self._blob_store = blob_store
        self._access = access_policy

    async def create(
        self,
        *,
        actor: Actor,
        name: str,
        artifact_type: ArtifactType,
        mime_type: str,
        content: bytes,
        conversation_id: str | None,
        description: str = "",
        logical_name: str | None = None,
        source_tool: str | None = None,
        is_temporary: bool = False,
        visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE,
        connector_name: Connectors = Connectors.CODING_SANDBOX,
        result_schema: dict | None = None,
        artifact_id: str | None = None,
        lifecycle_status: LifecycleStatus = LifecycleStatus.PUBLISHED,
        provenance: ArtifactProvenance | None = None,
    ) -> ArtifactMetadata:
        """Create a brand-new, version-1 artifact: blob doc (version-enabled)
        + `records`/`artifacts` graph docs + owner permission edge, all
        written together so a partial failure never leaves an orphaned
        permission-less record. `provenance` is stored as it is with the
        artifact's own document, for one that may at no moment be without it:
        such an artifact is written whole or not at all, its bytes included."""
        content_hash = compute_content_hash(content)
        upload_info = await self._blob_store.save_versioned_artifact_to_storage(
            org_id=actor.org_id,
            conversation_id=conversation_id or (REPORTS_FOLDER if artifact_type is ArtifactType.DASHBOARD_SNAPSHOT else "unscoped"),
            file_name=storage_file_name(name),
            file_bytes=content,
            content_type=_type_for_storage(mime_type),
        )
        document_id = upload_info.get("documentId")
        if not document_id:
            raise VersionSyncError(f"Blob upload for artifact {name!r} returned no documentId")

        artifact_id = artifact_id or str(uuid4())
        now = get_epoch_timestamp_in_ms()
        record = ArtifactRecord(
            id=artifact_id,
            org_id=actor.org_id,
            record_name=name,
            record_type=RecordType.ARTIFACT,
            external_record_id=str(document_id),
            version=1,
            origin=OriginTypes.UPLOAD,
            connector_name=connector_name,
            connector_id=f"{connector_name.value.lower()}_{actor.org_id}",
            mime_type=mime_type,
            size_in_bytes=len(content),
            created_at=now,
            updated_at=now,
            indexing_status="NOT_STARTED",
            extraction_status="NOT_STARTED",
            preview_renderable=True,
            hide_weburl=True,
            artifact_type=artifact_type,
            lifecycle_status=lifecycle_status,
            source_tool=source_tool,
            conversation_id=conversation_id,
            run_id=actor.run_id,
            service_agent_run=written_by_service_agent(actor),
            is_temporary=is_temporary,
            visibility=visibility,
            logical_name=logical_name or name,
            content_hash=content_hash,
            result_schema=result_schema,
            versions=[] if (index := upload_info.get("storageVersion")) is None else [self._first_version_entry(
                1, index, content_hash, len(content), now, mime_type, actor.run_id,
            )],
        )

        try:
            permission_edge = await self._access.grant_owner_permission(actor, artifact_id, now=now)
            is_of_type_edge = {
                "from_id": artifact_id,
                "from_collection": CollectionNames.RECORDS.value,
                "to_id": artifact_id,
                "to_collection": CollectionNames.ARTIFACTS.value,
                "createdAtTimestamp": now,
                "updatedAtTimestamp": now,
            }

            made_from = {} if provenance is None else {"provenance": stored_provenance([provenance])}
            written = [
                await self._graph_provider.batch_upsert_nodes([record.to_arango_base_record()], CollectionNames.RECORDS.value),
                await self._graph_provider.batch_upsert_nodes(
                    [{**record.to_arango_artifact_record(), **made_from}], CollectionNames.ARTIFACTS.value,
                ),
                await self._graph_provider.batch_create_edges([permission_edge], CollectionNames.PERMISSION.value),
                await self._graph_provider.batch_create_edges([is_of_type_edge], CollectionNames.IS_OF_TYPE.value),
            ]
            if provenance is not None and False in written:
                raise VersionSyncError("a graph write of a new artifact was refused")
        except BaseException:
            if provenance is not None:
                await self._take_back(actor, artifact_id, str(document_id))
            raise

        logger.info(
            "Created artifact %s (name=%r type=%s conversation=%s user=%s)",
            artifact_id, name, artifact_type.value, conversation_id, actor.user_id,
        )
        return to_metadata(record, document_id=str(document_id))

    async def _take_back(self, actor: Actor, artifact_id: str, document_id: str) -> None:
        """What `create` wrote before it failed. Never raises. The bytes first: the graph is likely down, and once its nodes
        are gone nothing leads to the bytes, so where these can't go the nodes stay."""

        async def nodes() -> None:
            try:
                for collection in (CollectionNames.RECORDS.value, CollectionNames.ARTIFACTS.value):
                    await self._graph_provider.delete_nodes_and_edges([artifact_id], collection)
            finally:
                # The owner's edge may have been there for a moment, and what they may open been read with it.
                await notify_principals_changed(actor.org_id, user_ids=[actor.user_id])

        for what, undo in (("bytes", lambda: self._blob_store.purge_document(actor.org_id, document_id)), ("nodes", nodes)):
            try:
                await undo()
            except Exception as exc:
                log_failure(logger, "artifacts.not_taken_back", exc, include_error_text=False, artifact_id=artifact_id, what=what)
                return

    async def create_from_existing_document(
        self,
        *,
        actor: Actor,
        document_id: str,
        name: str,
        artifact_type: ArtifactType,
        mime_type: str,
        size_bytes: int,
        conversation_id: str | None,
        description: str = "",
        logical_name: str | None = None,
        source_tool: str | None = None,
        content_hash: str | None = None,
        visibility: ArtifactVisibility = ArtifactVisibility.VISIBLE,
        connector_name: Connectors = Connectors.CODING_SANDBOX,
    ) -> ArtifactMetadata:
        """Register a graph-side artifact record for a blob that was ALREADY
        uploaded elsewhere (e.g. `database_sandbox.py`'s CSV export, which
        calls `BlobStorage.save_conversation_file_to_storage` itself before
        this). Skips the blob write `create()` does — this is the one
        legitimate reason to bypass it, since the bytes are already
        durable — but writes the SAME record/artifact/permission-edge
        triple, so every artifact is queryable/listable through this one
        registry regardless of which producer created it (see plan's
        "unify producers")."""
        artifact_id = str(uuid4())
        now = get_epoch_timestamp_in_ms()
        record = ArtifactRecord(
            id=artifact_id,
            org_id=actor.org_id,
            record_name=name,
            record_type=RecordType.ARTIFACT,
            external_record_id=str(document_id),
            version=1,
            origin=OriginTypes.UPLOAD,
            connector_name=connector_name,
            connector_id=f"{connector_name.value.lower()}_{actor.org_id}",
            mime_type=mime_type,
            size_in_bytes=size_bytes,
            created_at=now,
            updated_at=now,
            indexing_status="NOT_STARTED",
            extraction_status="NOT_STARTED",
            preview_renderable=True,
            hide_weburl=True,
            artifact_type=artifact_type,
            lifecycle_status=LifecycleStatus.PUBLISHED,
            source_tool=source_tool,
            conversation_id=conversation_id,
            run_id=actor.run_id,
            service_agent_run=written_by_service_agent(actor),
            visibility=visibility,
            logical_name=logical_name or name,
            content_hash=content_hash,
        )
        permission_edge = await self._access.grant_owner_permission(actor, artifact_id, now=now)
        is_of_type_edge = {
            "from_id": artifact_id,
            "from_collection": CollectionNames.RECORDS.value,
            "to_id": artifact_id,
            "to_collection": CollectionNames.ARTIFACTS.value,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
        }
        await self._graph_provider.batch_upsert_nodes([record.to_arango_base_record()], CollectionNames.RECORDS.value)
        await self._graph_provider.batch_upsert_nodes([record.to_arango_artifact_record()], CollectionNames.ARTIFACTS.value)
        await self._graph_provider.batch_create_edges([permission_edge], CollectionNames.PERMISSION.value)
        await self._graph_provider.batch_create_edges([is_of_type_edge], CollectionNames.IS_OF_TYPE.value)
        return to_metadata(record, document_id=str(document_id))

    async def add_version(
        self,
        *,
        actor: Actor,
        artifact_id: str,
        content: bytes,
        mime_type: str | None = None,
        expected_version: int | None = None,
        writer: ArtifactVersionWriter | None | Literal["actor"] = "actor",
    ) -> tuple[ArtifactVersion, ArtifactMetadata]:
        """Bump `artifact_id` to a new version, or return the current
        version unchanged (`ArtifactVersion.deduplicated=True`) when
        `content`'s hash matches what's already stored — makes re-running
        the same code idempotent instead of accumulating no-op versions.

        The new version records the run that wrote it: `actor`'s run unless
        `writer` names another (a copy keeps its source version's), or None
        to record none (a copy of a version whose writer was never kept)."""
        if writer == "actor":
            writer = ArtifactVersionWriter(run_id=actor.run_id)
        record = await self._access.authorize_write(actor, artifact_id)
        if record.get("reason") == PENDING_RECONCILE_REASON:
            record = await self._complete_pending(actor, artifact_id, record)
        with looking_up():
            artifact_doc = await self._graph_provider.get_document(
                artifact_id, CollectionNames.ARTIFACTS.value, raise_on_error=True,
            )
        if not artifact_doc:
            from .access import ArtifactNotFoundError
            raise ArtifactNotFoundError(f"Artifact metadata missing for: {artifact_id}")
        refuse_as_it_is(artifact_doc)

        current_version = int(record.get("version", 1))
        if expected_version is not None and expected_version != current_version:
            raise VersionConflictError(
                f"Artifact {artifact_id} is at version {current_version}, "
                f"but caller expected {expected_version} — reload and retry."
            )

        content_hash = compute_content_hash(content)
        effective_mime = mime_type or record.get("mimeType") or "application/octet-stream"
        now = get_epoch_timestamp_in_ms()

        if artifact_doc.get("contentHash") == content_hash:
            version = ArtifactVersion(
                version=current_version, size_bytes=len(content), content_hash=content_hash,
                mime_type=effective_mime, created_at=now, created_by_user_id=actor.user_id,
                deduplicated=True,
            )
            return version, to_metadata_from_docs(record, artifact_doc)

        document_id = record.get("externalRecordId")
        file_name = record.get("recordName") or artifact_doc.get("name") or artifact_id
        upload_result = await self._blob_store.upload_artifact_version(
            org_id=actor.org_id,
            document_id=document_id,
            file_name=storage_file_name(file_name),
            file_bytes=content,
            content_type=effective_mime,
        )

        new_version = current_version + 1
        existing_versions: list[dict] = deserialize_artifact_versions(artifact_doc.get("versions"))
        prior_index = upload_result.get("priorStorageVersion")
        new_versions = self._append_version_bookkeeping(
            existing_versions,
            current_version=current_version,
            new_version=new_version,
            upload_result=upload_result,
            # Only the first bump takes an index storage chose; every later version keeps the one of its own upload.
            held_index=None if existing_versions or prior_index is None else await self._held_index(
                actor.org_id, document_id, current_version, prior_index, artifact_doc.get("contentHash"),
            ),
            prior_content_hash=artifact_doc.get("contentHash"),
            prior_size_bytes=artifact_doc.get("sizeInBytes"),
            prior_created_at=record.get("createdAtTimestamp") or now,
            prior_run_id=artifact_doc.get("runId"),
            prior_mime_type=record.get("mimeType"),
            new_content_hash=content_hash,
            new_size_bytes=len(content),
            new_mime_type=effective_mime,
            new_writer=writer,
            now=now,
        )
        record_update = {"version": new_version, "sizeInBytes": len(content), "updatedAtTimestamp": now,
                         "isLatestVersion": True, "mimeType": effective_mime,
                         # The old bytes' checksum; indexing sets the new one.
                         "md5Checksum": None}
        records_written = False
        try:
            await self._graph_provider.update_node(
                artifact_id, CollectionNames.RECORDS.value, {**record_update, "reason": None},
            )
            records_written = True
            await self._graph_provider.update_node(
                artifact_id, CollectionNames.ARTIFACTS.value,
                {"contentHash": content_hash, "sizeInBytes": len(content), "mimeType": effective_mime,
                 "versions": serialize_artifact_versions(new_versions) if new_versions else None,
                 # Never cleared: a later version still derives from what the agent wrote.
                 **({"serviceAgentRun": True} if written_by_service_agent(actor) else {})},
            )
        except Exception:
            logger.critical(
                "PENDING_RECONCILE: blob version write for artifact=%s document=%s "
                "succeeded (new_version=%d hash=%s) but graph update failed — "
                "artifact_cleanup.py must reconcile this.",
                artifact_id, document_id, new_version, content_hash, exc_info=True,
            )
            try:
                # The marker carries the version the blob now holds, whichever write failed, so the repair completes
                # this version and never makes another.
                # shortcut: the marker does not write PENDING_VERSION_RUN_KEY yet, so a repaired version's run stays unknown; the
                # record schema accepts the field from this release (expand-then-contract), and the next release writes it here.
                # Only on the record as this bump left it: a later bump that moved it on keeps its version.
                left = {"version": new_version, "reason": None} if records_written else {
                    "version": record.get("version"), "reason": record.get("reason")}
                if not await self._graph_provider.update_node_fields_if_match(
                    artifact_id, CollectionNames.RECORDS.value, {**record_update, "reason": PENDING_RECONCILE_REASON}, left,
                ):
                    log_event(logger, "artifact_version.marker_refused", level=logging.ERROR, record_id=artifact_id,
                              outcome="failure")
            except Exception:
                logger.critical("Failed to even mark artifact %s as PENDING_RECONCILE", artifact_id, exc_info=True)
            raise VersionSyncError(
                f"Version {new_version} was uploaded for artifact {artifact_id} but graph "
                "bookkeeping failed to update — the artifact may report a stale version "
                "until reconciled."
            ) from None

        record = {**record, "version": new_version, "sizeInBytes": len(content), "mimeType": effective_mime}
        artifact_doc = {**artifact_doc, "contentHash": content_hash, "sizeInBytes": len(content),
                         "mimeType": effective_mime,
                         "versions": serialize_artifact_versions(new_versions) if new_versions else None}
        version = ArtifactVersion(
            version=new_version, size_bytes=len(content), content_hash=content_hash,
            mime_type=effective_mime, created_at=now, created_by_user_id=actor.user_id,
        )
        logger.info("Artifact %s bumped to version %d by user=%s", artifact_id, new_version, actor.user_id)
        return version, to_metadata_from_docs(record, artifact_doc)

    async def _complete_pending(self, actor: Actor, artifact_id: str, record: dict[str, Any]) -> dict[str, Any]:
        """The record after completing the bump its marker carries, as the cleanup sweep does. A bump on top of it would
        build on bookkeeping that lacks that version and never complete it; one that cannot be completed yet is refused
        as a conflict, which the caller retries."""
        try:
            await complete_pending_version(
                graph_provider=self._graph_provider, blob_store=self._blob_store, org_id=actor.org_id, record=record,
            )
        except Exception as exc:
            raise VersionConflictError(
                f"Artifact {artifact_id} has a version still being recorded — retry shortly."
            ) from exc
        record = await self._access.authorize_write(actor, artifact_id)
        if record.get("reason") == PENDING_RECONCILE_REASON:
            raise VersionConflictError(f"Artifact {artifact_id} has a version still being recorded — retry shortly.")
        return record

    @staticmethod
    def _first_version_entry(
        version: int, storage_version: int | None, content_hash: str | None, size_bytes: int | None, created_at: int,
        mime_type: str | None, run_id: str | None,
    ) -> dict:
        """The bookkeeping of the version a file had before its first bump. With no index it is read through
        `read_version`, by its hash."""
        return {
            "registryVersion": version,
            "storageVersion": storage_version,
            "contentHash": content_hash,
            "sizeBytes": size_bytes,
            "createdAt": created_at,
            **({"mimeType": mime_type} if mime_type else {}),
            # The only version an artifact can have before its first bump is the one its creating run wrote.
            **({ARTIFACT_VERSION_RUN_KEY: run_id or None} if version == 1 else {}),
        }

    async def _held_index(
        self, org_id: str, document_id: str, version: int, reported: int | None, content_hash: str | None,
    ) -> int | None:
        """The index storage keeps `version` at, the one a file had before its first bump, or None when what it holds
        there isn't that version or can't be read: storage took it from its current object, which a bump cut short
        inside storage had already overwritten. A file from before hashes were kept can't be compared."""
        # The first version is at index 0; what is before the new one is a bump the graph never heard of.
        index = 0 if version == 1 else reported
        if index is None or not content_hash:
            return index
        try:
            if compute_content_hash(await self._blob_store.read_stored_version(org_id, document_id, index)) == content_hash:
                return index
            outcome = "does not hold"
        except Exception:
            outcome = "could not be read for"
            logger.warning("add_version: reading back document=%s failed", document_id, exc_info=True)
        logger.warning("add_version: storage index %d of document=%s %s version %d; kept without an index",
                       index, document_id, outcome, version)
        return None

    @staticmethod
    def _append_version_bookkeeping(
        existing_versions: list[dict],
        *,
        current_version: int,
        new_version: int,
        upload_result: dict[str, Any],
        held_index: int | None,
        prior_content_hash: str | None,
        prior_size_bytes: int | None,
        prior_created_at: int,
        new_content_hash: str,
        new_size_bytes: int,
        now: int,
        prior_run_id: str | None = None,
        new_writer: ArtifactVersionWriter | None = None,
        prior_mime_type: str | None = None,
        new_mime_type: str | None = None,
    ) -> list[dict]:
        """Build the updated `versions` bookkeeping list for one `add_version`
        call. Storage indices come ONLY from `upload_result` (what Node's
        `uploadNextVersionDocument` response actually reported) — never
        computed from `new_version`/`len(existing_versions)`, since Node's
        `versionHistory` numbering is not guaranteed to track the registry's
        1-based version 1:1 (see module docstring).

        Each entry names the run that wrote its version: version 1's is the
        creating run, and `new_writer` None leaves the new version's unnamed,
        so it reads as not known (`artifact_version_writer`)."""
        versions = list(existing_versions)
        storage_version = upload_result.get("storageVersion")
        prior_storage_version = upload_result.get("priorStorageVersion")

        # First-ever bump for this artifact: Node lazily snapshots the
        # pre-existing "current" content as an extra versionHistory entry
        # before writing the new bytes. Backfill version 1's mapping now —
        # it never got one at create() time because no blob version existed
        # yet to point at.
        if not versions and prior_storage_version is not None:
            versions.append(VersionManager._first_version_entry(
                current_version, held_index, prior_content_hash, prior_size_bytes, prior_created_at, prior_mime_type,
                prior_run_id,
            ))
        elif not versions:
            # The backfill above is the ONLY chance to record where version
            # `current_version`'s bytes live, so losing it here makes every
            # later request for that version a hard 404 ("no recorded storage
            # mapping") even though the card for it is still on screen.
            logger.warning(
                "add_version: no priorStorageVersion reported on the first bump of an "
                "artifact — registryVersion=%d is now unreachable; check Node's "
                "uploadNextVersionDocument response for a missing versionHistory.",
                current_version,
            )

        if storage_version is not None:
            versions.append({
                "registryVersion": new_version,
                "storageVersion": storage_version,
                "contentHash": new_content_hash,
                "sizeBytes": new_size_bytes,
                "createdAt": now,
                **({"mimeType": new_mime_type} if new_mime_type else {}),
                **({ARTIFACT_VERSION_RUN_KEY: new_writer.run_id} if new_writer is not None else {}),
            })
        else:
            logger.warning(
                "add_version: no storageVersion reported for registryVersion=%d — "
                "version-pinned retrieval for this version will fall back to latest.",
                new_version,
            )
        return versions


def to_metadata(record: ArtifactRecord, *, document_id: str) -> ArtifactMetadata:
    return ArtifactMetadata(
        artifact_id=record.id,
        org_id=record.org_id,
        conversation_id=record.conversation_id,
        run_id=record.run_id,
        name=record.record_name,
        logical_name=record.logical_name or record.record_name,
        artifact_type=record.artifact_type,
        mime_type=record.mime_type,
        description=record.description,
        lifecycle_status=record.lifecycle_status,
        version=record.version,
        size_bytes=record.size_in_bytes or 0,
        content_hash=record.content_hash,
        source_tool=record.source_tool,
        document_id=document_id,
        result_schema=record.result_schema,
        is_temporary=record.is_temporary,
        visibility=record.visibility,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def to_metadata_from_docs(record: dict[str, Any], artifact_doc: dict[str, Any]) -> ArtifactMetadata:
    _, ext = os.path.splitext(record.get("recordName") or "")
    visibility_raw = artifact_doc.get("visibility")
    try:
        visibility = ArtifactVisibility(visibility_raw) if visibility_raw else ArtifactVisibility.VISIBLE
    except ValueError:
        visibility = ArtifactVisibility.VISIBLE
    return ArtifactMetadata(
        artifact_id=record.get("id") or record.get("_key"),
        org_id=record.get("orgId"),
        conversation_id=artifact_doc.get("conversationId"),
        run_id=artifact_doc.get("runId"),
        name=record.get("recordName"),
        logical_name=artifact_doc.get("logicalName") or record.get("recordName"),
        artifact_type=ArtifactType(artifact_doc.get("artifactType") or ArtifactType.OTHER.value),
        mime_type=record.get("mimeType") or "application/octet-stream",
        description=artifact_doc.get("description") or "",
        lifecycle_status=LifecycleStatus(artifact_doc.get("lifecycleStatus") or LifecycleStatus.PUBLISHED.value),
        version=record.get("version", 1),
        size_bytes=record.get("sizeInBytes") or 0,
        content_hash=artifact_doc.get("contentHash"),
        source_tool=artifact_doc.get("sourceTool"),
        document_id=record.get("externalRecordId"),
        result_schema=artifact_doc.get("resultSchema"),
        is_temporary=bool(artifact_doc.get("isTemporary", False)),
        visibility=visibility,
        created_at=record.get("createdAtTimestamp"),
        updated_at=record.get("updatedAtTimestamp"),
    )
