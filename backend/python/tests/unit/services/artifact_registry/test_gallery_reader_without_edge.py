"""The gallery's detail of an artifact for a reader with no permission edge on it.

The file's download (`resolve_read_access`) lets the installed chat-content access open some versions of a chat's file
to a reader who holds no edge of their own. The detail (`GET /api/v1/artifacts/{id}` and its `/versions`) must give
that reader the same versions, and nothing more: before, it looked the artifact up through the reader's own edge
alone, so it answered "not found" for a file the reader could download. With the default access (graph edges alone)
it still answers "not found".
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.services.artifact_registry.access import ArtifactNotFoundError
from app.services.artifact_registry.gallery import ArtifactGalleryService
from app.services.artifact_registry.models import Actor

from .fakes import stored_provenance

ORG = "org-1"
FILE = "art-1"
CREATED = 1_797_671_466_422


class _ChatAccess(NoChatContentAccess):
    """Chat-content access that opens `opened` to `reader`, as a chat's answers would; graph edges grant chat content
    to their holder alone."""

    graph_grants_chat_content = False

    def __init__(self, reader: str, opened: list[int]) -> None:
        self._reader = reader
        self._opened = opened
        self.asked: list[tuple[str | None, object]] = []

    async def readable_chat_versions(self, graph, *, user_id, org_id, record, conversation_id=None, acl_version=None) -> list[int]:
        self.asked.append((user_id, record))
        return list(self._opened) if user_id == self._reader and org_id == ORG else []


def _record(**overrides) -> dict:
    return {
        "id": FILE, "orgId": ORG, "recordType": "ARTIFACT", "recordName": "launch-notes.txt", "mimeType": "text/plain",
        "sizeInBytes": 15, "version": 1, "createdAtTimestamp": CREATED, "updatedAtTimestamp": CREATED,
        "isDeleted": False, **overrides,
    }


def _artifact(**overrides) -> dict:
    return {
        "id": FILE, "name": "launch-notes.txt", "artifactType": "OTHER", "conversationId": "conv-1",
        "visibility": "VISIBLE", "isTemporary": False, "mimeType": "text/plain", "sizeInBytes": 15,
        "logicalName": "launch-notes.txt", "contentHash": "aa9f", "runId": "run-1",
        "provenance": stored_provenance([], [], []), **overrides,
    }


def _graph(record: dict | None = None, artifact: dict | None = None) -> AsyncMock:
    """A graph where the reader holds no edge on the file (the permission-first lookup finds nothing)."""
    graph = AsyncMock()
    graph.get_user_by_user_id.return_value = {"_key": "ukey-ben", "userId": "ben"}
    graph.get_artifact_detail.return_value = None
    docs = {CollectionNames.RECORDS.value: record or _record(), CollectionNames.ARTIFACTS.value: artifact or _artifact()}
    graph.get_document.side_effect = lambda key, collection: docs.get(collection) if key == FILE else None
    graph.get_nodes_by_field_in.return_value = [docs[CollectionNames.ARTIFACTS.value]]
    return graph


def _service(graph: AsyncMock, access: NoChatContentAccess) -> ArtifactGalleryService:
    return ArtifactGalleryService(graph, access)


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _user(graph, user_id, *, org_id=None) -> dict[str, str]:
        return {"_key": f"ukey-{user_id}", "userId": user_id}

    monkeypatch.setattr("app.services.artifact_registry.gallery.get_caller_user", _user)


class TestAReaderWithoutAnEdge:
    async def test_the_versions_chat_content_access_opens_are_the_detail(self) -> None:
        graph = _graph()
        access = _ChatAccess("ben", [1])

        detail = await _service(graph, access).get(Actor(org_id=ORG, user_id="ben"), FILE)

        # The scenario: no edge of Ben's, so only the chat-content access could open it.
        graph.get_artifact_detail.assert_awaited_once()
        assert access.asked == [("ben", FILE)]
        assert (detail.artifact_id, detail.version, detail.role) == (FILE, 1, None)
        assert [v.version for v in detail.versions] == [1]
        assert detail.conversation_id == "conv-1"

    async def test_the_versions_list_is_the_same(self) -> None:
        versions = await _service(_graph(), _ChatAccess("ben", [1])).list_versions(Actor(org_id=ORG, user_id="ben"), FILE)
        assert [v.version for v in versions] == [1]

    async def test_only_the_versions_opened_are_listed_and_described(self) -> None:
        graph = _graph(
            record=_record(version=3),
            artifact=_artifact(versions=[
                {"registryVersion": 1, "sizeBytes": 5, "contentHash": "h1", "createdAt": 10},
                {"registryVersion": 2, "sizeBytes": 6, "contentHash": "h2", "createdAt": 20},
                {"registryVersion": 3, "sizeBytes": 7, "contentHash": "h3", "createdAt": 30},
            ]),
        )
        detail = await _service(graph, _ChatAccess("ben", [1, 2])).get(Actor(org_id=ORG, user_id="ben"), FILE)

        assert [v.version for v in detail.versions] == [1, 2]
        assert (detail.version, detail.content_hash) == (2, "h2")

    async def test_a_version_update_between_its_two_reads_describes_the_version_opened_not_the_newer_one(self) -> None:
        # The record still says version 1; the artifact read just after it already has version 2 on top.
        graph = _graph(
            record=_record(version=1),
            artifact=_artifact(mimeType="text/markdown", sizeInBytes=99, contentHash="h2", versions=[
                {"registryVersion": 1, "sizeBytes": 5, "contentHash": "h1", "createdAt": 10, "mimeType": "text/plain"},
                {"registryVersion": 2, "sizeBytes": 99, "contentHash": "h2", "createdAt": 20, "mimeType": "text/markdown"},
            ]),
        )
        detail = await _service(graph, _ChatAccess("ben", [1])).get(Actor(org_id=ORG, user_id="ben"), FILE)

        assert [v.version for v in detail.versions] == [1]
        assert (detail.version, detail.content_hash, detail.size_in_bytes, detail.mime_type) == (1, "h1", 5, "text/plain")

    async def test_a_version_whose_sources_are_not_known_is_not_there(self) -> None:
        for known in (None, stored_provenance(None)):
            with pytest.raises(ArtifactNotFoundError):
                await _service(_graph(artifact=_artifact(provenance=known)), _ChatAccess("ben", [1])).get(
                    Actor(org_id=ORG, user_id="ben"), FILE,
                )

    async def test_someone_it_opens_nothing_to_is_told_it_is_not_found(self) -> None:
        with pytest.raises(ArtifactNotFoundError):
            await _service(_graph(), _ChatAccess("ben", [1])).get(Actor(org_id=ORG, user_id="eli"), FILE)

    async def test_with_graph_edges_alone_a_reader_without_one_is_told_it_is_not_found(self) -> None:
        # The default access grants by edge, so a row with no edge must not read as "every version granted".
        with pytest.raises(ArtifactNotFoundError):
            await _service(_graph(), NoChatContentAccess()).get(Actor(org_id=ORG, user_id="ben"), FILE)

    @pytest.mark.parametrize(
        ("record", "artifact"),
        [
            (_record(orgId="org-2"), _artifact()),
            (_record(isDeleted=True), _artifact()),
            (_record(recordType="FILE"), _artifact()),
            (_record(), _artifact(visibility="STAGING")),
            (_record(), _artifact(isTemporary=True)),
            (_record(), _artifact(artifactType="TOOL_RESULT")),
        ],
        ids=["another-org", "trashed", "not-an-artifact", "staging", "temporary", "tool-result"],
    )
    async def test_what_the_gallery_never_shows_stays_not_found(self, record: dict, artifact: dict) -> None:
        access = _ChatAccess("ben", [1])
        with pytest.raises(ArtifactNotFoundError):
            await _service(_graph(record, artifact), access).get(Actor(org_id=ORG, user_id="ben"), FILE)


class TestAFileNeverBumpedDatesItsOneVersion:
    async def test_its_version_is_dated_when_the_file_was_written_not_zero(self) -> None:
        detail = await _service(_graph(), _ChatAccess("ben", [1])).get(Actor(org_id=ORG, user_id="ben"), FILE)
        assert [(v.version, v.created_at) for v in detail.versions] == [(1, CREATED)]

    async def test_the_owners_detail_dates_it_too(self) -> None:
        graph = _graph()
        graph.get_artifact_detail.return_value = {
            **{k: _record()[k] for k in ("id", "recordName", "recordType", "mimeType", "sizeInBytes", "version",
                                         "createdAtTimestamp", "updatedAtTimestamp")},
            "artifactDoc": _artifact(), "permission": {"role": "OWNER", "type": "USER"},
        }
        detail = await _service(graph, _ChatAccess("ben", [])).get(Actor(org_id=ORG, user_id="dana"), FILE)
        assert [(v.version, v.created_at) for v in detail.versions] == [(1, CREATED)]
