"""A record delete's artifacts: each made from the deleted record (its provenance names it), or by a run that read
it, loses every version's bytes and stays as a tombstone the gallery flags; the owner makes it again by running the
turn again."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import ArtifactType, LifecycleStatus
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.gallery import ArtifactGalleryService
from app.services.artifact_registry.models import Actor, ArtifactProvenance
from app.services.artifact_registry.registry import ArtifactRegistryService

from .fakes import FakeBlobStore, FakeGraphProvider

ORG = "org-1"
USER = "user-1"
ACTOR = Actor(org_id=ORG, user_id=USER)
RECORDS = CollectionNames.RECORDS.value
ARTIFACTS = CollectionNames.ARTIFACTS.value


def _setup() -> tuple[ArtifactRegistryService, FakeGraphProvider, FakeBlobStore]:
    graph = FakeGraphProvider()
    graph.add_user(USER, key="ukey-1")
    for record in ("gone", "kept"):
        graph.add_record(record, org_id=ORG, readers=(USER,))
    blob = FakeBlobStore()
    return ArtifactRegistryService(graph, blob), graph, blob


async def _artifact(
    service: ArtifactRegistryService, name: str, *, sources: list[str] | None = None, run: str = "run-other",
) -> str:
    metadata, _ = await service.register_output(
        actor=ACTOR, name=name, artifact_type=ArtifactType.DOCUMENT, mime_type="text/plain",
        content=f"Carol earns 185k, says {name}".encode(), conversation_id="conv-a",
    )
    await service.record_derivation(
        output_artifact_id=metadata.artifact_id, output_version=1,
        provenance=ArtifactProvenance(version=1, run_id=run, task_id="t", source_record_ids=sources),
    )
    return metadata.artifact_id


def _document(graph: FakeGraphProvider, artifact_id: str) -> str:
    return str(graph.nodes[RECORDS][artifact_id]["externalRecordId"])


async def test_an_artifact_made_from_the_record_or_by_a_run_that_read_it_loses_its_bytes_and_stays_a_tombstone() -> None:
    service, graph, blob = _setup()
    named = await _artifact(service, "report.md", sources=["gone", "kept"])
    by_run = await _artifact(service, "notes.md", sources=[], run="run-9")
    other = await _artifact(service, "other.md", sources=["kept"])
    documents = {a: _document(graph, a) for a in (named, by_run, other)}

    report = await ArtifactEraser(graph, blob).redact_records(ORG, ["gone"], ["run-9"])

    assert (report.artifacts, report.blobs, report.next) == (2, 2, None)
    for artifact_id in (named, by_run):
        assert graph.nodes[ARTIFACTS][artifact_id]["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value
        assert documents[artifact_id] not in blob.documents
        with pytest.raises(KeyError):  # the old content can no longer be read by its document, whoever asks
            await blob.get_buffer(ORG, documents[artifact_id])
        # The tombstone keeps who owns it and what it was called.
        assert graph.nodes[RECORDS][artifact_id]["recordName"]
        assert any(e.get("to_id") == artifact_id for e in graph.edges_touching(artifact_id))
    assert graph.nodes[ARTIFACTS][other].get("lifecycleStatus") != LifecycleStatus.SOURCE_REMOVED.value
    assert documents[other] in blob.documents


async def test_a_second_call_changes_nothing_and_a_failure_marks_nothing_for_the_retry() -> None:
    service, graph, blob = _setup()
    artifact_id = await _artifact(service, "report.md", sources=["gone"])
    blob.purge_error = RuntimeError("storage down")
    eraser = ArtifactEraser(graph, blob)
    with pytest.raises(RuntimeError):
        await eraser.redact_records(ORG, ["gone"], [])
    assert graph.nodes[ARTIFACTS][artifact_id].get("lifecycleStatus") != LifecycleStatus.SOURCE_REMOVED.value

    blob.purge_error = None
    assert (await eraser.redact_records(ORG, ["gone"], [])).artifacts == 1
    again = await eraser.redact_records(ORG, ["gone"], [])
    assert (again.artifacts, again.blobs) == (0, 0)


async def test_a_graph_outage_reading_the_artifact_s_record_raises_and_marks_nothing() -> None:
    """An outage is not a missing record: the bytes would stay with the artifact tombstoned and passed over after."""
    service, graph, blob = _setup()
    artifact_id = await _artifact(service, "report.md", sources=["gone"])
    real = graph.get_document

    async def failing(doc_id: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        if collection == RECORDS:
            if raise_on_error:
                raise ConnectionError("graph down")
            return None
        return await real(doc_id, collection, transaction, raise_on_error=raise_on_error)

    graph.get_document = failing  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await ArtifactEraser(graph, blob).redact_records(ORG, ["gone"], [])
    assert graph.nodes[ARTIFACTS][artifact_id].get("lifecycleStatus") != LifecycleStatus.SOURCE_REMOVED.value
    assert _document(graph, artifact_id) in blob.documents


async def test_pages_through_the_org_and_says_where_the_next_page_starts() -> None:
    service, graph, blob = _setup()
    made = [await _artifact(service, f"r{i}.md", sources=["gone"]) for i in range(3)]
    eraser = ArtifactEraser(graph, blob, page=2)
    first = await eraser.redact_records(ORG, ["gone"], [])
    ordered = sorted(made)
    assert first.next == ordered[1]
    # The owner deletes an artifact the first page already looked at: no later one moves past the cursor.
    del graph.nodes[ARTIFACTS][ordered[0]]
    second = await eraser.redact_records(ORG, ["gone"], [], after=first.next)
    assert second.next is None and first.artifacts + second.artifacts == 3
    assert graph.nodes[ARTIFACTS][ordered[2]]["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value


async def test_running_the_turn_again_makes_a_new_artifact_of_the_name_and_the_gallery_flags_the_tombstone() -> None:
    service, graph, blob = _setup()
    old = await _artifact(service, "report.md", sources=["gone"])
    await ArtifactEraser(graph, blob).redact_records(ORG, ["gone"], [])

    assert await service.resolve_by_logical_name(ACTOR, "report.md", conversation_id="conv-a") is None
    again, _ = await service.register_output(
        actor=ACTOR, name="report.md", artifact_type=ArtifactType.DOCUMENT, mime_type="text/plain",
        content=b"a new report", conversation_id="conv-a",
    )
    assert again.artifact_id != old
    assert await blob.get_buffer(ORG, _document(graph, again.artifact_id)) == b"a new report"

    row = {"id": old, "version": 1, "artifactDoc": graph.nodes[ARTIFACTS][old]}
    shown = ArtifactGalleryService._to_list_item(row).model_dump(by_alias=True)
    assert shown["sourceRemoved"] is True
    fresh = {"id": again.artifact_id, "version": 1, "artifactDoc": graph.nodes[ARTIFACTS][again.artifact_id]}
    assert ArtifactGalleryService._to_list_item(fresh).model_dump(by_alias=True)["sourceRemoved"] is False


async def test_the_query_service_route_redacts_for_nodes_erase_token_only_and_the_tokens_org_only() -> None:
    import inspect
    from unittest.mock import AsyncMock, MagicMock, patch

    from fastapi import HTTPException

    from app.api.routes import chatbot
    from app.config.constants.service import TokenScopes
    from tests.support.bound_org import authed

    service, graph, blob = _setup()
    mine = await _artifact(service, "report.md", sources=["gone"])
    request = MagicMock()
    request.json = AsyncMock(return_value={"recordIds": ["gone"], "runIds": []})
    request.app.container.logger.return_value = MagicMock()
    with patch("app.api.routes.chatbot.BlobStorage", return_value=blob):
        other_org = await authed(chatbot.redact_artifacts)(request, graph, MagicMock(), {"orgId": "org-2"})
        out = await authed(chatbot.redact_artifacts)(request, graph, MagicMock(), {"orgId": ORG})
    assert other_org == {"artifacts": 0, "blobs": 0, "next": None}
    assert out == {"artifacts": 1, "blobs": 1, "next": None}
    assert graph.nodes[ARTIFACTS][mine]["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value

    check = inspect.signature(chatbot.redact_artifacts).parameters["claims"].default.dependency
    token = MagicMock()
    token.state.user = {"token_type": "scoped", "orgId": ORG, "scopes": [TokenScopes.CONVERSATION_CREATE.value]}
    with pytest.raises(HTTPException) as refused:
        await check(token)
    assert refused.value.status_code in (401, 403)


async def test_a_forked_copy_of_an_artifact_made_from_the_record_is_tombstoned_with_it() -> None:
    service, graph, blob = _setup()
    source = await _artifact(service, "report.md", sources=["gone"])

    async def fetch(*, org_id: str, config_service: object, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        return await blob.get_buffer(org_id, storage_document_id, version)

    with patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new=fetch):
        copy = await service.copy_to_conversation(actor=ACTOR, artifact_id=source, up_to_version=1, conversation_id="conv-b")

    report = await ArtifactEraser(graph, blob).redact_records(ORG, ["gone"], [])

    assert report.artifacts == 2
    for artifact_id in (source, copy.artifact_id):
        assert graph.nodes[ARTIFACTS][artifact_id]["lifecycleStatus"] == LifecycleStatus.SOURCE_REMOVED.value
    assert copy.document_id not in blob.documents


async def test_a_fork_whose_source_provenance_cannot_be_read_fails_and_keeps_no_copy() -> None:
    """A failed read is not an empty provenance: a copy without it would keep a deleted record's bytes."""
    service, graph, blob = _setup()
    source = await _artifact(service, "report.md", sources=["gone"])
    real = graph.get_document

    async def flaky(doc_id: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        if collection == ARTIFACTS and doc_id == source and "copying" in state:
            if raise_on_error:
                raise ConnectionError("graph down")
            return None
        return await real(doc_id, collection, transaction, raise_on_error=raise_on_error)

    async def fetch(*, org_id: str, config_service: object, storage_document_id: str, version: int | None = None, **_: object) -> bytes:
        state.add("copying")
        return await blob.get_buffer(org_id, storage_document_id, version)

    state: set[str] = set()
    graph.get_document = flaky  # type: ignore[method-assign]
    artifacts_before = set(graph.nodes[ARTIFACTS])
    with patch("app.agents.actions.util.blob_staging.fetch_blob_bytes", new=fetch), pytest.raises(ConnectionError):
        await service.copy_to_conversation(actor=ACTOR, artifact_id=source, up_to_version=1, conversation_id="conv-b")
    # The partial copy is discarded, as any failed copy is.
    copies = set(graph.nodes[ARTIFACTS]) - artifacts_before
    assert len(copies) == 1
    assert all(graph.nodes[CollectionNames.RECORDS.value][c]["isDeleted"] for c in copies)
