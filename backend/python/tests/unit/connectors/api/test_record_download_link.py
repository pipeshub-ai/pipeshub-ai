"""The record download link: issued only where the stream route would serve the same reader, and only for a
collection file kept in storage. Every refusal is asked of both routes, so the two cannot drift apart.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.api import router as router_mod
from app.models.entities import RecordType
from tests.support.record_access import InMemoryRecordAccess

if TYPE_CHECKING:
    from collections.abc import Iterator

RECORD_ID = "rec-1"
CONNECTOR_ID = "kb-conn"
SENTINEL = object()


def _record(**overrides: Any) -> MagicMock:  # noqa: ANN401
    record = MagicMock()
    record.id = RECORD_ID
    record.org_id = "org-1"
    record.connector_id = CONNECTOR_ID
    record.connector_name = Connectors.KNOWLEDGE_BASE
    record.record_type = RecordType.FILE
    record.origin = OriginTypes.UPLOAD
    record.external_record_id = "doc-1"
    record.record_name = "Q3 report.pdf"
    record.is_placeholder = False
    for name, value in overrides.items():
        setattr(record, name, value)
    return record


def _graph(record: object, *, connector: dict | None = None, readable: bool = True) -> MagicMock:
    instance = connector if connector is not None else {"_key": CONNECTOR_ID, "type": "KB", "isActive": True, "name": "KB"}

    async def get_document(key: object, collection: str, *_a: object, **_k: object) -> dict | None:
        if collection == CollectionNames.ORGS.value:
            return {"_key": key}
        if collection == CollectionNames.APPS.value:
            return instance
        return None

    graph = MagicMock()
    graph.get_record_by_id = AsyncMock(return_value=record)
    graph.get_document = AsyncMock(side_effect=get_document)
    graph.get_edges_to_node = AsyncMock(return_value=[])
    access = InMemoryRecordAccess()
    graph.access = access.readable("u1", "org-1", RECORD_ID) if readable else access
    graph.access.serve(graph)
    return graph


def _request(*, loaded: bool = False) -> SimpleNamespace:
    connectors_map = {CONNECTOR_ID: MagicMock()} if loaded else {}
    container = SimpleNamespace(logger=lambda: MagicMock(), connectors_map=connectors_map, config_service=lambda: MagicMock())
    app_ = SimpleNamespace(container=container, state=SimpleNamespace(connector_registry=MagicMock()))
    user = {"userId": "u1", "orgId": "org-1", "role": "member"}
    return SimpleNamespace(state=SimpleNamespace(user=user), app=app_, headers={})


@pytest.fixture(autouse=True)
def _passing_side_checks() -> Iterator[None]:
    """The demo-record and connection-scope checks pass unless a test makes one refuse."""
    with (
        patch.object(router_mod, "refuse_hidden_demo_record", new=AsyncMock(return_value=None)),
        patch.object(router_mod, "refuse_outside_connection", new=AsyncMock(return_value=None)),
        patch.object(router_mod, "is_request_admin", new=MagicMock(return_value=False)),
    ):
        yield


def _blob_storage(url: str | BaseException | None, storage_type: str) -> tuple[MagicMock, AsyncMock]:
    """``get_download_url`` answers ``url`` (or raises it, for an exception)."""
    get_download_url = AsyncMock(side_effect=url) if isinstance(url, BaseException) else AsyncMock(return_value=url)
    instance = MagicMock(get_download_url=get_download_url, storage_type=AsyncMock(return_value=storage_type))
    return MagicMock(return_value=instance), get_download_url


def _stored(**overrides: Any) -> SimpleNamespace:  # noqa: ANN401
    """Storage's verified answer for a document whose file is there."""
    return SimpleNamespace(**{"is_deleted": False, "object_missing": False, "object_size": 1024, **overrides})


def _storage_documents(info: object) -> MagicMock:
    """``StorageDocuments`` whose ``info`` answers ``info`` (or raises it, for an exception)."""
    read = AsyncMock(side_effect=info) if isinstance(info, BaseException) else AsyncMock(return_value=info)
    return MagicMock(return_value=MagicMock(info=read))


async def _link(
    graph: MagicMock, *, loaded: bool = False, url: str | BaseException | None = "https://bucket/signed",
    version: int | None = None,
    storage_type: str = "s3", documents: MagicMock | None = None,
) -> tuple[tuple[int, Any], AsyncMock]:
    cls, get_download_url = _blob_storage(url, storage_type)
    with (
        patch("app.modules.transformers.blob_storage.BlobStorage", new=cls),
        patch.object(router_mod, "StorageDocuments", new=documents or _storage_documents(_stored())),
    ):
        try:
            response = await router_mod.record_download_link(
                _request(loaded=loaded), RECORD_ID, version=version, graph_provider=graph, config_service=MagicMock(),
            )
        except HTTPException as exc:
            return (exc.status_code, exc.detail), get_download_url
    return (200, response), get_download_url


async def _stream(graph: MagicMock, *, loaded: bool = False) -> tuple[int, Any]:
    """The stream route, stopped where it would read bytes from a loaded connector."""
    with patch.object(router_mod, "_serve_record_bytes", new=AsyncMock(return_value=SENTINEL)):
        try:
            out = await router_mod.stream_record(
                _request(loaded=loaded), RECORD_ID, convertTo=None, version=None, textLayer=False,
                graph_provider=graph, config_service=MagicMock(),
            )
        except HTTPException as exc:
            return exc.status_code, exc.detail
    assert out is SENTINEL
    return 200, None


def _body(response: Any) -> dict:  # noqa: ANN401
    return json.loads(response.body)


def _deny(*_a: object, denied: HTTPException, **_k: object) -> None:
    raise denied


REFUSALS = {
    "record-deleted": lambda: (_graph(None), {}),
    "other-org": lambda: (_graph(_record(org_id="org-2")), {}),
    "no-access": lambda: (_graph(_record(), readable=False), {"_publication_raw_read": AsyncMock(side_effect=_deny)}),
    # A file an agent made: the record link a chat bot posts leads here.
    "artifact-no-access": lambda: (
        _graph(_record(record_type=RecordType.ARTIFACT, origin=OriginTypes.CONNECTOR), readable=False),
        {"_publication_raw_read": AsyncMock(side_effect=_deny)},
    ),
    "hidden-demo-record": lambda: (
        _graph(_record()),
        {"refuse_hidden_demo_record": AsyncMock(side_effect=HTTPException(status_code=404, detail="Record not found"))},
    ),
    "outside-connection": lambda: (
        _graph(_record()),
        {"refuse_outside_connection": AsyncMock(side_effect=HTTPException(status_code=403, detail="Outside this connection"))},
    ),
    "placeholder": lambda: (_graph(_record(is_placeholder=True)), {}),
    "connector-gone": lambda: (_graph(_record(), connector={}), {}),
    "connector-disabled-not-loaded": lambda: (
        _graph(_record(), connector={"_key": CONNECTOR_ID, "type": "KB", "isActive": False, "name": "KB"}),
        {},
    ),
}


REFUSED_WITH = {
    "record-deleted": 404, "other-org": 404, "no-access": 404, "artifact-no-access": 404, "hidden-demo-record": 404,
    "outside-connection": 403, "placeholder": 422, "connector-gone": 404, "connector-disabled-not-loaded": 409,
}


@pytest.mark.parametrize("case", list(REFUSALS))
async def test_the_link_refuses_whatever_the_stream_refuses(case: str) -> None:
    graph, patches = REFUSALS[case]()
    with patch.multiple(router_mod, **patches) if patches else nullcontext():
        stream = await _stream(graph)
        (status, detail), get_download_url = await _link(graph)

    assert stream[0] == REFUSED_WITH[case]
    assert (status, detail) == stream
    get_download_url.assert_not_awaited()


async def test_a_disabled_connector_still_in_memory_is_served_by_both() -> None:
    graph = _graph(_record(), connector={"_key": CONNECTOR_ID, "type": "KB", "isActive": False, "name": "KB"})

    stream = await _stream(graph, loaded=True)
    (status, response), _ = await _link(graph, loaded=True)

    assert stream == (200, None)
    assert status == 200 and _body(response)["url"] == "https://bucket/signed"


async def test_a_stored_collection_file_gets_a_named_short_lived_link() -> None:
    (status, response), get_download_url = await _link(_graph(_record()), loaded=True)

    assert status == 200
    assert response.headers["cache-control"] == "no-store"
    assert _body(response) == {
        "url": "https://bucket/signed", "documentId": "doc-1", "fileName": "Q3 report.pdf", "localFile": False,
    }
    get_download_url.assert_awaited_once_with("org-1", "doc-1", file_name="Q3 report.pdf", expiration_seconds=300)


async def test_local_storage_answers_no_signed_link_but_names_the_document() -> None:
    documents = _storage_documents(_stored())
    (status, response), get_download_url = await _link(
        _graph(_record()), loaded=True, url=None, storage_type="local", documents=documents,
    )

    assert status == 200
    assert _body(response) == {"url": None, "documentId": "doc-1", "fileName": "Q3 report.pdf", "localFile": True}
    documents.return_value.info.assert_awaited_once_with("org-1", "doc-1", verify=True)
    get_download_url.assert_not_awaited()


@pytest.mark.parametrize(
    "answer",
    [None, _stored(is_deleted=True), _stored(object_missing=True)],
    ids=["document-gone", "document-deleted", "file-gone-from-disk"],
)
async def test_local_storage_refuses_a_file_that_is_gone_as_the_stream_does(answer: object) -> None:
    (status, detail), _ = await _link(
        _graph(_record()), loaded=True, url=None, storage_type="local", documents=_storage_documents(answer),
    )

    gone = router_mod.internal_service_status(404)
    assert (status, detail) == (404, gone.detail)


async def test_local_storage_that_read_no_object_answers_a_retryable_error_not_a_link() -> None:
    # Not marked missing, but no object read (storage's write clock was unavailable): absence is not ruled out.
    (status, detail), _ = await _link(
        _graph(_record()), loaded=True, url=None, storage_type="local",
        documents=_storage_documents(_stored(object_size=None)),
    )

    assert (status, detail) == (502, router_mod.internal_service_status(502).detail)


async def test_local_storage_links_an_empty_file() -> None:
    (status, response), _ = await _link(
        _graph(_record()), loaded=True, url=None, storage_type="local",
        documents=_storage_documents(_stored(object_size=0)),
    )

    assert status == 200
    assert _body(response)["localFile"] is True


async def test_local_storage_that_cannot_say_answers_a_retryable_error_not_a_link() -> None:
    (status, detail), _ = await _link(
        _graph(_record()), loaded=True, url=None, storage_type="local",
        documents=_storage_documents(router_mod.StorageUploadError("the storage service answered 500")),
    )

    assert status == 502
    assert "500" not in str(detail)


async def test_bucket_storage_with_the_file_gone_refuses_as_the_stream_does_not_with_a_null_link() -> None:
    from app.modules.transformers.blob_storage import StorageDocumentNotFoundError

    (status, detail), _ = await _link(
        _graph(_record()), loaded=True, url=StorageDocumentNotFoundError("Stored document doc-1 is not in storage"),
    )

    gone = router_mod.internal_service_status(404)
    assert (status, detail) == (404, gone.detail)
    assert "doc-1" not in str(detail)


async def test_bucket_storage_that_will_not_sign_answers_a_null_link_so_the_stream_is_read() -> None:
    (status, response), _ = await _link(_graph(_record()), loaded=True, url=None)

    assert status == 200
    assert _body(response)["url"] is None


async def test_bucket_storage_is_not_asked_whether_the_file_exists() -> None:
    documents = _storage_documents(_stored())
    (status, _), get_download_url = await _link(_graph(_record()), loaded=True, documents=documents)

    assert status == 200
    documents.return_value.info.assert_not_awaited()
    get_download_url.assert_awaited_once()


@pytest.mark.parametrize(
    ("record_name", "expected"),
    [
        ("", ""),
        ("   ", ""),
        (None, ""),
        ("  Q3 report.pdf  ", "Q3 report.pdf"),
        ("a" * 300 + ".pdf", "a" * 255),
    ],
    ids=["empty", "whitespace", "none", "padded", "too-long"],
)
async def test_the_file_name_sent_is_trimmed_bounded_and_empty_without_a_record_name(
    record_name: str | None, expected: str
) -> None:
    """An empty name is still sent: storage then names the attachment after the stored file, not its document id."""
    (status, response), get_download_url = await _link(_graph(_record(record_name=record_name)), loaded=True)

    assert status == 200
    assert _body(response)["fileName"] == expected
    assert get_download_url.await_args.kwargs["file_name"] == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"connector_name": Connectors.GOOGLE_DRIVE, "origin": OriginTypes.CONNECTOR},
        {"record_type": RecordType.ARTIFACT},
        {"connector_name": Connectors.ATTACHMENTS},
        {"connector_name": Connectors.CODING_SANDBOX},
        {"external_record_id": None},
    ],
    ids=["connector-record", "artifact", "chat-attachment", "sandbox-file", "no-storage-document"],
)
async def test_anything_but_a_stored_collection_file_reads_the_stream(overrides: dict) -> None:
    # Who may view a generated file is the gate's business, tested with the stream route; here it lets the reader in.
    with patch("app.services.artifact_registry.source_access.withheld_versions", new=AsyncMock(return_value={})):
        (status, response), get_download_url = await _link(_graph(_record(**overrides)), loaded=True)

    assert status == 200
    assert _body(response) == {"url": None}
    assert response.headers["cache-control"] == "no-store"
    get_download_url.assert_not_awaited()


async def test_the_version_asked_for_is_checked_by_the_same_gate() -> None:
    gate = AsyncMock(side_effect=router_mod._authorize_record_read)
    with patch.object(router_mod, "_authorize_record_read", new=gate):
        (status, _), _ = await _link(_graph(_record()), loaded=True, version=3)

    assert status == 200
    assert gate.await_args.args[1:3] == (RECORD_ID, 3)
