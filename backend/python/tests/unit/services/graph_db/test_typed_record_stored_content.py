"""Every record type reads back what its record says about its content.

The base record and FileRecord kept the storage document id, but FileRecord dropped the checksum. The
other types dropped the id and the push origin, and most of them the size and checksum too, so saving
one of those again wrote the dropped fields as empty.
"""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import RECORD_TYPE_COLLECTION_MAPPING
from app.services.graph_db.common.typed_record import _BY_COLLECTION

_STORED = {
    "storageDocumentId": "507f1f77bcf86cd799439011", "sizeInBytes": 7, "md5Checksum": "abc", "pushOrigin": True,
}
_RECORD = {
    "_key": "r1", "orgId": "o1", "recordName": "n", "externalRecordId": "e1", "version": 1, "origin": "CONNECTOR",
    "connectorName": "JIRA", "connectorId": "c1", "mimeType": "text/plain", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
}
_TYPE_DOC = {"name": "n", "orgId": "o1", "isFile": True, "url": "https://x.io/a"}


def test_every_type_collection_has_a_class() -> None:
    assert set(RECORD_TYPE_COLLECTION_MAPPING.values()) <= set(_BY_COLLECTION)


@pytest.mark.parametrize("collection", sorted(_BY_COLLECTION))
def test_a_typed_record_keeps_its_stored_content(collection: str) -> None:
    cls = _BY_COLLECTION[collection]
    record_type = next(t for t, c in RECORD_TYPE_COLLECTION_MAPPING.items() if c == collection)

    record = cls.from_arango_record(dict(_TYPE_DOC), _RECORD | _STORED | {"recordType": record_type})

    assert type(record) is cls
    assert (record.storage_document_id, record.size_in_bytes, record.md5_hash, record.push_origin) == \
        ("507f1f77bcf86cd799439011", 7, "abc", True)
    written = record.to_arango_base_record()
    assert {key: written.get(key) for key in _STORED} == _STORED
