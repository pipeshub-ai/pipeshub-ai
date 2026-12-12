"""The layered copy of a scanned PDF, kept so the viewer can select, copy and search its text.

The copy is a storage document filed beside the record's processed copy, at ``records/<virtual record id>``, so the
purge of the virtual record (record, connector and collection deletes, a re-index onto new content) removes it with
the rest. The record names it in two internal fields: the document and the content revision it was made from. The
stream route serves it, after its access checks, only while that revision is still the record's; a run that makes
no layer for the revision (another OCR engine, a cloud mode) takes the name off the record and purges the copy.

Nothing here may fail a record: storing or reading the copy is best effort, and the original is served without it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.utils.logging_fields import log_once

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.modules.ocr.pipeline import OcrOutcome
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

OCR_LAYER_DOCUMENT_ID = "ocrLayerDocumentId"
OCR_LAYER_REV = "ocrLayerRev"
_RECORDS = CollectionNames.RECORDS.value


def layer_folder(virtual_record_id: str) -> str:
    """The storage folder the virtual record's purge removes (``flatRecordPath`` in the storage service)."""
    return f"records/{virtual_record_id}"


async def keep_layer(
    graph: IGraphDBProvider,
    blob: BlobStorage | None,
    logger: logging.Logger,
    *,
    org_id: str,
    record_id: str,
    virtual_record_id: str,
    content_rev: str | None,
    outcome: OcrOutcome | None,
    stored: str | None,
) -> None:
    """Store this run's layered copy and name it on the record, or take a name this run did not make off it.

    ``stored`` is the copy the record named when the run began. It is purged once the record no longer names it.
    """
    if blob is None:
        return
    try:
        if outcome is not None and outcome.layered and outcome.identity is not None and content_rev:
            digest = outcome.identity.digest.rpartition(":")[2][:16]
            document_id, _ = await blob.save_binary_to_storage(
                org_id, record_id, f"ocr-layer-{digest}.pdf", "pdf", "application/pdf", outcome.content,
                document_path=layer_folder(virtual_record_id),
            )
            if document_id:
                # Only while the record is still on these bytes and this virtual record, and still names what it named
                # when the run began: a run that lost to another revision or another run purges its own copy.
                named = await graph.update_node_fields_if_match(
                    record_id, _RECORDS, {OCR_LAYER_DOCUMENT_ID: document_id, OCR_LAYER_REV: content_rev},
                    {"contentRev": content_rev, "virtualRecordId": virtual_record_id, OCR_LAYER_DOCUMENT_ID: stored},
                )
                unused = (stored if stored != document_id else None) if named else document_id
                if unused:
                    await blob.purge_document(org_id, unused)
                return
        if stored and await graph.update_node_fields_if_match(
            record_id, _RECORDS, {OCR_LAYER_DOCUMENT_ID: None, OCR_LAYER_REV: None},
            {OCR_LAYER_DOCUMENT_ID: stored}, unset=[OCR_LAYER_DOCUMENT_ID, OCR_LAYER_REV],
        ):
            await blob.purge_document(org_id, stored)
    except Exception as exc:  # best effort: the record is indexed whether or not its viewing copy is kept
        logger.warning(
            "ocr.layer_store_failed record_id=%s virtual_record_id=%s error_class=%s",
            record_id, virtual_record_id, type(exc).__name__,
        )


#: The web client reads a PDF above this by byte ranges (``RECORD_RANGE_THRESHOLD_BYTES``). A layered copy is sent whole,
#: so above it the original streams as it always did; an open never holds more than this of one file.
MAX_LAYER_BYTES = 32 * 1024 * 1024
#: Layered opens hashing and holding a file at once in one process: at most 4 × (original + layer) = 256 MiB. An open
#: that finds them all busy gets the original, as before layers were kept, rather than wait.
MAX_LAYERED_OPENS = 4
LAYERED_OPENS = asyncio.Semaphore(MAX_LAYERED_OPENS)


def max_layer_bytes() -> int:
    return MAX_LAYER_BYTES


async def _serves_layers(config: ConfigurationService, org_id: str) -> bool:
    """The writer's own gate: the release switch, and the org's mode as the indexing resolver reads it is Private."""
    from app.ai_mode.contract import private_modes_available
    from app.ai_mode.runtime import shared_resolver

    if not private_modes_available():
        return False
    return (await shared_resolver(config).resolve_for_indexing(org_id)).private


async def layer_name(
    graph: IGraphDBProvider,
    config: ConfigurationService,
    logger: logging.Logger,
    *,
    org_id: str,
    record_id: str,
) -> tuple[str, str] | None:
    """``(document id, content revision)`` of the layered copy the record names, when the org's mode serves layers.

    Anything that cannot be decided (the mode, the record) reads as none: the original is served, as it was before
    layers were kept.
    """
    try:
        if not await _serves_layers(config, org_id):
            return None
        doc = await graph.get_document(record_id, _RECORDS)
    except Exception as exc:
        logger.warning("ocr.layer_lookup_failed record_id=%s error_class=%s", record_id, type(exc).__name__)
        return None
    if not isinstance(doc, dict):
        return None
    document_id, rev = doc.get(OCR_LAYER_DOCUMENT_ID), doc.get(OCR_LAYER_REV)
    return (document_id, rev) if isinstance(document_id, str) and isinstance(rev, str) and document_id and rev else None


async def read_layer(blob: BlobStorage, logger: logging.Logger, *, org_id: str, record_id: str, document_id: str) -> bytes | None:
    """The stored layered copy, or None when it cannot be read, is over the size cap or is not a PDF."""
    from app.modules.transformers.blob_storage import StoredObjectTooLarge

    try:
        # Refused by size before it is read whole: the layer can be larger than its original.
        content = await blob.read_binary_from_storage(org_id, document_id, max_bytes=max_layer_bytes())
        if len(content) > max_layer_bytes():
            raise StoredObjectTooLarge(document_id)
    except StoredObjectTooLarge:
        if log_once("ocr.viewing.layer_over_cap"):
            logger.info("ocr.layer_over_cap record_id=%s max_bytes=%d", record_id, max_layer_bytes())
        return None
    except Exception as exc:
        logger.warning("ocr.layer_read_failed record_id=%s error_class=%s", record_id, type(exc).__name__)
        return None
    return content if content.startswith(b"%PDF-") else None
