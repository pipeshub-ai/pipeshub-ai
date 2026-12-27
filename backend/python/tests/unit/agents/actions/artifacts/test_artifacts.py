"""Tests for `app.agents.actions.artifacts.artifacts.ArtifactManager` — the
model-facing save/update/list/download-link tools over
`ArtifactRegistryService`."""

from __future__ import annotations

import base64
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.modules.agents.context.told_files import TOLD_FILES_KEY, ToldFiles
from app.agent_loop_lib.tools.base import ToolOutput
from app.agents.actions.artifacts.artifacts import ArtifactManager
from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import ArtifactType, LifecycleStatus, RecordType, remember_app_types
from app.services.artifact_registry import ArtifactMetadata, ArtifactVersion, VersionConflictError
from app.services.artifact_registry.access import AccessDeniedError, ArtifactNotFoundError
from app.exceptions.graph_db_exceptions import Neo4jUnavailableError
from app.services.graph_db.neo4j.neo4j_client import describe_neo4j_error
from app.utils.error_class import mark_error
from app.modules.agents.privacy.ledger import NAMED_STATE_KEY
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.web.own_files import ISSUED_DOWNLOAD_LINKS_KEY, IssuedFile, issued_file
from tests.support.record_access import InMemoryRecordAccess


def _make_metadata(**overrides) -> ArtifactMetadata:
    defaults = {
        "artifact_id": "art-1",
        "org_id": "org-1",
        "conversation_id": "conv-1",
        "name": "report.md",
        "logical_name": "report.md",
        "artifact_type": ArtifactType.OTHER,
        "mime_type": "text/markdown",
        "lifecycle_status": LifecycleStatus.PUBLISHED,
        "version": 1,
        "size_bytes": 5,
        "document_id": "doc-1",
    }
    defaults.update(overrides)
    return ArtifactMetadata(**defaults)


def _make_manager(*, registry: MagicMock | None = None, **state_overrides) -> tuple[ArtifactManager, MagicMock]:
    state = {
        "org_id": "org-1", "user_id": "user-1", "conversation_id": "conv-1",
        "graph_provider": MagicMock(), "blob_store": MagicMock(),
    }
    state.update(state_overrides)
    manager = ArtifactManager(state)
    mock_registry = registry if registry is not None else MagicMock()
    if not isinstance(mock_registry.resolve, AsyncMock):
        mock_registry.resolve = AsyncMock(return_value=_make_metadata())
    manager._registry = lambda: mock_registry  # bypass real ArtifactRegistryService construction
    return manager, mock_registry


class TestSaveArtifact:
    async def test_creates_new_artifact_and_returns_id(self) -> None:
        metadata = _make_metadata()
        registry = MagicMock()
        registry.register_output = AsyncMock(return_value=(metadata, None))
        registry.get_download_url = AsyncMock(return_value="https://blob.example/report.md")
        manager, registry = _make_manager(registry=registry)

        success, payload = await manager.save_artifact(name="report.md", content="hello world")

        assert success is True
        body = json.loads(payload)
        assert body["artifact_id"] == "art-1"
        assert body["version"] == 1
        assert body["deduplicated"] is False
        registry.register_output.assert_awaited_once()
        _, kwargs = registry.register_output.call_args
        assert kwargs["content"] == b"hello world"
        assert kwargs["conversation_id"] == "conv-1"

    async def test_decodes_base64_content(self) -> None:
        metadata = _make_metadata()
        registry = MagicMock()
        registry.register_output = AsyncMock(return_value=(metadata, None))
        manager, registry = _make_manager(registry=registry)

        raw = b"\x89PNG-bytes"
        success, _ = await manager.save_artifact(
            name="chart.png", content=base64.b64encode(raw).decode(), is_base64=True,
        )

        assert success is True
        _, kwargs = registry.register_output.call_args
        assert kwargs["content"] == raw

    async def test_invalid_base64_returns_error_without_calling_registry(self) -> None:
        registry = MagicMock()
        registry.register_output = AsyncMock()
        manager, registry = _make_manager(registry=registry)

        success, payload = await manager.save_artifact(name="x.bin", content="not-base64!!", is_base64=True)

        assert success is False
        assert "Invalid base64" in json.loads(payload)["error"]
        registry.register_output.assert_not_awaited()

    async def test_reports_deduplication_when_content_unchanged(self) -> None:
        metadata = _make_metadata(version=3)
        version = ArtifactVersion(
            version=3, size_bytes=5, content_hash="h", mime_type="text/markdown",
            created_at=1, deduplicated=True,
        )
        registry = MagicMock()
        registry.register_output = AsyncMock(return_value=(metadata, version))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.save_artifact(name="report.md", content="same content")
        body = json.loads(payload)
        assert success is True
        assert body["deduplicated"] is True

    async def test_size_cap_violation_surfaces_as_error(self) -> None:
        registry = MagicMock()
        registry.register_output = AsyncMock(side_effect=ValueError("Artifact content exceeds cap"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.save_artifact(name="big.bin", content="x")
        assert success is False
        assert "exceeds cap" in json.loads(payload)["error"]

    async def test_missing_registry_returns_error(self) -> None:
        manager = ArtifactManager({"org_id": "org-1", "user_id": "user-1", "conversation_id": "conv-1"})
        success, payload = await manager.save_artifact(name="x.txt", content="hi")
        assert success is False
        assert "unavailable" in json.loads(payload)["error"]

    async def test_missing_conversation_id_returns_error(self) -> None:
        manager, _ = _make_manager(conversation_id=None)
        success, payload = await manager.save_artifact(name="x.txt", content="hi")
        assert success is False
        assert "unavailable" in json.loads(payload)["error"]


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class TestBinaryDocumentsMustBeReal:
    async def test_plain_text_under_a_docx_name_is_refused(self) -> None:
        manager, registry = _make_manager()
        registry.register_output = AsyncMock()

        success, payload = await manager.save_artifact(name="minutes.docx", content="# Minutes\nAll agreed.")

        assert success is False
        error = json.loads(payload)["error"]
        assert "not a real Word file" in error
        assert "run_code" in error
        registry.register_output.assert_not_awaited()

    async def test_plain_text_with_a_docx_mime_type_is_refused(self) -> None:
        manager, registry = _make_manager()
        registry.register_output = AsyncMock()

        success, _ = await manager.save_artifact(name="minutes", content="text", mime_type=DOCX_MIME)

        assert success is False
        registry.register_output.assert_not_awaited()

    async def test_a_pdf_mime_type_in_another_case_or_with_parameters_is_checked(self) -> None:
        manager, registry = _make_manager()
        registry.register_output = AsyncMock()

        for mime_type in ("Application/PDF", "application/pdf; charset=binary"):
            success, payload = await manager.save_artifact(name="report", content="text", mime_type=mime_type)

            assert success is False
            assert "not a real PDF file" in json.loads(payload)["error"]
        registry.register_output.assert_not_awaited()

    async def test_a_real_docx_is_saved(self) -> None:
        registry = MagicMock()
        registry.register_output = AsyncMock(return_value=(_make_metadata(name="minutes.docx"), None))
        manager, registry = _make_manager(registry=registry)
        docx = b"PK\x03\x04" + b"rest-of-the-zip"

        success, _ = await manager.save_artifact(
            name="Minutes.DOCX", content=base64.b64encode(docx).decode(), is_base64=True, mime_type=DOCX_MIME,
        )

        assert success is True
        assert registry.register_output.call_args.kwargs["content"] == docx

    async def test_text_under_a_pdf_name_is_refused(self) -> None:
        manager, registry = _make_manager()
        registry.register_output = AsyncMock()

        success, payload = await manager.save_artifact(name="report.pdf", content="Quarterly report")

        assert success is False
        assert "not a real PDF file" in json.loads(payload)["error"]
        registry.register_output.assert_not_awaited()

    async def test_a_zip_under_a_pdf_name_is_refused_even_with_a_word_mime_type(self) -> None:
        manager, registry = _make_manager()
        registry.register_output = AsyncMock()

        success, payload = await manager.save_artifact(
            name="notes.pdf", content=base64.b64encode(b"PK\x03\x04zip").decode(), is_base64=True,
            mime_type=DOCX_MIME,
        )

        assert success is False
        assert "not a real PDF file" in json.loads(payload)["error"]
        registry.register_output.assert_not_awaited()

    async def test_updating_a_docx_artifact_with_text_is_refused(self) -> None:
        registry = MagicMock()
        registry.resolve = AsyncMock(return_value=_make_metadata(name="minutes.docx", mime_type=DOCX_MIME))
        registry.add_version = AsyncMock()
        manager, registry = _make_manager(registry=registry)

        success, payload = await manager.update_artifact(artifact_id="art-1", content="new text")

        assert success is False
        assert "not a real Word file" in json.loads(payload)["error"]
        registry.add_version.assert_not_awaited()


class TestUpdateArtifact:
    async def test_updates_existing_artifact(self) -> None:
        metadata = _make_metadata(version=2)
        version = ArtifactVersion(
            version=2, size_bytes=5, content_hash="h", mime_type="text/markdown", created_at=1,
        )
        registry = MagicMock()
        registry.add_version = AsyncMock(return_value=(version, metadata))
        registry.get_download_url = AsyncMock(return_value="https://blob.example/report.md")
        manager, registry = _make_manager(registry=registry)

        success, payload = await manager.update_artifact(artifact_id="art-1", content="new content")

        assert success is True
        body = json.loads(payload)
        assert body["version"] == 2
        registry.add_version.assert_awaited_once()
        _, kwargs = registry.add_version.call_args
        assert kwargs["artifact_id"] == "art-1"
        assert kwargs["content"] == b"new content"

    async def test_not_found_returns_clear_error(self) -> None:
        registry = MagicMock()
        registry.add_version = AsyncMock(side_effect=ArtifactNotFoundError("nope"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.update_artifact(artifact_id="ghost", content="x")
        assert success is False
        assert "No artifact found" in json.loads(payload)["error"]
        # Tells the model not to retry an artifact the user deleted.
        assert "may have been deleted" in json.loads(payload)["error"]

    async def test_access_denied_returns_permission_error(self) -> None:
        registry = MagicMock()
        registry.add_version = AsyncMock(side_effect=AccessDeniedError("nope"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.update_artifact(artifact_id="art-1", content="x")
        assert success is False
        assert "permission" in json.loads(payload)["error"]

    async def test_version_conflict_is_reported_not_silently_overwritten(self) -> None:
        registry = MagicMock()
        registry.add_version = AsyncMock(
            side_effect=VersionConflictError("Artifact art-1 is at version 3, but caller expected 2")
        )
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.update_artifact(
            artifact_id="art-1", content="x", expected_version=2,
        )
        assert success is False
        assert "expected 2" in json.loads(payload)["error"]


class TestGetArtifactDownloadUrl:
    async def test_returns_url_on_success(self) -> None:
        registry = MagicMock()
        registry.get_download_url = AsyncMock(return_value="https://blob.example/x")
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.get_artifact_download_url(artifact_id="art-1")
        assert success is True
        assert json.loads(payload)["download_url"] == "https://blob.example/x"

    async def test_not_found(self) -> None:
        registry = MagicMock()
        registry.get_download_url = AsyncMock(side_effect=ArtifactNotFoundError("nope"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.get_artifact_download_url(artifact_id="ghost")
        assert success is False
        assert "No artifact found" in json.loads(payload)["error"]
        # Tells the model not to retry an artifact the user deleted.
        assert "may have been deleted" in json.loads(payload)["error"]

    async def test_access_denied(self) -> None:
        registry = MagicMock()
        registry.get_download_url = AsyncMock(side_effect=AccessDeniedError("nope"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.get_artifact_download_url(artifact_id="art-1")
        assert success is False
        assert "permission" in json.loads(payload)["error"]


def _record_graph(
    *, record: SimpleNamespace | None, has_edge: bool = False, acl_access: bool = False,
    access: InMemoryRecordAccess | None = None,
) -> MagicMock:
    graph = MagicMock()
    graph.get_record_by_id = AsyncMock(return_value=record)
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey-1"})
    graph.get_edge = AsyncMock(return_value={"role": "READER"} if has_edge else None)
    # The record's connector ("conn-1"), of the type its source name names: the link rule reads the app.
    own = getattr(getattr(record, "connector_name", None), "value", getattr(record, "connector_name", None))
    graph.get_document = AsyncMock(return_value={"_key": "conn-1", "name": "Files", "type": own or "S3", "isActive": True})
    access = (access or InMemoryRecordAccess()).user("user-1", "org-1")
    if record is not None:
        access.record(record.id, record.org_id, isDeleted=getattr(record, "is_deleted", False))
        if acl_access:
            access.grant(record.id, org=record.org_id)
    access.serve(graph)
    return graph


def _upload_record(**overrides) -> SimpleNamespace:
    fields = {
        "id": "rec-1", "org_id": "org-1", "origin": OriginTypes.UPLOAD,
        "external_record_id": "doc-1", "record_name": "salaries.xlsx",
        "mime_type": "application/vnd.ms-excel", "weburl": "https://drive.example/x", "hide_weburl": False,
        "record_type": RecordType.FILE, "is_placeholder": False, "connector_id": "conn-1",
        "connector_name": Connectors.GOOGLE_DRIVE,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _unpack(out: ToolOutput | tuple[bool, str]) -> tuple[bool, str]:
    """``(success, payload)`` of the download-link tool, whose answer is a ``ToolOutput``."""
    if isinstance(out, ToolOutput):
        return out.success, out.data if out.success else out.error
    return out


def _connector_blob(frontend: str | None = "https://app.example") -> MagicMock:
    blob = MagicMock()
    blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
    blob.get_record_page_url = AsyncMock(return_value="https://app.example/record/rec-1")
    blob.config_service.get_config = AsyncMock(return_value={"frontend": {"publicEndpoint": frontend}} if frontend else {})
    return blob


class TestGetRecordDownloadUrl:
    async def test_user_without_access_gets_no_signed_url(self) -> None:
        # A signed URL needs no bearer token, so org membership alone must not mint one.
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        access = InMemoryRecordAccess()
        graph = _record_graph(record=_upload_record(), access=access)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is False
        assert "No record found" in json.loads(payload)["error"]
        blob.get_download_url.assert_not_awaited()
        assert access.asked_about == [("user-1", "org-1", "rec-1")]

    async def test_connector_record_details_hidden_without_access(self) -> None:
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR))
        manager, _ = _make_manager(graph_provider=graph)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        body = json.loads(payload)
        assert success is False
        assert "source_url" not in body and "file_name" not in body

    async def test_record_in_another_org_is_denied(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(org_id="org-2"), has_edge=True, acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, _ = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is False
        blob.get_download_url.assert_not_awaited()

    async def test_direct_permission_edge_alone_gets_no_signed_url(self) -> None:
        """The access check decides; a direct edge the check does not admit
        (a STRICT or RESTRICTED record, a closed connector gate) is not enough."""
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), has_edge=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, _ = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is False
        blob.get_download_url.assert_not_awaited()

    async def test_accessible_record_gets_signed_url(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        body = json.loads(payload)
        assert success is True
        assert (body["download_url"], body["url_type"]) == ("https://s3.example/signed", "direct_download")
        blob.get_download_url.assert_awaited_once_with("org-1", "doc-1")
        # The answer gives the record's name, so it read the record.
        assert sources_read_of_state(manager.chat_state) == {"recordIds": ["rec-1"], "complete": True}

    async def test_record_outside_the_turns_scope_gets_no_signed_url(self) -> None:
        """Readable by the user, but outside the folder the turn is limited to."""
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        graph.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset({"rec-1"})))
        graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
        manager, _ = _make_manager(
            graph_provider=graph, blob_store=blob, filters={"apps": [], "kb": [], "records": ["folder-a"]},
        )

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is False
        assert "No record found" in json.loads(payload)["error"]
        blob.get_download_url.assert_not_awaited()

    @pytest.mark.parametrize(("people_ids", "minted"), [(["u-author"], True), (["u-someone-else"], False)])
    async def test_a_record_not_by_the_turns_people_gets_no_signed_url(self, people_ids, minted, monkeypatch) -> None:
        """Readable, in no limited source, but the turn names people: only a record by them gets a link."""
        from app.modules.retrieval.allowed_scope import frozen_scope

        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        graph.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "rec-1", "isFile": True}])
        # The record's own edges agree with the scope: by the author, not by anyone else.
        graph.get_record_ids_matching = AsyncMock(return_value=frozenset({"rec-1"}) if minted else frozenset())
        monkeypatch.setattr("app.modules.retrieval.people_filter.resolve_people_refs", AsyncMock(return_value=[
            {"userIds": people_ids, "personIds": [], "edgeTypes": ["AUTHORED_BY"]},
        ]))
        retrieval = MagicMock()
        mine = {"v-1": "rec-1"} if minted else {}
        retrieval.allowed_scope = AsyncMock(return_value=frozen_scope(checked=mine, accessible=mine, record_level=True)
                                            if mine else frozen_scope(early={"status": "empty_response"}))
        manager, _ = _make_manager(
            graph_provider=graph, blob_store=blob, retrieval_service=retrieval,
            filters={"kb": [], "people": [{"roles": ["author"], "ids": people_ids}]},
        )

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is minted
        if not minted:
            assert "No record found" in json.loads(payload)["error"]
            blob.get_download_url.assert_not_awaited()

    @pytest.mark.parametrize(("created_day", "minted"), [(15, True), (30, False)])
    async def test_a_record_outside_the_turns_dates_gets_no_signed_url(self, created_day, minted) -> None:
        """Readable, in no limited source, but the turn is dated: only a record inside the dates gets a link."""
        from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY

        day, base = 86_400_000, 1_760_000_000_000
        created = base + created_day * day
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        graph.get_nodes_by_field_in = AsyncMock(return_value=[{
            "id": "rec-1", "isFile": True, "mimeType": "text/plain", "orgId": "org-1", "origin": "CONNECTOR",
            "connectorId": "jira-1", "sourceCreatedAtTimestamp": created, "sourceLastModifiedTimestamp": created,
        }])
        manager, _ = _make_manager(
            graph_provider=graph, blob_store=blob, filters={"kb": []},
            **{TURN_TIME_RANGE_STATE_KEY: {
                "source_created_after_ms": base + 10 * day, "source_created_before_ms": base + 20 * day,
            }},
        )

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is minted
        if not minted:
            assert "No record found" in json.loads(payload)["error"]
            blob.get_download_url.assert_not_awaited()

    async def test_kb_access_without_direct_edge_gets_signed_url(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, _ = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is True

    async def test_trashed_record_gets_no_signed_url_despite_its_edge(self) -> None:
        # A trashed record keeps its permission edges so it can be restored.
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        graph = _record_graph(record=_upload_record(is_deleted=True), has_edge=True, acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is False
        assert "was deleted" in json.loads(payload)["error"]
        blob.get_download_url.assert_not_awaited()

    async def test_local_storage_links_to_the_record_page(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value=None)
        blob.get_record_page_url = AsyncMock(return_value="https://app.example/record/rec-1")
        graph = _record_graph(record=_upload_record(), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        body = json.loads(payload)
        assert success is True
        assert body["download_url"] == "https://app.example/record/rec-1"
        assert body["url_type"] == "record_page"
        blob.get_record_page_url.assert_awaited_once_with("rec-1")



class TestRecordDownloadLinksAreRemembered:
    """fetch_url sends the model back to the record for a link handed out here, so the answer cites the file."""

    async def test_signed_link_is_remembered(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed?X-Amz-Signature=abc")
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record(), acl_access=True), blob_store=blob)

        await manager.get_record_download_url(record_id="rec-1")

        issued = manager.chat_state[ISSUED_DOWNLOAD_LINKS_KEY]
        assert issued_file(issued, "https://s3.example/signed?X-Amz-Signature=abc") == IssuedFile("rec-1", "salaries.xlsx")

    async def test_record_page_link_is_remembered(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value=None)
        blob.get_record_page_url = AsyncMock(return_value="https://app.example/record/rec-1")
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record(), acl_access=True), blob_store=blob)

        await manager.get_record_download_url(record_id="rec-1")

        issued = manager.chat_state[ISSUED_DOWNLOAD_LINKS_KEY]
        assert issued_file(issued, "https://app.example/record/rec-1").record_id == "rec-1"

    async def test_links_from_several_calls_are_all_remembered(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(side_effect=["https://s3.example/a?sig=1", "https://s3.example/b?sig=2"])
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record(), acl_access=True), blob_store=blob)

        await manager.get_record_download_url(record_id="rec-1")
        await manager.get_record_download_url(record_id="rec-1")

        issued = manager.chat_state[ISSUED_DOWNLOAD_LINKS_KEY]
        assert issued_file(issued, "https://s3.example/a?sig=1") and issued_file(issued, "https://s3.example/b?sig=2")

    async def test_connector_record_remembers_its_page_link_not_its_source_link(self) -> None:
        """Its source link (a live web page for the web connector) stays readable through fetch_url."""
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=_connector_blob())

        await manager.get_record_download_url(record_id="rec-1")

        issued = manager.chat_state[ISSUED_DOWNLOAD_LINKS_KEY]
        assert issued_file(issued, "https://app.example/record/rec-1")
        assert not issued_file(issued, "https://drive.example/x")

    async def test_connector_record_gives_a_signed_in_link_and_its_source_link(self) -> None:
        blob = _connector_blob()
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        body = json.loads(payload)
        assert success is True
        assert body["url_type"] == "record_page"
        assert body["download_url"] == "https://app.example/record/rec-1"
        assert body["source_url"] == "https://drive.example/x"
        assert body["file_name"] == "salaries.xlsx"
        blob.get_record_page_url.assert_awaited_once_with("rec-1")
        blob.get_download_url.assert_not_awaited()

    @pytest.mark.parametrize(("connector", "link"), [
        ("ONEDRIVE", "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only%20-%20Layoffs/plan.docx"),
        ("SHAREPOINT ONLINE", "https://contoso.sharepoint.com/sites/hr/Shared%20Documents/Board%20Only%20-%20Layoffs/p.docx"),
        ("DROPBOX", "https://www.dropbox.com/home/Board%20Only%20-%20Layoffs/plan.docx"),
        (None, "https://drive.example/Board%20Only%20-%20Layoffs/x"),
    ])
    @pytest.mark.parametrize("shape", [{}, {"record_type": RecordType.TICKET}, {"preview_renderable": False}])
    async def test_a_source_link_that_may_spell_folders_is_never_given(
        self, connector: str | None, link: str, shape: dict,
    ) -> None:
        """A reader granted the file only must not learn the folders above it: not from the link, nor from a refusal's."""
        record = _upload_record(origin=OriginTypes.CONNECTOR, weburl=link, connector_name=connector, **shape)
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True), blob_store=_connector_blob())

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert "Board%20Only" not in payload
        body = json.loads(payload)
        assert "source_url" not in body and "source_url" not in str(body)
        assert success is (not shape)
        if success:
            assert body["download_url"] == "https://app.example/record/rec-1"

    @pytest.mark.parametrize("connector", [None, "NEW_CONNECTOR"])
    async def test_a_parsed_record_with_no_known_source_gives_no_source_link(self, connector: str | None) -> None:
        """The graph's parser reads a missing or unknown connectorName as the knowledge base, which keeps its link;
        the stored name decides the link, so a folder-spelling link is still left out."""
        from app.models.entities import FileRecord

        link = "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only%20-%20Layoffs/plan.docx"
        base = {
            "_key": "rec-1", "orgId": "org-1", "recordName": "plan.docx", "recordType": "FILE",
            "externalRecordId": "doc-1", "version": 1, "origin": "CONNECTOR", "connectorId": "conn-1",
            "mimeType": "application/pdf", "webUrl": link, "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }
        if connector is not None:
            base["connectorName"] = connector
        record = FileRecord.from_arango_record({"_key": "rec-1", "orgId": "org-1", "name": "plan.docx", "isFile": True}, base)
        graph = _record_graph(record=record, acl_access=True)
        graph.get_document = AsyncMock(return_value={"_key": "conn-1", "type": "OneDrive", "isActive": True})
        manager, _ = _make_manager(graph_provider=graph, blob_store=_connector_blob())

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is True
        assert "Board%20Only" not in payload and "source_url" not in json.loads(payload)

    async def test_connector_record_with_a_hidden_link_gives_no_source_link(self) -> None:
        """A link the record hides (an object-store console link) never reaches the model."""
        record = _upload_record(origin=OriginTypes.CONNECTOR, hide_weburl=True)
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True), blob_store=_connector_blob())

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is True
        assert "drive.example" not in payload
        assert "source_url" not in json.loads(payload)

    async def test_connector_record_source_link_is_made_absolute_as_the_record_context_does(self) -> None:
        record = _upload_record(origin=OriginTypes.CONNECTOR, weburl="/record/rec-1/preview")
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True), blob_store=_connector_blob())

        _, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert json.loads(payload)["source_url"] == "https://app.example/record/rec-1/preview"

    async def test_connector_record_relative_link_without_a_frontend_is_left_out(self) -> None:
        record = _upload_record(origin=OriginTypes.CONNECTOR, weburl="/record/rec-1/preview")
        blob = _connector_blob(frontend=None)
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True), blob_store=blob)

        success, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert success is True and "source_url" not in json.loads(payload)

    async def _connector_refusal(self, record: SimpleNamespace, app_doc: object = None) -> ToolOutput:
        graph = _record_graph(record=record, acl_access=True)
        if app_doc is not None:
            graph.get_document = app_doc
        blob = _connector_blob()
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)
        out = await manager.get_record_download_url(record_id="rec-1")
        assert isinstance(out, ToolOutput) and out.success is False
        blob.get_record_page_url.assert_not_awaited()
        assert not manager.chat_state.get(ISSUED_DOWNLOAD_LINKS_KEY)
        # The run names the record also when its download is refused.
        assert manager.chat_state[NAMED_STATE_KEY] == {"rec-1"}
        return out

    async def test_a_connector_record_that_is_not_a_file_gets_no_download_link(self) -> None:
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, record_type=RecordType.TICKET))
        body = json.loads(out.error)
        assert (out.error_code, dict(out.end_fields)) == ("invalid_call", {"reason": "not_a_file", "error_class": "bad_request"})
        assert body["source_url"] == "https://drive.example/x"

    @pytest.mark.parametrize("folder", [{"mime_type": "text/directory"}, {"is_file": False}])
    async def test_a_folder_gets_no_download_link(self, folder: dict) -> None:
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, **folder))
        assert (out.error_code, dict(out.end_fields)) == ("invalid_call", {"reason": "not_a_file", "error_class": "bad_request"})
        assert "folder" in json.loads(out.error)["error"]

    async def test_a_file_the_record_page_cannot_show_gets_no_download_link(self) -> None:
        """A web crawl's placeholder page is a FILE the app does not preview, so its page has no Download."""
        record = _upload_record(origin=OriginTypes.CONNECTOR, mime_type="text/html", is_file=True, preview_renderable=False)
        out = await self._connector_refusal(record)
        assert (out.error_code, dict(out.end_fields)) == ("invalid_call", {"reason": "not_a_file", "error_class": "bad_request"})
        assert json.loads(out.error)["source_url"] == "https://drive.example/x"

    async def test_a_hidden_link_stays_out_of_a_refusal(self) -> None:
        record = _upload_record(origin=OriginTypes.CONNECTOR, record_type=RecordType.TICKET, hide_weburl=True)
        out = await self._connector_refusal(record)
        assert "drive.example" not in out.error and "source_url" not in json.loads(out.error)

    async def test_a_placeholder_gets_no_download_link(self) -> None:
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, is_placeholder=True))
        assert (out.error_code, dict(out.end_fields)) == ("not_found", {"reason": "placeholder", "error_class": "not_found"})

    async def test_a_record_of_a_disabled_connector_gets_no_download_link(self) -> None:
        disabled = AsyncMock(return_value={"_key": "conn-1", "name": "Bucket", "type": "S3", "isActive": False})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), disabled)
        assert (out.error_code, dict(out.end_fields)) == ("unavailable", {"reason": "connector_disabled", "error_class": "conflict"})
        assert "disabled" in json.loads(out.error)["error"]

    async def test_a_record_of_a_removed_connector_gets_no_download_link(self) -> None:
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), AsyncMock(return_value=None))
        assert (out.error_code, dict(out.end_fields)) == ("not_found", {"reason": "connector_missing", "error_class": "not_found"})

    async def test_a_failed_connector_read_is_refused_as_unavailable(self) -> None:
        down = AsyncMock(side_effect=TimeoutError("graph down"))
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), down)
        assert (out.error_code, out.end_fields["reason"]) == ("unavailable", "connector_check_failed")

    async def test_a_connector_read_that_fails_quietly_is_not_read_as_removed(self) -> None:
        """The providers answer None for a failed read unless asked to raise: the check asks, so an outage is not a deletion."""

        async def provider_like(_key: str, _collection: str, _transaction: object = None, *, raise_on_error: bool = False) -> None:
            if raise_on_error:
                raise TimeoutError("graph down")

        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), AsyncMock(side_effect=provider_like))
        assert (out.error_code, out.end_fields["reason"]) == ("unavailable", "connector_check_failed")

    async def test_a_failed_page_link_is_refused_as_unavailable(self) -> None:
        blob = _connector_blob()
        blob.get_record_page_url = AsyncMock(side_effect=TimeoutError("config down"))
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput) and out.success is False
        assert (out.error_code, out.end_fields["reason"]) == ("unavailable", "page_url_failed")

    async def test_a_disabled_connector_refusal_still_gives_the_source_link(self) -> None:
        """The source link needs neither an enabled connector nor a PipesHub download, so a reader with access keeps it."""
        disabled = AsyncMock(return_value={"_key": "conn-1", "type": Connectors.GOOGLE_DRIVE.value, "isActive": False})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), disabled)
        assert out.end_fields["reason"] == "connector_disabled"
        assert json.loads(out.error)["source_url"] == "https://drive.example/x"

    @pytest.mark.parametrize("app_doc", [
        AsyncMock(return_value=None),
        AsyncMock(side_effect=TimeoutError("graph down")),
    ], ids=["removed", "read_failed"])
    @pytest.mark.parametrize("type_cached", [False, True], ids=["type_not_cached", "type_cached"])
    async def test_a_connector_refusal_for_an_app_not_known_gives_no_source_link(
        self, app_doc: AsyncMock, type_cached: bool,
    ) -> None:
        """The link rule keeps a link only for a known app of the record's source, so an app it cannot read keeps none,
        even while the type read before the app was removed is still cached."""
        if type_cached:
            remember_app_types({"conn-1": Connectors.GOOGLE_DRIVE.value})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR), app_doc)
        assert "drive.example" not in out.error and "source_url" not in json.loads(out.error)

    @pytest.mark.parametrize("record_fields, reason", [
        ({"is_placeholder": True}, "placeholder"),
        ({"record_type": RecordType.TICKET}, "not_a_file"),
        ({"mime_type": "text/html", "is_file": True, "preview_renderable": False}, "not_a_file"),
    ], ids=["placeholder", "not_a_file", "no_preview"])
    @pytest.mark.parametrize("app_doc", [
        AsyncMock(return_value=None),
        AsyncMock(side_effect=TimeoutError("graph down")),
    ], ids=["removed", "read_failed"])
    @pytest.mark.parametrize("type_cached", [False, True], ids=["type_not_cached", "type_cached"])
    async def test_a_record_refusal_for_an_app_not_known_keeps_its_reason_and_gives_no_source_link(
        self, record_fields: dict, reason: str, app_doc: AsyncMock, type_cached: bool,
    ) -> None:
        """The record's own refusals come first, as before, but read the app too: a removed or unreadable app keeps no link."""
        if type_cached:
            remember_app_types({"conn-1": Connectors.GOOGLE_DRIVE.value})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, **record_fields), app_doc)
        assert out.end_fields["reason"] == reason
        assert "drive.example" not in out.error and "source_url" not in json.loads(out.error)

    async def test_a_placeholder_of_a_disabled_connector_keeps_its_reason_and_source_link(self) -> None:
        disabled = AsyncMock(return_value={"_key": "conn-1", "type": Connectors.GOOGLE_DRIVE.value, "isActive": False})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, is_placeholder=True), disabled)
        assert out.end_fields["reason"] == "placeholder"
        assert json.loads(out.error)["source_url"] == "https://drive.example/x"

    @pytest.mark.parametrize("app_fields, record_fields, reason", [
        ({"isActive": False, "recordsWhenOff": "hide", "adminOffAt": 1}, {}, "connector_disabled"),
        ({"isActive": False, "recordsWhenOff": "hide", "adminOffAt": 1}, {"is_placeholder": True}, "placeholder"),
        ({"isActive": False, "status": "DELETING"}, {"is_placeholder": True}, "placeholder"),
    ], ids=["off_and_hidden", "off_and_hidden_placeholder", "deleting_placeholder"])
    async def test_an_app_whose_records_are_hidden_gives_no_source_link(
        self, app_fields: dict, record_fields: dict, reason: str,
    ) -> None:
        """An app the connector gate no longer serves hides its records, so a refusal read after it changed keeps no
        link, even while its type is still cached; the refusal's reason is unchanged."""
        remember_app_types({"conn-1": Connectors.GOOGLE_DRIVE.value})
        app = AsyncMock(return_value={"_key": "conn-1", "type": Connectors.GOOGLE_DRIVE.value, **app_fields})
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, **record_fields), app)
        assert out.end_fields["reason"] == reason
        assert "drive.example" not in out.error and "source_url" not in json.loads(out.error)

    async def test_a_placeholder_refusal_still_gives_the_source_link(self) -> None:
        out = await self._connector_refusal(_upload_record(origin=OriginTypes.CONNECTOR, is_placeholder=True))
        assert json.loads(out.error)["source_url"] == "https://drive.example/x"

    async def test_a_failed_page_link_still_gives_the_source_link(self) -> None:
        blob = _connector_blob()
        blob.get_record_page_url = AsyncMock(side_effect=TimeoutError("config down"))
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR), acl_access=True)
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput) and json.loads(out.error)["source_url"] == "https://drive.example/x"

    @pytest.mark.parametrize("page_fails", [True, False], ids=["page_link_failed", "answered"])
    async def test_an_active_app_being_deleted_gives_no_source_link_after_the_check(self, page_fails: bool) -> None:
        """An app is marked DELETING before it is turned off, so a file of it passes the download check; the page-link
        refusal and the answer both use the link that check decided, not the one read before it."""
        remember_app_types({"conn-1": Connectors.GOOGLE_DRIVE.value})
        blob = _connector_blob()
        if page_fails:
            blob.get_record_page_url = AsyncMock(side_effect=TimeoutError("config down"))
        graph = _record_graph(record=_upload_record(origin=OriginTypes.CONNECTOR), acl_access=True)
        graph.get_document = AsyncMock(return_value={
            "_key": "conn-1", "type": Connectors.GOOGLE_DRIVE.value, "isActive": True, "status": "DELETING",
        })
        manager, _ = _make_manager(graph_provider=graph, blob_store=blob)

        out = await manager.get_record_download_url(record_id="rec-1")

        text = out.error if page_fails else out.data
        assert out.success is not page_fails and (out.end_fields.get("reason") == "page_url_failed") is page_fails
        assert "drive.example" not in text and "source_url" not in json.loads(text)

    async def test_a_missing_record_is_refused_as_not_found(self) -> None:
        manager, _ = _make_manager(graph_provider=_record_graph(record=None))

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput) and out.success is False
        assert out.error_code == "not_found"
        assert out.end_fields == {"reason": "not_found", "error_class": "not_found"}

    async def test_a_record_without_access_is_refused_as_not_found_like_a_missing_one(self) -> None:
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record()))

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput)
        assert (out.error_code, dict(out.end_fields)) == ("not_found", {"reason": "not_found", "error_class": "not_found"})

    async def test_a_deleted_record_is_refused_as_deleted(self) -> None:
        record = _upload_record(is_deleted=True)
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True))

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput) and out.success is False
        assert "was deleted" in json.loads(out.error)["error"]
        assert (out.error_code, dict(out.end_fields)) == ("not_found", {"reason": "deleted", "error_class": "not_found"})

    async def test_an_upload_with_no_stored_file_is_refused_with_its_reason(self) -> None:
        record = _upload_record(external_record_id="")
        manager, _ = _make_manager(graph_provider=_record_graph(record=record, acl_access=True))

        out = await manager.get_record_download_url(record_id="rec-1")

        assert isinstance(out, ToolOutput)
        assert (out.error_code, dict(out.end_fields)) == ("not_found", {"reason": "no_content", "error_class": "not_found"})

    async def test_refused_request_remembers_nothing(self) -> None:
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record()), blob_store=blob)

        await manager.get_record_download_url(record_id="rec-1")

        assert not manager.chat_state.get(ISSUED_DOWNLOAD_LINKS_KEY)

    async def test_returned_payload_is_unchanged(self) -> None:
        """Artifacts embed `download_url`; remembering it must not change what the model gets."""
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://s3.example/signed")
        manager, _ = _make_manager(graph_provider=_record_graph(record=_upload_record(), acl_access=True), blob_store=blob)

        _, payload = _unpack(await manager.get_record_download_url(record_id="rec-1"))

        assert json.loads(payload) == {
            "success": True, "record_id": "rec-1", "download_url": "https://s3.example/signed",
            "file_name": "salaries.xlsx", "mime_type": "application/vnd.ms-excel", "url_type": "direct_download",
            "note": "Short-lived signed URL for an uploaded file. Can be embedded directly in artifacts.",
        }

class TestListArtifacts:
    async def test_files_that_cannot_be_read_are_told_as_that(self) -> None:
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(side_effect=RuntimeError("db down"))
        manager, _ = _make_manager(registry=registry)
        success, payload = await manager.list_artifacts()
        assert success is False
        assert "could not be read" in json.loads(payload)["error"] and "db down" not in payload

    async def test_lists_artifacts_with_lineage(self) -> None:
        metadata = _make_metadata(
            derived_from_code_artifact_id="code-1", derived_from_code_version=2,
        )
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[metadata])
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.list_artifacts()
        body = json.loads(payload)
        assert success is True
        assert body["count"] == 1
        entry = body["artifacts"][0]
        assert entry["artifact_id"] == "art-1"
        assert entry["derived_from_code_artifact_id"] == "code-1"
        assert entry["derived_from_code_version"] == 2

    async def test_the_listing_is_told_which_files_the_run_may_be_told_about(self) -> None:
        """In a run others read, the tool lists only the files every member may open and the ones the request
        picked, as the run's state says (`told_files`); outside a run, every file its asker may open."""
        told = ToldFiles(every_member_only=True, picked=frozenset({"art-1"}))
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[])
        manager, _ = _make_manager(registry=registry, **{TOLD_FILES_KEY: told})
        await manager.list_artifacts()
        assert registry.list_for_conversation.await_args.kwargs["told"] is told

        manager, _ = _make_manager(registry=registry)
        await manager.list_artifacts()
        assert registry.list_for_conversation.await_args.kwargs["told"] is None

    async def test_empty_conversation_returns_empty_list(self) -> None:
        registry = MagicMock()
        registry.list_for_conversation = AsyncMock(return_value=[])
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.list_artifacts()
        body = json.loads(payload)
        assert success is True
        assert body["count"] == 0
        assert body["artifacts"] == []


_PROGRAM = (
    "import PptxGenJS from 'pptxgenjs';\n"
    "const BRAND = { font: 'Georgia', accent: '#5B2C6F' };\n"
    "// ... styling the model must be able to see to preserve it ...\n"
)


class TestGetArtifactContent:
    """The tool that makes "update this / keep the same style" possible.

    Before it existed, a code artifact could be staged into the sandbox as a
    FILE but never read by the model, so a follow-up turn had nothing to edit
    and rewrote the program from scratch — losing the original's styling.
    """

    def _manager_with(self, content: bytes, **meta):
        fields = {
            "artifact_id": "code-1", "name": "code_abc123.ts",
            "artifact_type": ArtifactType.CODE,
            "mime_type": "application/typescript",
        }
        fields.update(meta)
        metadata = _make_metadata(**fields)
        registry = MagicMock()
        registry.resolve = AsyncMock(return_value=metadata)
        registry.get_content = AsyncMock(return_value=content)
        return _make_manager(registry=registry)

    async def test_returns_the_full_source(self) -> None:
        manager, _ = self._manager_with(_PROGRAM.encode())
        success, payload = await manager.get_artifact_content(artifact_id="code-1")

        assert success is True
        body = json.loads(payload)
        assert body["content"] == _PROGRAM
        assert body["truncated"] is False
        assert body["total_chars"] == len(_PROGRAM)
        assert body["name"] == "code_abc123.ts"

    async def test_accepts_a_derived_from_code_artifact_id(self) -> None:
        """The reminder hands the model an ID, not a name — `resolve` takes
        either, and the tool must pass the ref through untouched."""
        manager, registry = self._manager_with(_PROGRAM.encode())
        await manager.get_artifact_content(artifact_id="4bc1ae97-derived-id")

        assert registry.resolve.await_args.kwargs["ref"] == "4bc1ae97-derived-id"
        assert registry.resolve.await_args.kwargs["conversation_id"] == "conv-1"

    async def test_truncates_long_content_and_says_so(self) -> None:
        manager, _ = self._manager_with(("x" * 5000).encode())
        success, payload = await manager.get_artifact_content(
            artifact_id="code-1", max_chars=1000,
        )

        body = json.loads(payload)
        assert success is True
        assert len(body["content"]) == 1000
        assert body["truncated"] is True
        assert body["total_chars"] == 5000
        # A prefix silently presented as the whole file is the failure mode
        # this tool exists to avoid, so the response must be explicit.
        assert "1000" in body["note"] and "5000" in body["note"]

    async def test_offset_pages_through_a_long_file(self) -> None:
        manager, _ = self._manager_with(b"ABCDEFGHIJ")
        _, payload = await manager.get_artifact_content(
            artifact_id="code-1", max_chars=4, offset=4,
        )
        body = json.loads(payload)
        assert body["content"] == "EFGH"
        assert body["offset"] == 4
        assert body["truncated"] is True

    async def test_reading_to_the_end_is_not_marked_truncated(self) -> None:
        manager, _ = self._manager_with(b"ABCDEFGHIJ")
        _, payload = await manager.get_artifact_content(
            artifact_id="code-1", max_chars=6, offset=4,
        )
        assert json.loads(payload)["truncated"] is False

    async def test_binary_is_refused_with_a_usable_alternative(self) -> None:
        """A PDF in the context window is wasted tokens and can wedge the
        turn; the model needs to be told where to go instead."""
        manager, _ = self._manager_with(
            b"%PDF-1.4\x00\xff\xfe binary", mime_type="application/pdf", name="deck.pdf",
        )
        success, payload = await manager.get_artifact_content(artifact_id="code-1")

        assert success is False
        body = json.loads(payload)
        assert "binary" in body["error"]
        assert "get_artifact_download_url" in body["error"]
        assert "content" not in body

    async def test_missing_artifact_reports_the_ref(self) -> None:
        registry = MagicMock()
        registry.resolve = AsyncMock(side_effect=ArtifactNotFoundError("nope"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.get_artifact_content(artifact_id="ghost")
        assert success is False
        assert "ghost" in json.loads(payload)["error"]
        # Tells the model not to retry an artifact the user deleted.
        assert "may have been deleted" in json.loads(payload)["error"]

    async def test_access_denied_is_not_swallowed(self) -> None:
        registry = MagicMock()
        registry.resolve = AsyncMock(side_effect=AccessDeniedError("denied"))
        manager, _ = _make_manager(registry=registry)

        success, payload = await manager.get_artifact_content(artifact_id="someone-elses")
        assert success is False
        assert "permission" in json.loads(payload)["error"].lower()

    async def test_max_chars_cannot_exceed_the_ceiling(self) -> None:
        """A caller asking for 10 million characters must not be able to
        blow the context window."""
        from app.agents.actions.artifacts.artifacts import _MAX_ARTIFACT_CONTENT_CHARS

        manager, _ = self._manager_with(("x" * 100_000).encode())
        _, payload = await manager.get_artifact_content(
            artifact_id="code-1", max_chars=10_000_000,
        )
        assert len(json.loads(payload)["content"]) == _MAX_ARTIFACT_CONTENT_CHARS

    async def test_unavailable_registry_degrades_cleanly(self) -> None:
        manager, _ = _make_manager()
        manager._registry = lambda: None
        success, payload = await manager.get_artifact_content(artifact_id="code-1")
        assert success is False
        assert "unavailable" in json.loads(payload)["error"]


class TestGetArtifactContentBoundsTheFetch:
    """`registry.get_content()` pulls the WHOLE blob into memory before
    anything is decoded or sliced, so `max_chars` bounds the response but not
    the read. A multi-hundred-MB artifact would be fetched and decoded in
    full just to return 40 000 characters of it.

    `ArtifactMetadata.size_bytes` is known before the fetch, so the check
    belongs there — no blob retrieved and no decode attempted.
    """

    def _manager_for(self, size_bytes: int):
        metadata = _make_metadata(
            artifact_id="big-1", name="huge.csv", mime_type="text/csv",
            size_bytes=size_bytes,
        )
        registry = MagicMock()
        registry.resolve = AsyncMock(return_value=metadata)
        registry.get_content = AsyncMock(return_value=b"x" * 10)
        return _make_manager(registry=registry)

    async def test_oversized_artifact_is_refused_without_fetching(self) -> None:
        from app.agents.actions.artifacts.artifacts import _MAX_ARTIFACT_FETCH_BYTES

        manager, registry = self._manager_for(_MAX_ARTIFACT_FETCH_BYTES + 1)
        success, payload = await manager.get_artifact_content(artifact_id="big-1")

        assert success is False
        registry.get_content.assert_not_awaited(), "the blob must never be read"
        body = json.loads(payload)
        assert "too large" in body["error"].lower()
        assert "get_artifact_download_url" in body["error"]

    async def test_normal_sized_artifact_is_unaffected(self) -> None:
        manager, registry = self._manager_for(10)
        success, _ = await manager.get_artifact_content(artifact_id="big-1")
        assert success is True
        registry.get_content.assert_awaited_once()

    async def test_unknown_size_still_reads(self) -> None:
        """Artifacts written before `size_bytes` was recorded report 0. A
        missing size is not evidence of a large file, and refusing on it
        would make old artifacts permanently unreadable."""
        manager, registry = self._manager_for(0)
        success, _ = await manager.get_artifact_content(artifact_id="big-1")
        assert success is True
        registry.get_content.assert_awaited_once()

    async def test_paging_a_large_but_allowed_file_still_works(self) -> None:
        """The fetch ceiling has to sit well above `max_chars`, or `offset`
        paging through a legitimately long program would be impossible."""
        from app.agents.actions.artifacts.artifacts import (
            _MAX_ARTIFACT_CONTENT_CHARS,
            _MAX_ARTIFACT_FETCH_BYTES,
        )

        assert _MAX_ARTIFACT_FETCH_BYTES > _MAX_ARTIFACT_CONTENT_CHARS * 4


class TestRecordDownloadUrlChecksAccess:
    """The record id comes from the model, so a signed URL (or a connector
    record's name and source URL) is only handed out after the permission check
    the record routes use -- not after an org check alone."""

    @staticmethod
    def _manager(allowed) -> tuple:
        from types import SimpleNamespace

        from app.config.constants.arangodb import OriginTypes

        record = SimpleNamespace(
            id="rec-1", org_id="org-1", origin=OriginTypes.UPLOAD, external_record_id="blob-1",
            record_name="f.pdf", mime_type="application/pdf", weburl=None,
        )
        graph = MagicMock()
        graph.get_record_by_id = AsyncMock(return_value=record)
        access = InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-1", origin="UPLOAD")
        (access.grant("rec-1", user="user-1") if allowed else access).serve(graph)
        graph.access = access
        blob = MagicMock()
        blob.get_download_url = AsyncMock(return_value="https://signed/url")
        manager = ArtifactManager({"org_id": "org-1", "user_id": "user-1",
                                   "graph_provider": graph, "blob_store": blob})
        return manager, graph, blob

    @pytest.mark.asyncio
    async def test_denied_record_gets_no_url(self) -> None:
        manager, graph, blob = self._manager(allowed=None)
        ok, payload = _unpack(await manager.get_record_download_url("rec-1"))
        assert not ok
        assert graph.access.asked_about == [("user-1", "org-1", "rec-1")]
        blob.get_download_url.assert_not_called()
        denied = json.loads(payload)["error"]

        graph.get_record_by_id = AsyncMock(return_value=None)
        _, missing = _unpack(await manager.get_record_download_url("rec-1"))
        assert json.loads(missing)["error"] == denied    # no existence oracle (P9)

    @pytest.mark.asyncio
    async def test_accessible_record_gets_its_url(self) -> None:
        manager, _, blob = self._manager(allowed={"record": {}})
        ok, payload = _unpack(await manager.get_record_download_url("rec-1"))
        assert ok and json.loads(payload)["download_url"] == "https://signed/url"
        blob.get_download_url.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_graph_outage_is_not_reported_as_a_missing_record(self, caplog: pytest.LogCaptureFixture) -> None:
        """F58: the provider answered None for a failed read, so an outage read as "No record found"."""
        manager, graph, blob = self._manager(allowed={"record": {}})
        down = ServiceUnavailable("Couldn't connect to 10.0.0.7:7687")  # a driver error: the db layer hides its text
        _, cls, _, hide = describe_neo4j_error(down)
        mark_error(down, cls, hide_text=hide)
        graph.get_record_by_id = AsyncMock(side_effect=down)
        with caplog.at_level(logging.DEBUG, logger="app.agents.actions.artifacts.artifacts"):
            ok, payload = _unpack(await manager.get_record_download_url("rec-1"))

        assert not ok
        assert json.loads(payload)["error"] == "Failed to look up record"
        graph.get_record_by_id.assert_awaited_once_with("rec-1", raise_on_error=True)
        blob.get_download_url.assert_not_called()
        [line] = [r for r in caplog.records if r.name == "app.agents.actions.artifacts.artifacts"]
        assert line.getMessage() == "artifact.download_url.failed"
        assert line.levelno == logging.WARNING
        assert line.error_class == "unavailable"
        assert line.record_id == "rec-1"
        assert getattr(line, "error_message", None) is None
        assert line.exc_info is None
        assert "10.0.0.7" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_reconnect_failure_logs_no_driver_text(self, caplog: pytest.LogCaptureFixture) -> None:
        """The client's own reconnect error is not hidden (its text is ours), but its driver cause names the server."""
        manager, graph, _ = self._manager(allowed={"record": {}})
        try:
            try:
                raise ServiceUnavailable("Couldn't connect to 10.0.0.7:7687")
            except ServiceUnavailable as cause:
                raise Neo4jUnavailableError("Neo4j reconnection failed") from cause
        except Neo4jUnavailableError as err:
            down = err
        _, cls, _, hide = describe_neo4j_error(down)  # the stamp the db layer gives it: unavailable, text not hidden
        mark_error(down, cls, hide_text=hide)
        graph.get_record_by_id = AsyncMock(side_effect=down)
        with caplog.at_level(logging.DEBUG, logger="app.agents.actions.artifacts.artifacts"):
            ok, payload = _unpack(await manager.get_record_download_url("rec-1"))

        assert not ok and json.loads(payload)["error"] == "Failed to look up record"
        [line] = [r for r in caplog.records if r.name == "app.agents.actions.artifacts.artifacts"]
        assert (line.getMessage(), line.levelno, line.error_class) == ("artifact.download_url.failed", logging.WARNING, "unavailable")
        assert getattr(line, "error_message", None) is None
        assert "10.0.0.7" not in caplog.text
