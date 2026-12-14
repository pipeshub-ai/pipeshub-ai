"""Knowledge base files the retention settings take back: old versions past the limit, and uploads nothing names.

* File version limit: with the ``fileVersions`` task live and ``fileVersionsKeep`` at two, a KB file replaced four
  times keeps the files of its two newest versions. The older entries stay in the history, so the numbers do not
  shift, but are marked pruned and their files answer 410.
* Abandoned upload: a file stored under the knowledge base upload folder that no record names (an upload whose
  request failed after the file was stored) is removed by the ``kbAbandonedUploads`` sweep once it is older than
  ``abandonedUploadHours``; a KB file its record names, older still, is kept.

Both read the stored document through the storage service's internal routes, with a storage token minted from
``SCOPED_JWT_SECRET``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
import requests
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from helper.clients.kb_client import KBClient
from helper.data_retention import (
    retention_changed,
    retention_values_changed,
    wait_for,
)
from storage.storage_client import StorageClient, scoped_jwt_secret

logger = logging.getLogger("cleanup-kb-file-retention")

pytestmark = [pytest.mark.integration, pytest.mark.cleanup]

LIVE = {"enabled": True, "dryRun": False}
KEEP = 2  # the least the limit keeps
REPLACEMENTS = 4
# The KB upload folder the sweep pages (``KB_UPLOADS_PREFIX`` in app/services/storage_documents.py).
KB_UPLOADS_PREFIX = "PipesHub/KnowledgeBase/private/"
PURGE_TIMEOUT = 600


@pytest.fixture(scope="module")
def storage(pipeshub_client: PipeshubClient) -> StorageClient:
    if not scoped_jwt_secret():
        pytest.skip("SCOPED_JWT_SECRET is not set, so the storage service's internal routes cannot be called")
    return StorageClient(pipeshub_client)


def _body(label: str) -> bytes:
    return f"# Retention notes\n\n{label} {uuid.uuid4().hex}\n".encode()


def _replace_file(client: PipeshubClient, record_id: str, name: str, body: bytes) -> None:
    """A new version of a KB file: the record update route with a file stores it as the document's next version."""
    client._ensure_access_token()
    resp = requests.put(
        f"{client.base_url}{KBClient.BASE}/record/{record_id}",
        headers={"Authorization": f"Bearer {client._access_token}"},
        files={"file": (name, body, "text/markdown")},
        timeout=client.timeout_seconds,
    )
    assert resp.status_code == 200, f"replacing the file of {record_id}: {resp.status_code} {resp.text[:300]}"


def _uploaded_document_id(kb_client: KBClient, kb_id: str, name: str, body: bytes) -> tuple[str, str]:
    upload = kb_client.upload_file(kb_id, name, body, mimetype="text/markdown")
    assert upload["summary"]["failed"] == 0, f"Upload failed: {upload}"
    record_id = upload["records"][0]["recordId"]
    document_id = (kb_client.get_record(record_id).get("record") or {}).get("externalRecordId")
    assert document_id, f"the record {record_id} names no stored document"
    return record_id, str(document_id)


def test_versions_past_the_limit_lose_their_files(
    pipeshub_client: PipeshubClient, storage: StorageClient,
) -> None:
    kb_client = KBClient(pipeshub_client)
    kb_id = kb_client.create_kb(f"cleanup-versions-{uuid.uuid4().hex[:8]}")["id"]
    name = f"versions-{uuid.uuid4().hex[:6]}.md"
    try:
        with retention_changed(pipeshub_client, tasks={"fileVersions": LIVE}),                 retention_values_changed(pipeshub_client, fileVersionsKeep=KEEP):

            record_id, document_id = _uploaded_document_id(kb_client, kb_id, name, _body("version 0"))
            for n in range(1, REPLACEMENTS + 1):
                _replace_file(pipeshub_client, record_id, name, _body(f"version {n}"))

            def pruned() -> list[dict[str, Any]] | None:
                doc = storage.get_document(document_id)
                assert doc.status_code == 200, f"reading document {document_id}: {doc.status_code} {doc.text[:300]}"
                history = doc.json().get("versionHistory") or []
                if len(history) <= REPLACEMENTS:
                    return None
                return history if all(v.get("prunedAt") is not None for v in history[:-KEEP]) else None

            # Pruned after each new version and by the task's pass, whichever comes first.
            history = wait_for(pruned, f"the versions of {document_id} before the newest {KEEP} to be pruned",
                               timeout=PURGE_TIMEOUT, interval=5)

        kept = [i for i, v in enumerate(history[-KEEP:], start=len(history) - KEEP) if v.get("prunedAt") is not None]
        assert not kept, f"the limit pruned version(s) {kept}, among the newest {KEEP}: {history}"
        for version in range(len(history) - KEEP):
            resp = storage.get_document_buffer(document_id, version)
            assert resp.status_code == 410, f"pruned version {version} answered {resp.status_code}, not 410"
        for version in range(len(history) - KEEP, len(history)):
            resp = storage.get_document_buffer(document_id, version)
            assert resp.status_code == 200, f"kept version {version} answered {resp.status_code} {resp.text[:200]}"
    finally:
        try:
            kb_client.delete_kb(kb_id)
        except Exception as exc:  # noqa: BLE001 - teardown must not mask a failure
            logger.warning("Could not delete knowledge base %s: %s", kb_id, exc)


def test_an_upload_no_record_names_is_swept(
    pipeshub_client: PipeshubClient, storage: StorageClient,
) -> None:
    kb_client = KBClient(pipeshub_client)
    kb_id = kb_client.create_kb(f"cleanup-abandoned-{uuid.uuid4().hex[:8]}")["id"]
    abandoned_id = ""
    try:
        # Stored first, so it is past the age window before the abandoned one is.
        _, named_id = _uploaded_document_id(kb_client, kb_id, f"named-{uuid.uuid4().hex[:6]}.md", _body("named"))

        with retention_changed(pipeshub_client, tasks={"kbAbandonedUploads": LIVE}):
            # Where a KB upload stores its file, with no record made for it.
            resp = storage.upload(
                _body("abandoned"), f"abandoned-{uuid.uuid4().hex[:6]}.txt", "abandoned upload",
                document_path=f"{KB_UPLOADS_PREFIX}{pipeshub_client.acting_user_id}",
            )
            assert resp.status_code == 200, f"storing the abandoned upload: {resp.status_code} {resp.text[:300]}"
            body = resp.json()
            abandoned_id = str(body.get("_id") or body.get("id") or body.get("documentId") or "")
            assert abandoned_id, f"the upload returned no document id: {body}"

            wait_for(lambda: storage.get_document(abandoned_id).status_code == 404,
                     f"the abandoned upload {abandoned_id} to be removed", timeout=PURGE_TIMEOUT, interval=10)
            abandoned_id = ""

        resp = storage.get_document(named_id)
        assert resp.status_code == 200, (
            f"the sweep removed {named_id}, a file its record names: {resp.status_code} {resp.text[:200]}")
    finally:
        if abandoned_id:
            try:
                storage.delete_document(abandoned_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not delete the stored upload %s: %s", abandoned_id, exc)
        try:
            kb_client.delete_kb(kb_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not delete knowledge base %s: %s", kb_id, exc)
