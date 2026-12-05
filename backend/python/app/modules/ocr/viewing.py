"""The layered copy of a scanned PDF, kept so the viewer can select, copy and search its text.

The copy is a storage document filed beside the record's processed copy, at ``records/<virtual record id>``, so the
purge of the virtual record (record, connector and collection deletes, a re-index onto new content) removes it with
the rest. The record names it in two internal fields: the document and the content revision it was made from. The
stream route serves it, after its access checks, only while that revision is still the record's; a run that makes
no layer for the revision (another OCR engine, a cloud mode) takes the name off the record and purges the copy.

Nothing here may fail a record: storing or reading the copy is best effort, and the original is served without it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames

if TYPE_CHECKING:
    import logging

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
                named = await graph.update_node_fields_if_match(
                    record_id, _RECORDS, {OCR_LAYER_DOCUMENT_ID: document_id, OCR_LAYER_REV: content_rev},
                    {"contentRev": content_rev},
                )
                # The record moved to another revision meanwhile: this copy is of bytes it no longer holds.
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


async def stored_layer(
    graph: IGraphDBProvider,
    blob: BlobStorage,
    logger: logging.Logger,
    *,
    org_id: str,
    record_id: str,
) -> bytes | None:
    """The layered copy of the record's current revision, or None when it has none (or it cannot be read now)."""
    try:
        doc = await graph.get_document(record_id, _RECORDS)
        if not isinstance(doc, dict):
            return None
        document_id, rev = doc.get(OCR_LAYER_DOCUMENT_ID), doc.get(OCR_LAYER_REV)
        if not document_id or not rev or rev != doc.get("contentRev"):
            return None
        content = await blob.read_binary_from_storage(org_id, document_id)
    except Exception as exc:  # the original is served instead, as it was before layers were kept
        logger.warning("ocr.layer_read_failed record_id=%s error_class=%s", record_id, type(exc).__name__)
        return None
    return content if content.startswith(b"%PDF-") else None
