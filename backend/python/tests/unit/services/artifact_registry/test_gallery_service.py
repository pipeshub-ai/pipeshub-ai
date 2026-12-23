"""Unit tests for ArtifactGalleryService."""

from unittest.mock import AsyncMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.authz.chat_content_access import NoChatContentAccess
from app.services.artifact_registry.access import (
    ArtifactNotFoundError,
    reader_edge,
)
from app.services.artifact_registry.gallery import (
    ArtifactGalleryService,
    ArtifactListQuery,
)
from app.services.artifact_registry.models import Actor
from tests.support.shared_chats import SharedChats

from .fakes import FakeGraphProvider


def _service(graph=None) -> ArtifactGalleryService:
    # Listing as the graph's own permissions grant it, whichever build is installed.
    return ArtifactGalleryService(graph or AsyncMock(), NoChatContentAccess())


def _actor() -> Actor:
    return Actor(org_id="org-1", user_id="auth-user-1")


def _row(**overrides):
    art_doc = {
        "name": "chart.png",
        "artifactType": "CHART",
        "conversationId": "conv-1",
        "visibility": "VISIBLE",
        "mimeType": "image/png",
        "sizeInBytes": 12,
        "logicalName": "chart.png",
        "contentHash": "abc",
        "versions": [
            {
                "registryVersion": 1,
                "storageVersion": 0,
                "contentHash": "aaa",
                "sizeBytes": 10,
                "createdAt": 50,
            },
            {
                "registryVersion": 2,
                "storageVersion": 1,
                "contentHash": "abc",
                "sizeBytes": 12,
                "createdAt": 200,
            },
        ],
        "description": "A chart",
        "sourceTool": "coding_sandbox",
        "isTemporary": False,
    }
    row = {
        "id": "art-1",
        "recordName": "chart.png",
        "recordType": "ARTIFACT",
        "mimeType": "image/png",
        "sizeInBytes": 12,
        "version": 2,
        "createdAtTimestamp": 100,
        "updatedAtTimestamp": 200,
        "artifactDoc": art_doc,
        "permission": {"role": "OWNER", "type": "USER"},
    }
    row.update(overrides)
    return row


@pytest.fixture
def graph():
    g = AsyncMock()
    g.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1", "id": "user-key-1"})
    return g


class TestGalleryList:
    @pytest.mark.asyncio
    async def test_maps_rows_and_pagination(self, graph):
        graph.list_accessible_artifacts = AsyncMock(return_value=([_row()], {"mine": 51, "shared": 0}))
        page = await _service(graph).list(_actor(), ArtifactListQuery(page=2, limit=50))
        assert page.page == 2
        assert page.limit == 50
        assert page.total_count == 51
        assert page.total_pages == 2
        assert page.items[0].artifact_id == "art-1"
        assert page.items[0].artifact_type == "CHART"
        graph.list_accessible_artifacts.assert_awaited_once()
        kwargs = graph.list_accessible_artifacts.await_args.kwargs
        assert kwargs["user_id"] == "user-key-1"
        assert kwargs["skip"] == 50

    @pytest.mark.asyncio
    async def test_empty(self, graph):
        graph.list_accessible_artifacts = AsyncMock(return_value=([], {"mine": 0, "shared": 0}))
        page = await _service(graph).list(_actor(), ArtifactListQuery())
        assert page.items == []
        assert page.total_pages == 0

    @pytest.mark.asyncio
    async def test_user_not_found(self, graph):
        graph.get_user_by_user_id = AsyncMock(return_value=None)
        with pytest.raises(ArtifactNotFoundError):
            await _service(graph).list(_actor(), ArtifactListQuery())

    @pytest.mark.asyncio
    async def test_strips_tool_result_from_type_filter(self, graph):
        graph.list_accessible_artifacts = AsyncMock(return_value=([], {"mine": 0, "shared": 0}))
        await _service(graph).list(
            _actor(),
            ArtifactListQuery(artifact_types=["IMAGE", "TOOL_RESULT"]),
        )
        kwargs = graph.list_accessible_artifacts.await_args.kwargs
        assert kwargs["artifact_types"] == ["IMAGE"]

    @pytest.mark.asyncio
    async def test_a_tab_pages_by_its_own_count_and_reports_every_tab(self, graph) -> None:
        graph.list_accessible_artifacts = AsyncMock(
            return_value=([_row(permission={"role": "READER", "type": "USER"})], {"mine": 3, "shared": 51})
        )
        graph.get_edges_to_node = AsyncMock(return_value=[reader_edge("user-key-1", "art-1", direct=True, chat=False, now=1)])
        page = await _service(graph).list(_actor(), ArtifactListQuery(ownership="shared", limit=50))
        assert graph.list_accessible_artifacts.await_args.kwargs["ownership"] == "shared"
        assert page.total_count == 51
        assert page.total_pages == 2
        assert page.counts == {"all": 54, "mine": 3, "shared": 51}
        assert page.items[0].role == "READER"

    @pytest.mark.asyncio
    async def test_a_file_of_a_chat_is_listed_and_shown_while_the_chat_opens(self, monkeypatch) -> None:
        chats = SharedChats(monkeypatch)
        graph = FakeGraphProvider()
        for user_id, key in (("auth-user-1", "user-key-1"), ("auth-user-2", "user-key-2")):
            graph.add_user(user_id, key=key)
        graph.edges["permission"] = [
            {"from_id": "user-key-2", "from_collection": "users", "to_id": "art-1", "role": "OWNER"},
            reader_edge("user-key-1", "art-1", direct=False, chat=True, now=1),
        ]
        row = _row(permission={"role": "READER", "type": "USER"})
        graph.list_accessible_artifacts = AsyncMock(side_effect=lambda **_: ([dict(row)], {"mine": 0, "shared": 1}))
        graph.get_artifact_detail = AsyncMock(side_effect=lambda *_: dict(row))
        service = _service(graph)

        chats.opens = {("org-1", "auth-user-1", "art-1")}
        assert [i.artifact_id for i in (await service.list(_actor(), ArtifactListQuery())).items] == ["art-1"]
        assert (await service.get(_actor(), "art-1")).artifact_id == "art-1"

        chats.opens = {("org-2", "auth-user-1", "art-1")}  # another organization's chat opens nothing here
        assert (await service.list(_actor(), ArtifactListQuery())).items == []
        with pytest.raises(ArtifactNotFoundError):
            await service.get(_actor(), "art-1")

        chats.failure = ConnectionError("refused")
        with pytest.raises(PermissionVerificationUnavailableError):
            await service.list(_actor(), ArtifactListQuery())
        with pytest.raises(PermissionVerificationUnavailableError):
            await service.get(_actor(), "art-1")

    @pytest.mark.asyncio
    async def test_an_unknown_ownership_lists_everything(self, graph) -> None:
        graph.list_accessible_artifacts = AsyncMock(return_value=([], {"mine": 2, "shared": 1}))
        page = await _service(graph).list(_actor(), ArtifactListQuery(ownership="theirs"))
        assert graph.list_accessible_artifacts.await_args.kwargs["ownership"] == "all"
        assert page.total_count == 3


class TestGalleryGet:
    @pytest.mark.asyncio
    async def test_happy_path(self, graph):
        graph.get_artifact_detail = AsyncMock(return_value=_row())
        detail = await _service(graph).get(_actor(), "art-1")
        assert detail.artifact_id == "art-1"
        assert len(detail.versions) == 2
        assert detail.source_tool == "coding_sandbox"
        assert detail.role == "OWNER"
        graph.get_artifact_detail.assert_awaited_once_with(
            "user-key-1", "org-1", "art-1"
        )

    @pytest.mark.asyncio
    async def test_missing_raises(self, graph):
        graph.get_artifact_detail = AsyncMock(return_value=None)
        with pytest.raises(ArtifactNotFoundError):
            await _service(graph).get(_actor(), "missing")

    @pytest.mark.asyncio
    async def test_staging_raises(self, graph):
        row = _row()
        row["artifactDoc"]["visibility"] = "STAGING"
        graph.get_artifact_detail = AsyncMock(return_value=row)
        with pytest.raises(ArtifactNotFoundError):
            await _service(graph).get(_actor(), "art-1")

    @pytest.mark.asyncio
    async def test_tool_result_raises(self, graph):
        row = _row()
        row["artifactDoc"]["artifactType"] = "TOOL_RESULT"
        graph.get_artifact_detail = AsyncMock(return_value=row)
        with pytest.raises(ArtifactNotFoundError):
            await _service(graph).get(_actor(), "art-1")

    @pytest.mark.asyncio
    async def test_list_versions_delegates(self, graph):
        graph.get_artifact_detail = AsyncMock(return_value=_row())
        versions = await _service(graph).list_versions(_actor(), "art-1")
        assert [v.version for v in versions] == [1, 2]
        graph.get_artifact_detail.assert_awaited_once_with(
            "user-key-1", "org-1", "art-1"
        )
