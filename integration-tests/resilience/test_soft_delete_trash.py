"""Deleting a collection upload is permanent, whatever the trash setting says.

With the Labs setting "Move Deleted Records to the Trash" (``ENABLE_SOFT_DELETE``) on, only what a connector's source
deleted goes to the trash; the connector suites check that, and its purge, with ``helper/source_removal.py``. A person's
own delete in a collection takes the record out of every store at once, and nothing can bring it back.

The setting applies to the whole deployment, which is why this module carries the ``resilience`` marker and runs on its
own (``-m resilience``). It turns the setting on for its own run and puts it back.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, AsyncGenerator, Iterator

import pytest
import pytest_asyncio

from helper.cleanup_sources import (
    INDEXING_TIMEOUT,
    wait_for_embeddings,
    wait_for_virtual_id,
)
from helper.clients.kb_client import KBClient
from helper.indexing_progress import wait_until_enriched
from helper.mongo_store import records_folder
from helper.vector_rebuild import read_platform_settings, write_platform_settings

logger = logging.getLogger("soft-delete-trash")

pytestmark = [pytest.mark.resilience, pytest.mark.asyncio(loop_scope="session")]

TRASH_FLAG = "ENABLE_SOFT_DELETE"

BODY = b"""# Hawk Weathering Policy

Birds are weathered for no more than two hours in direct sun.
A bath is offered at every weathering.
"""


@pytest.fixture(scope="module")
def trash_on(pipeshub_client) -> Iterator[None]:
    before = read_platform_settings(pipeshub_client)
    write_platform_settings(pipeshub_client, before.with_flag(TRASH_FLAG, True))
    try:
        yield
    finally:
        write_platform_settings(pipeshub_client, before)


@pytest.fixture(scope="module")
def kb_client(pipeshub_client) -> KBClient:
    return KBClient(pipeshub_client)


@pytest_asyncio.fixture(loop_scope="session")
async def uploaded(
    trash_on, kb_client: KBClient, vector_store, mongo_store, test_org_id: str
) -> AsyncGenerator[dict[str, Any], None]:
    """A collection upload that has finished indexing, with what each store holds of it."""
    kb_id = kb_client.create_kb(f"trash-{uuid.uuid4().hex[:8]}")["id"]
    try:
        body = BODY + f"\nReference {uuid.uuid4().hex}\n".encode()
        upload = kb_client.upload_file(kb_id, f"weathering-{uuid.uuid4().hex[:6]}.md", body, mimetype="text/markdown")
        assert upload["summary"]["failed"] == 0, f"Upload failed: {upload}"
        record_id = upload["records"][0]["recordId"]
        virtual_id = await wait_for_virtual_id(kb_client, record_id)
        await wait_for_embeddings(vector_store, virtual_id, record_id)
        await wait_until_enriched(kb_client, record_id, timeout=INDEXING_TIMEOUT)
        prefix = await mongo_store.envelope_path(test_org_id, virtual_id, within=records_folder(test_org_id, kb_id))
        yield {
            "kb_id": kb_id,
            "record_id": record_id,
            "virtual_record_id": virtual_id,
            "storage_prefix": prefix,
            "storage_vendor": await mongo_store.storage_vendor_under_path(prefix) or "local",
        }
    finally:
        try:
            kb_client.delete_kb(kb_id)
        except Exception as exc:  # noqa: BLE001 - teardown must not mask a failure
            logger.warning("Could not delete knowledge base %s: %s", kb_id, exc)


async def test_a_collection_delete_is_permanent_with_the_trash_on(
    uploaded, kb_client, vector_store, blob_store, mongo_store, graph_provider
) -> None:
    record_id = uploaded["record_id"]

    response = kb_client.delete_record(record_id)

    assert "softDeleted" not in response, f"The delete went to the trash: {response}"
    assert kb_client.get(f"/record/{record_id}").status_code == 404, "opening it answers 'not found'"
    listed = {item.get("id") for item in kb_client.list_records(uploaded["kb_id"]).get("items") or []}
    assert record_id not in listed
    assert await graph_provider.get_document(record_id, "records") is None
    await vector_store.assert_embeddings_gone(uploaded["virtual_record_id"], timeout=120)
    await blob_store.assert_blobs_gone(uploaded["storage_prefix"], uploaded["storage_vendor"], timeout=120)
    await mongo_store.assert_documents_under_path_gone(uploaded["storage_prefix"], timeout=120)
    restore = kb_client.post(f"/record/{record_id}/restore")
    assert restore.status_code == 403 and "permanent" in restore.text, f"{restore.status_code}: {restore.text}"
