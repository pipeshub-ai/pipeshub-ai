"""A PDF whose pages have no text layer is read by OCR on the parsing service, end to end.

Runs in its own serial shard (marker ``parsing_page_ocr``) against the integration stack with the fake model provider
(``docker-compose.integration.fake-ai.yml``) as the multimodal model: the deployment-wide AI settings cannot be shared
with other tests. The fake vision model answers every page image with ``PHRASE`` followed by a digest.

The two PDFs are committed (this suite has no reportlab); ``backend/python/tests/unit/modules/parsers/test_page_ocr_fixtures.py``
keeps them equal to their generator.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import uuid
import zlib
from pathlib import Path
from typing import Any

import pytest

from helper.indexing_progress import wait_until_enriched
from helper.mongo_store import records_folder

logger = logging.getLogger("parsing-page-ocr")

FIXTURES = Path(__file__).parent / "fixtures"
INDEXING_TIMEOUT = 300
PHRASE = "Page text recognised by the fake vision model"

pytestmark = [pytest.mark.integration, pytest.mark.parsing_page_ocr]


async def wait_for_virtual_id(kb_client: Any, record_id: str) -> str:  # noqa: ANN401
    """The record's own virtual id, which is what blob storage is keyed on."""
    deadline = asyncio.get_event_loop().time() + INDEXING_TIMEOUT
    while asyncio.get_event_loop().time() < deadline:
        virtual_id = (kb_client.get_record(record_id).get("record") or {}).get("virtualRecordId")
        if virtual_id:
            return str(virtual_id)
        await asyncio.sleep(2.0)
    raise AssertionError(f"Record {record_id} never got a virtualRecordId within {INDEXING_TIMEOUT}s")


def _decoded(raw: bytes) -> str:
    for opener in (gzip.decompress, zlib.decompress):
        try:
            return opener(raw).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - not this encoding
            continue
    return raw.decode("utf-8", "replace")


def _flag(payload: dict[str, Any]) -> Any:  # noqa: ANN401
    """``isVLMOcrProcessed`` of a record answer; a record that does not carry the key fails the test."""
    record = payload.get("record", payload)
    assert "isVLMOcrProcessed" in record, f"the record answer has no isVLMOcrProcessed: {sorted(record)}"
    return record["isVLMOcrProcessed"]


def _stored_blocks_text(blob_store: Any, files: list[str]) -> str:
    """Everything stored under the record's prefix, as text, read from inside the app container."""
    out: list[str] = []
    for path in files:
        result = blob_store._run_docker(["exec", "-i", blob_store.container(), "sh", "-c", 'cat "$1"', "sh", path])
        assert result.returncode == 0, f"could not read {path}: {(result.stderr or '')[:200]}"
        out.append(_decoded(result.stdout.encode("latin-1", "replace")) if isinstance(result.stdout, str) else _decoded(result.stdout))
    return "\n".join(out)


async def _index(kb_client: Any, vector_store: Any, mongo_store: Any, org_id: str, name: str, content: bytes) -> dict[str, Any]:
    kb = kb_client.create_kb(f"page-ocr-{uuid.uuid4().hex[:8]}")
    kb_id = kb["id"]
    try:
        upload = kb_client.upload_file(kb_id, name, content, mimetype="application/pdf")
        assert upload["summary"]["failed"] == 0, f"Upload failed: {upload}"
        record_id = upload["records"][0]["recordId"]
        virtual_record_id = await wait_for_virtual_id(kb_client, record_id)
        await wait_until_enriched(kb_client, record_id, timeout=INDEXING_TIMEOUT)
        prefix = await mongo_store.envelope_path(org_id, virtual_record_id, within=records_folder(org_id, kb_id))
        vendor = await mongo_store.storage_vendor_under_path(prefix) or "local"
    except BaseException:
        # The journeys clean up only what this returns: a KB it created and failed to index would be left behind.
        kb_client.delete_kb(kb_id)
        raise
    return {"kb_id": kb_id, "record_id": record_id, "prefix": prefix, "vendor": vendor}


@pytest.mark.asyncio(loop_scope="session")
async def test_an_outlined_page_is_read_and_stored(
    ai_models_multimodal_configured, kb_client, vector_store, mongo_store, blob_store, test_org_id
) -> None:
    """Pages 21 to 28 of the 40-page file have no text layer; their stored blocks hold the model's reading."""
    indexed = await _index(
        kb_client, vector_store, mongo_store, test_org_id, f"outlined-{uuid.uuid4().hex[:6]}.pdf",
        (FIXTURES / "outlined_40.pdf").read_bytes(),
    )
    try:
        files = await blob_store.files_under(indexed["prefix"], indexed["vendor"])
        assert files, "nothing was stored for the record"
        stored = _stored_blocks_text(blob_store, files)
        assert PHRASE in stored, "the pages without a text layer were not read by the model on the parsing service"
        assert _flag(kb_client.get_record(indexed["record_id"])) is False, "page OCR on a text PDF is not whole-document OCR"
    finally:
        kb_client.delete_kb(indexed["kb_id"])


@pytest.mark.asyncio(loop_scope="session")
async def test_a_scanned_pdf_is_read_whole_on_the_parsing_container(
    ai_models_multimodal_configured, kb_client, vector_store, mongo_store, blob_store, test_org_id
) -> None:
    """A scanned file is read whole and the record says so (on the parsing container in the variant-B job)."""
    indexed = await _index(
        kb_client, vector_store, mongo_store, test_org_id, f"scanned-{uuid.uuid4().hex[:6]}.pdf",
        (FIXTURES / "scanned_5.pdf").read_bytes(),
    )
    try:
        assert _flag(kb_client.get_record(indexed["record_id"])) is True
    finally:
        kb_client.delete_kb(indexed["kb_id"])
