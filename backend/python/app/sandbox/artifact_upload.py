"""Shared artifact upload utilities for sandbox toolsets.

Provides reusable functions for uploading sandbox-produced artifacts
to blob storage, creating ArtifactRecords in ArangoDB with permission
edges, and registering them as background conversation tasks.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from app.config.constants.arangodb import SUPPORTED_CODE_FILE_EXTENSIONS, Connectors
from app.models.entities import ArtifactType
from app.sandbox.models import ArtifactOutput, ExecutionResult
from app.sandbox.roots import sandbox_roots
from app.utils.conversation_tasks import _rows_to_csv_bytes, register_task

if TYPE_CHECKING:
    from app.modules.agents.context.told_files import ToldFiles

logger = logging.getLogger(__name__)

# Hard cap on any single artifact's size when uploaded through the sandbox
# pipeline. A malicious (or runaway) sandbox script can trivially create a
# huge file; we must never slurp it into memory. 25 MiB is generous enough
# for real outputs (multi-page PDFs, large CSVs, PPTX with images) while
# still bounding the backend's exposure.
MAX_ARTIFACT_BYTES = 25 * 1024 * 1024

MIME_TO_ARTIFACT_TYPE: dict[str, ArtifactType] = {
    "image/png": ArtifactType.IMAGE,
    "image/jpeg": ArtifactType.IMAGE,
    "image/gif": ArtifactType.IMAGE,
    "image/svg+xml": ArtifactType.IMAGE,
    "image/webp": ArtifactType.IMAGE,
    "application/pdf": ArtifactType.DOCUMENT,
    "text/csv": ArtifactType.SPREADSHEET,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ArtifactType.SPREADSHEET,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ArtifactType.DOCUMENT,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ArtifactType.PRESENTATION,
    "text/html": ArtifactType.DOCUMENT,
    "text/markdown": ArtifactType.DOCUMENT,
    "application/json": ArtifactType.DATA_FILE,
}


# Source files go by extension: their MIME guesses are unreliable
# (`mimetypes` reads ".ts" as an MPEG stream or a Qt translation file).
# HTML and Markdown stay DOCUMENT through their MIME.
CODE_FILE_EXTENSIONS = frozenset(SUPPORTED_CODE_FILE_EXTENSIONS - {"html", "htm", "md"})


def infer_artifact_type(mime_type: str, file_name: str = "") -> ArtifactType:
    if os.path.splitext(file_name)[1].lower().lstrip(".") in CODE_FILE_EXTENSIONS:
        return ArtifactType.CODE
    return MIME_TO_ARTIFACT_TYPE.get(mime_type, ArtifactType.OTHER)


async def _record_provenance(graph_provider: Any, artifact_id: str, provenance: Any) -> None:  # noqa: ANN401
    """Version 1 of a record `create_artifact_record` just made."""
    if provenance is None:
        return
    from app.agents.agent_loop.artifact_provenance import record_output_provenance
    from app.services.artifact_registry import ArtifactRegistryService

    await record_output_provenance(
        ArtifactRegistryService(graph_provider, blob_store=None), artifact_id, 1, provenance,
    )


async def create_artifact_record(
    *,
    graph_provider: Any,
    document_id: str,
    file_name: str,
    mime_type: str,
    size_bytes: int,
    org_id: str,
    user_id: str,
    conversation_id: str,
    run_id: str | None = None,
    connector_name: Connectors = Connectors.CODING_SANDBOX,
    source_tool: str | None = None,
    content_hash: str | None = None,
) -> str:
    """Create an ArtifactRecord in ArangoDB with permission edges, for a
    blob the caller already uploaded elsewhere (e.g. `database_sandbox.py`'s
    CSV export).

    Thin wrapper over `ArtifactRegistryService.register_existing` (see
    `app/services/artifact_registry/`) — kept as a free function with this
    EXACT signature so every existing call site keeps working unchanged
    while the actual record/permission-edge writes flow through the same
    single registry every other artifact producer now uses.

    Returns the record ID (``_key``) of the created record.
    """
    from app.services.artifact_registry import Actor, ArtifactRegistryService

    registry = ArtifactRegistryService(graph_provider, blob_store=None)
    actor = Actor(org_id=org_id, user_id=user_id, run_id=run_id)
    metadata = await registry.register_existing(
        actor=actor,
        document_id=document_id,
        name=file_name,
        artifact_type=infer_artifact_type(mime_type, file_name),
        mime_type=mime_type,
        size_bytes=size_bytes,
        conversation_id=conversation_id,
        connector_name=connector_name,
        source_tool=source_tool,
        content_hash=content_hash,
    )
    logger.info(
        "Created ArtifactRecord %s for document %s (user=%s, conversation=%s)",
        metadata.artifact_id, document_id, user_id, conversation_id,
    )
    return metadata.artifact_id


async def save_query_result_csv(
    *,
    blob_store: Any,
    graph_provider: Any,
    org_id: str,
    user_id: str | None,
    conversation_id: str,
    columns: list[str],
    rows: list[tuple],
    file_name: str,
    source_tool: str,
    provenance: Any = None,  # noqa: ANN401 - ArtifactProvenance
    run_id: str | None = None,
) -> dict[str, Any] | None:
    """Store a SQL tool's full result as a CSV artifact record of the conversation.

    ``provenance`` is stored for the record when given; without it the export's
    sources are unknown and a shared viewer does not see it (SS0).

    With a user and graph, this writes what `VersionManager.create` writes —
    a version-enabled blob plus the record/artifact/OWNER-edge triple — so the
    CSV is downloaded through the permission-checked record stream, follows the
    conversation when it is shared, and can take new versions like any other
    artifact. It skips the registry's size cap on purpose: a query export is
    not a sandbox artifact. Without them it falls back to an unregistered
    upload, which only cloud storage can link to (by signed URL).

    An export left with neither a record nor a signed URL counts as failed.

    Returns a conversation-task result (``{"type": "artifacts", ...}``), or
    ``None`` on failure.
    """
    from app.services.artifact_registry.versioning import compute_content_hash

    try:
        csv_bytes = _rows_to_csv_bytes(columns, rows)
        registrable = bool(user_id and graph_provider)
        if registrable:
            upload_info = await blob_store.save_versioned_artifact_to_storage(
                org_id=org_id,
                conversation_id=conversation_id,
                file_name=file_name,
                file_bytes=csv_bytes,
                content_type="text/csv",
            )
        else:
            upload_info = await blob_store.save_conversation_file_to_storage(
                org_id=org_id,
                conversation_id=conversation_id,
                file_name=file_name,
                file_bytes=csv_bytes,
            )
        entry: dict[str, Any] = {
            **upload_info,
            "mimeType": "text/csv",
            "sizeBytes": len(csv_bytes),
            "artifactType": infer_artifact_type("text/csv").value,
        }
        document_id = upload_info.get("documentId")
        if user_id and graph_provider and document_id:
            try:
                entry["recordId"] = await create_artifact_record(
                    graph_provider=graph_provider,
                    document_id=document_id,
                    file_name=file_name,
                    mime_type="text/csv",
                    size_bytes=len(csv_bytes),
                    org_id=org_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    connector_name=Connectors.DATABASE_SANDBOX,
                    source_tool=source_tool,
                    content_hash=compute_content_hash(csv_bytes),
                )
                entry["version"] = 1
            except Exception:
                logger.exception("Failed to create ArtifactRecord for CSV export %s", file_name)
            else:
                await _record_provenance(graph_provider, entry["recordId"], provenance)
        # Without a record or a signed URL nobody can download it; storage itself
        # has no user-facing route, so report the export as failed.
        if not entry.get("recordId") and not entry.get("signedUrl"):
            logger.warning(
                "CSV export %s for conversation %s has no downloadable link; dropping it",
                file_name, conversation_id,
            )
            return None
        logger.info(
            "CSV export %s saved for conversation %s (%d rows)",
            file_name, conversation_id, len(rows),
        )
        return {"type": "artifacts", "artifacts": [entry]}
    except Exception:
        logger.exception("CSV export failed for conversation %s", conversation_id)
        return None


async def upload_bytes_artifact(
    *,
    file_name: str,
    file_bytes: bytes,
    mime_type: str,
    blob_store: Any,
    org_id: str,
    conversation_id: str,
    user_id: str | None = None,
    graph_provider: Any = None,
    connector_name: Connectors = Connectors.CODING_SANDBOX,
    source_tool: str | None = None,
    run_id: str | None = None,
    told: ToldFiles | None = None,
) -> dict[str, Any] | None:
    """Upload an in-memory artifact (already produced bytes) to blob storage.

    When ``user_id`` and ``graph_provider`` are provided, routes through
    `ArtifactRegistryService.register_output` (see
    `app/services/artifact_registry/`) instead of the old flat, always-new,
    never-versioned upload — a call with a file name that already exists as
    an artifact in this conversation now bumps that artifact's version
    instead of creating a disconnected duplicate (this is a semantic
    upgrade for every existing caller — `image_generator`/`database_sandbox`
    — with no call-site change). Without both, falls back to a plain,
    unregistered blob upload exactly as before (used by tests/callers with
    no graph access).

    Returns the upload-info dict (``fileName``, ``documentId``,
    ``downloadUrl``, ``mimeType``, ``sizeBytes``, optional ``recordId``/
    ``version``), or ``None`` on failure (including when ``file_bytes``
    exceeds ``MAX_ARTIFACT_BYTES``).
    """
    if len(file_bytes) > MAX_ARTIFACT_BYTES:
        logger.warning(
            "Refusing to upload in-memory artifact %s: size %d exceeds cap %d",
            file_name, len(file_bytes), MAX_ARTIFACT_BYTES,
        )
        return None

    if user_id and graph_provider:
        from app.services.artifact_registry import Actor, ArtifactRegistryService

        registry = ArtifactRegistryService(graph_provider, blob_store)
        actor = Actor(org_id=org_id, user_id=user_id, run_id=run_id)
        try:
            metadata, version = await registry.register_output(
                actor=actor,
                name=file_name,
                artifact_type=infer_artifact_type(mime_type, file_name),
                mime_type=mime_type,
                content=file_bytes,
                conversation_id=conversation_id,
                source_tool=source_tool,
                connector_name=connector_name,
                told=told,
            )
        except Exception:
            logger.exception("Failed to register artifact %s via registry", file_name)
            return None

        result_entry: dict[str, Any] = {
            "documentId": metadata.document_id,
            "fileName": metadata.name,
            "mimeType": metadata.mime_type,
            "sizeBytes": metadata.size_bytes,
            "recordId": metadata.artifact_id,
            "version": metadata.version,
            "artifactType": metadata.artifact_type.value,
        }
        if version is not None and version.deduplicated:
            result_entry["deduplicated"] = True
        try:
            result_entry["downloadUrl"] = await registry.get_download_url(actor=actor, artifact_id=metadata.artifact_id)
        except Exception:
            logger.warning("Failed to obtain download URL for artifact %s", metadata.artifact_id, exc_info=True)
        return result_entry

    # No graph access — plain, unregistered blob upload (legacy behavior).
    try:
        upload_info = await blob_store.save_conversation_file_to_storage(
            org_id=org_id,
            conversation_id=conversation_id,
            file_name=file_name,
            file_bytes=file_bytes,
            content_type=mime_type,
        )
    except Exception:
        logger.exception("Failed to save bytes artifact %s to blob", file_name)
        return None

    return {
        **upload_info,
        "mimeType": mime_type,
        "sizeBytes": len(file_bytes),
    }


async def upload_artifacts_to_blob(
    artifacts: list[ArtifactOutput],
    *,
    blob_store: Any,
    org_id: str,
    conversation_id: str,
    user_id: str | None = None,
    graph_provider: Any = None,
    connector_name: Connectors = Connectors.CODING_SANDBOX,
    source_tool: str | None = None,
    provenance: Any = None,  # noqa: ANN401 - ArtifactProvenance
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Upload a list of ArtifactOutput files to blob storage.

    When ``user_id`` and ``graph_provider`` are provided, also creates
    ArtifactRecords in ArangoDB with permission edges, and stores
    ``provenance`` for each (SS0: without it a shared viewer never sees them).

    Returns a list of upload info dicts, each containing
    ``fileName``, ``mimeType``, ``sizeBytes``, ``signedUrl``/``downloadUrl``,
    and optionally ``recordId``.
    """
    uploaded: list[dict[str, Any]] = []

    for artifact in artifacts:
        try:
            file_bytes = _read_file_bytes(artifact.file_path)
            if file_bytes is None:
                continue

            upload_info = await blob_store.save_conversation_file_to_storage(
                org_id=org_id,
                conversation_id=conversation_id,
                file_name=artifact.file_name,
                file_bytes=file_bytes,
                content_type=artifact.mime_type,
            )

            result_entry: dict[str, Any] = {
                **upload_info,
                "mimeType": artifact.mime_type,
                "sizeBytes": artifact.size_bytes,
                "artifactType": infer_artifact_type(artifact.mime_type, artifact.file_name).value,
            }

            if user_id and graph_provider:
                document_id = upload_info.get("documentId", "")
                if document_id:
                    try:
                        record_id = await create_artifact_record(
                            graph_provider=graph_provider,
                            document_id=document_id,
                            file_name=artifact.file_name,
                            mime_type=artifact.mime_type,
                            size_bytes=artifact.size_bytes,
                            org_id=org_id,
                            user_id=user_id,
                            conversation_id=conversation_id,
                            run_id=run_id,
                            connector_name=connector_name,
                            source_tool=source_tool,
                        )
                        result_entry["recordId"] = record_id
                    except Exception:
                        logger.exception(
                            "Failed to create ArtifactRecord for %s", artifact.file_name,
                        )
                    else:
                        await _record_provenance(graph_provider, record_id, provenance)

            uploaded.append(result_entry)
        except Exception:
            logger.exception("Failed to upload artifact %s", artifact.file_name)

    return uploaded


def schedule_artifact_upload_task(
    exec_result: ExecutionResult,
    *,
    blob_store: Any,
    org_id: str,
    conversation_id: str,
    user_id: str | None = None,
    config_service: Any = None,
    graph_provider: Any = None,
    connector_name: Connectors = Connectors.CODING_SANDBOX,
    source_tool: str | None = None,
    provenance: Any = None,  # noqa: ANN401 - ArtifactProvenance
    run_id: str | None = None,
) -> None:
    """Schedule artifact uploads as a background conversation task.

    If ``blob_store`` is None, attempts to create one from ``config_service``
    and ``graph_provider``.
    """
    if not exec_result.artifacts or not conversation_id:
        return

    async def _upload() -> Optional[dict[str, Any]]:
        try:
            store = blob_store
            if store is None and config_service and graph_provider:
                from app.modules.transformers.blob_storage import BlobStorage
                store = BlobStorage(
                    logger=logger,
                    config_service=config_service,
                    graph_provider=graph_provider,
                )
            if store is None:
                logger.warning("No blob store available for artifact upload")
                return None

            results = await upload_artifacts_to_blob(
                exec_result.artifacts,
                blob_store=store,
                org_id=org_id,
                conversation_id=conversation_id,
                user_id=user_id,
                graph_provider=graph_provider,
                connector_name=connector_name,
                source_tool=source_tool,
                provenance=provenance,
                run_id=run_id,
            )
            if results:
                return {"type": "artifacts", "artifacts": results}
        except Exception:
            logger.exception("Background artifact upload failed")
        return None

    task = asyncio.create_task(_upload())
    register_task(conversation_id, task)


def _read_file_bytes(path: str, max_bytes: int = MAX_ARTIFACT_BYTES) -> bytes | None:
    """Read a file, validating it lives under an expected sandbox root.

    The file is streamed in chunks and bailed out if it exceeds ``max_bytes``
    so a malicious sandbox script cannot OOM the backend by producing a huge
    artifact. Returns ``None`` if the file is outside the sandbox roots, not
    readable, or exceeds the size cap.
    """
    # The executors' own roots (R13-ROOT), resolved by the one function they are made from.
    allowed = sandbox_roots()
    if os.path.islink(path):
        # A symlink artifact could point at a host file; realpath containment
        # below catches an outside target, but refuse links outright (SB-5).
        logger.warning("Refusing to read symlinked artifact: %s", path)
        return None

    resolved = os.path.realpath(path)
    if not any(
        resolved.startswith(root + os.sep) or resolved == root
        for root in allowed
    ):
        logger.warning("Refusing to read file outside sandbox roots: %s", path)
        return None

    try:
        # Early reject based on stat() so we never even open a huge file.
        st_size = os.path.getsize(resolved)
        if st_size > max_bytes:
            logger.warning(
                "Artifact %s exceeds size cap (%d > %d bytes); skipping",
                path, st_size, max_bytes,
            )
            return None
    except OSError:
        logger.warning("Could not stat artifact file: %s", path)
        return None

    try:
        # Stream in chunks; double-check the running total in case the file
        # grew between stat() and read() (TOCTOU).
        buf = bytearray()
        with open(resolved, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                if len(buf) + len(chunk) > max_bytes:
                    logger.warning(
                        "Artifact %s grew past size cap during read; skipping",
                        path,
                    )
                    return None
                buf.extend(chunk)
        return bytes(buf)
    except OSError:
        logger.warning("Could not read artifact file: %s", path)
        return None
