"""A record written with the off-by-default features off still fits the previous release's record schema.

The Arango record schema is strict and closed, so a release rolled back to refuses any update of a record carrying a
field it does not know. This release only accepts the fields it adds (``test_no_new_pipeline_fields``); these tests
prove that with the agent harness off and no edition reader, the records it writes carry none of them.
"""

from __future__ import annotations

import copy

import pytest
from jsonschema import Draft7Validator

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import Record, RecordType
from app.schema.arango.documents import record_schema
from app.services.chat_attachments.uploads import (
    AttachmentFile,
    Uploader,
    UploaderKind,
    attachment_documents,
)

#: The record fields this release only accepts.
ACCEPTED_ONLY = frozenset({
    "awaitingSend", "editionFields", "uploadConversationId", "uploaderAgentKey", "uploaderKind", "uploaderUserId",
    "pendingVersionRunId",      # the reconcile marker's run: the repair reads and clears it, the next release writes it
})

FILE = AttachmentFile(
    record_id="rec-1", virtual_record_id="vr-1", file_name="notes.txt", mime_type="text/plain", size=5,
    extension="txt", external_record_id="doc-1",
)
UPLOADERS = [Uploader("u1", UploaderKind.PERSON), Uploader("p1", UploaderKind.SERVICE_ACCOUNT, "agent-7")]


def _validator(schema: dict) -> Draft7Validator:
    return Draft7Validator(schema["rule"])


def _previous_release() -> Draft7Validator:
    schema = copy.deepcopy(record_schema)
    for field in ACCEPTED_ONLY:
        del schema["rule"]["properties"][field]
    schema["rule"]["required"] = [f for f in schema["rule"].get("required", []) if f not in ACCEPTED_ONLY]
    return _validator(schema)


def _stored(document: dict) -> dict:
    # Arango validates the stored body: the key is a system attribute and `id` becomes it on write.
    return {k: v for k, v in document.items() if k not in {"_key", "id"}}


def test_the_previous_schema_is_this_one_without_the_accepted_fields() -> None:
    assert ACCEPTED_ONLY <= set(record_schema["rule"]["properties"])
    assert record_schema["rule"]["additionalProperties"] is False
    assert record_schema["level"] == "strict"


@pytest.mark.parametrize("uploader", UPLOADERS, ids=lambda u: u.kind.value)
@pytest.mark.parametrize("conversation_id", [None, "conv-1"])
def test_a_chat_upload_with_the_harness_off_fits_the_previous_release(
    uploader: Uploader, conversation_id: str | None,
) -> None:
    record, _ = attachment_documents("org-1", FILE, uploader, 1, tracked=False, conversation_id=conversation_id)
    assert not list(_previous_release().iter_errors(_stored(record)))


@pytest.mark.parametrize("uploader", UPLOADERS, ids=lambda u: u.kind.value)
def test_a_chat_upload_with_the_harness_on_fits_only_this_release(uploader: Uploader) -> None:
    record, _ = attachment_documents("org-1", FILE, uploader, 1, tracked=True, conversation_id="conv-1")
    assert not list(_validator(record_schema).iter_errors(_stored(record)))
    assert list(_previous_release().iter_errors(_stored(record))), "the guard above would catch a new field"


def test_a_connector_record_without_edition_fields_fits_the_previous_release() -> None:
    record = Record(
        org_id="org-1",
        record_name="one.pdf",
        record_type=RecordType.FILE,
        external_record_id="ext-1",
        version=1,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GOOGLE_DRIVE,
        connector_id="c1",
        mime_type="application/pdf",
    )
    stored = _stored(record.to_arango_base_record())
    assert not list(_previous_release().iter_errors(stored))
    record.edition_fields = {"tag": "One"}
    assert list(_previous_release().iter_errors(_stored(record.to_arango_base_record())))


async def test_a_failed_artifact_bump_and_its_repair_write_only_fields_the_previous_release_knows(monkeypatch) -> None:
    """A version bump whose artifact write fails leaves its marker, and the repair completes it: every records write of
    the two names a field of the previous release's schema, so a rollback never meets a key it refuses."""
    from app.models.entities import ArtifactType
    from app.sandbox.artifact_cleanup import reconcile_pending_artifacts
    from app.services.artifact_registry.access import AccessPolicy
    from app.services.artifact_registry.models import Actor
    from app.services.artifact_registry.versioning import (
        VersionManager,
        VersionSyncError,
    )
    from tests.unit.services.artifact_registry.fakes import (
        FakeBlobStore,
        FakeGraphProvider,
    )

    graph, blob = FakeGraphProvider(), FakeBlobStore()
    graph.add_user("user-1")
    manager = VersionManager(graph, blob, AccessPolicy(graph))
    actor = Actor(org_id="org-1", user_id="user-1", run_id="run-1")
    created = await manager.create(actor=actor, name="r.txt", artifact_type=ArtifactType.OTHER, mime_type="text/plain",
                                   content=b"v1", conversation_id="conv-1")
    failed: list[str] = []
    written: set[str] = set()
    real = graph.update_node

    async def update_node(doc_id: str, collection: str, updates: dict) -> bool:
        if collection == "artifacts" and not failed:
            failed.append(collection)
            raise RuntimeError("graph write failed")
        if collection == "records":
            written.update(updates)
        return await real(doc_id, collection, updates)
    graph.update_node = update_node
    real_if = graph.update_node_fields_if_match

    async def update_node_fields_if_match(doc_id: str, collection: str, updates: dict, expected: dict, **kw: object) -> bool:
        if collection == "records":
            written.update(updates)
        return await real_if(doc_id, collection, updates, expected, **kw)
    graph.update_node_fields_if_match = update_node_fields_if_match

    async def fetch(*, org_id: str, config_service: object, storage_document_id: str) -> bytes:
        return blob.documents[storage_document_id]["content"]
    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", fetch)

    with pytest.raises(VersionSyncError):
        await manager.add_version(actor=actor, artifact_id=created.artifact_id, content=b"v2")
    assert await reconcile_pending_artifacts(graph, blob, "org-1") == 1

    previous = set(_previous_release().schema["properties"])
    assert "reason" in written and written <= previous, sorted(written - previous)


@pytest.mark.parametrize("attributes", [None, {"conn-1/kind": "contract"}], ids=["without", "with"])
def test_the_previous_release_refuses_a_custom_source_record_with_or_without_attributes(
    attributes: dict | None,
) -> None:
    """Why a custom source may write ``sourceAttributes`` at once: before a rollback its records have to go anyway."""
    previous = copy.deepcopy(record_schema)
    for field in (*ACCEPTED_ONLY, "sourceAttributes"):
        del previous["rule"]["properties"][field]
    previous["rule"]["properties"]["connectorName"]["enum"].remove(Connectors.CUSTOM_SOURCE.value)
    record = Record(
        org_id="org-1", record_name="Acme", record_type=RecordType.FILE, external_record_id="c-1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.CUSTOM_SOURCE, connector_id="c1",
        source_attributes=attributes,
    )
    stored = _stored(record.to_arango_base_record())

    assert ("sourceAttributes" in stored) is (attributes is not None)
    assert [e.path[0] for e in _validator(previous).iter_errors(stored) if e.path] == ["connectorName"]
