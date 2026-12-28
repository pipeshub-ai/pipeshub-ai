"""One upload that holds the same name twice: the outcome names each file by its record key.

Both files share a filePath, so a path cannot tell the gateway which one became a record. When the
answer was path-only, the gateway counted both as skipped and purged both storage documents, leaving
the created record pointing at a deleted file.
"""

from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.api.models import (
    UploadRecordsinFolderResponse,
    UploadRecordsinKBResponse,
)
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.connectors.sources.localKB.upload_grant import GrantedDocument
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ORG, USER, KB, FOLDER = "org-1", "user-1", "kb-1", "folder-F"


def _file(key: str, path: str, name: str) -> dict:
    return {
        "record": {
            "_key": key, "orgId": ORG, "recordName": name, "externalRecordId": f"doc-{key}", "recordType": "FILE",
            "origin": "UPLOAD", "connectorId": KB, "createdAtTimestamp": 1_000, "updatedAtTimestamp": 1_000,
            "sourceCreatedAtTimestamp": 1_000, "sourceLastModifiedTimestamp": 1_000, "version": 1,
        },
        "fileRecord": {"_key": key, "orgId": ORG, "name": name, "isFile": True, "extension": "txt", "mimeType": "text/plain"},
        "filePath": path,
        "lastModified": 1_000,
    }


def _grant(*keys: str) -> dict:
    return {k: GrantedDocument(f"doc-{k}", "text/plain", "txt") for k in keys}


def _service(*, parent_folder_id: str | None = None) -> tuple[KnowledgeBaseService, MagicMock]:
    gp = MagicMock()
    upload_target = "folder" if parent_folder_id else "kb_root"
    gp._validate_upload_context = AsyncMock(return_value={
        "valid": True, "upload_target": upload_target, "parent_folder": {"id": parent_folder_id},
        "user": {"email": "a@b.c", "fullName": "A"},
    })
    # The real path analysis and name normalisation, so nested paths and case land as they do live.
    for helper in ("_analyze_upload_structure", "_populate_file_destinations", "_normalize_name",
                   "_normalized_name_variants_lower", "_generate_upload_message"):
        setattr(gp, helper, partial(getattr(IGraphDBProvider, helper), gp))
    gp._fetch_existing_file_names_in_parent = AsyncMock(return_value=set())
    gp.find_folder_by_name_in_parent = AsyncMock(return_value=None)
    processor = MagicMock()
    processor.on_new_records = AsyncMock()
    svc = KnowledgeBaseService(
        MagicMock(), gp, AsyncMock(), processor_for_kb=AsyncMock(return_value=processor), config_service=AsyncMock()
    )
    svc._refuse_if_deleting = AsyncMock(return_value=None)
    svc._exceeds_folder_depth = AsyncMock(return_value=False)
    svc._get_storage_url = AsyncMock(return_value="http://storage.test")
    return svc, processor


def _created_keys(processor) -> list[str]:
    entities = processor.on_new_records.await_args.args[0]
    return [fr.id for fr, _ in entities if fr.is_file]


@pytest.mark.asyncio
async def test_the_same_name_twice_at_the_root_creates_one_record_and_names_the_skipped_file_by_key() -> None:
    svc, processor = _service()
    files = [_file("k1", "c.txt", "c"), _file("k2", "c.txt", "c")]

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, _grant("k1", "k2"))

    assert _created_keys(processor) == ["k1"]
    assert result["totalCreated"] == 1
    sent = UploadRecordsinKBResponse(**result).model_dump()
    assert [(s["filePath"], s["recordKey"], s["reason"]) for s in sent["skippedFiles"]] == [("c.txt", "k2", "DUPLICATE_NAME")]
    assert sent["failedRecordKeys"] == []


@pytest.mark.asyncio
async def test_the_same_name_twice_in_a_folder_upload_creates_one_record() -> None:
    svc, processor = _service(parent_folder_id=FOLDER)
    files = [_file("k1", "d.txt", "d"), _file("k2", "d.txt", "d")]

    result = await svc.upload_records_to_folder(KB, FOLDER, USER, ORG, files, _grant("k1", "k2"))

    assert _created_keys(processor) == ["k1"]
    sent = UploadRecordsinFolderResponse(**result).model_dump()
    assert [s["recordKey"] for s in sent["skippedFiles"]] == ["k2"]
    assert sent["failedRecordKeys"] == []


@pytest.mark.asyncio
async def test_the_same_path_twice_inside_a_new_subfolder_creates_one_record() -> None:
    svc, processor = _service()
    files = [_file("k1", "F/d.txt", "d"), _file("k2", "F/d.txt", "d")]

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, _grant("k1", "k2"))

    assert _created_keys(processor) == ["k1"]
    assert [s["recordKey"] for s in result["skippedFiles"]] == ["k2"]


@pytest.mark.asyncio
async def test_the_same_name_in_two_different_folders_creates_both() -> None:
    svc, processor = _service()
    files = [_file("k1", "A/c.txt", "c"), _file("k2", "B/c.txt", "c")]

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, _grant("k1", "k2"))

    assert sorted(_created_keys(processor)) == ["k1", "k2"]
    assert result["skippedFiles"] == [] and result["failedRecordKeys"] == []


@pytest.mark.asyncio
async def test_names_that_differ_only_in_case_are_one_name() -> None:
    svc, processor = _service()
    files = [_file("k1", "C.txt", "C"), _file("k2", "c.txt", "c")]

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, _grant("k1", "k2"))

    assert _created_keys(processor) == ["k1"]
    assert [(s["filePath"], s["recordKey"]) for s in result["skippedFiles"]] == [("c.txt", "k2")]


@pytest.mark.asyncio
async def test_a_failed_file_is_named_by_key_even_when_another_file_shares_its_path() -> None:
    svc, processor = _service()
    unusable = _file("k2", "c.txt", "")
    unusable["fileRecord"]["name"] = ""
    files = [_file("k1", "c.txt", "c"), unusable]

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, _grant("k1", "k2"))

    assert _created_keys(processor) == ["k1"]
    sent = UploadRecordsinKBResponse(**result).model_dump()
    assert sent["failedRecordKeys"] == ["k2"]
    assert sent["skippedFiles"] == []


# The gateway sends a file's name without its extension, and some extensions share a MIME type.
_PAIRS = {"k-ts": ("application/typescript", "ts"), "k-tsx": ("application/typescript", "tsx"),
          "k-c": ("text/x-c", "c"), "k-h": ("text/x-c", "h")}


def _pair_files(*keys: str) -> tuple[list[dict], dict]:
    files = [_file(k, f"pair.{_PAIRS[k][1]}", "pair") for k in keys]
    return files, {k: GrantedDocument(f"doc-{k}", *_PAIRS[k]) for k in keys}


@pytest.mark.asyncio
async def test_one_name_with_two_extensions_of_one_mime_type_is_two_files() -> None:
    svc, processor = _service()
    files, grant = _pair_files(*_PAIRS)

    result = await svc.upload_records_to_kb(KB, USER, ORG, files, grant)

    assert sorted(_created_keys(processor)) == sorted(_PAIRS)
    assert result["skippedFiles"] == []


@pytest.mark.asyncio
async def test_a_stored_file_conflicts_only_with_its_own_extension() -> None:
    svc, processor = _service(parent_folder_id=FOLDER)
    svc.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(
        return_value={("pair", "application/typescript", "ts")},
    )
    files, grant = _pair_files("k-ts", "k-tsx")

    result = await svc.upload_records_to_folder(KB, FOLDER, USER, ORG, files, grant)

    assert _created_keys(processor) == ["k-tsx"]
    assert [(s["recordKey"], s["reason"]) for s in result["skippedFiles"]] == [("k-ts", "DUPLICATE_NAME")]


@pytest.mark.asyncio
async def test_a_stored_file_without_an_extension_still_conflicts_on_name_and_type() -> None:
    svc, processor = _service(parent_folder_id=FOLDER)
    svc.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(
        return_value={("pair", "application/typescript", "")},
    )
    files, grant = _pair_files("k-ts", "k-c")

    result = await svc.upload_records_to_folder(KB, FOLDER, USER, ORG, files, grant)

    assert _created_keys(processor) == ["k-c"]
    assert [(s["recordKey"], s["reason"]) for s in result["skippedFiles"]] == [("k-ts", "DUPLICATE_NAME")]
