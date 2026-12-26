"""``artifactOrphans`` erases the artifacts of conversations Node does not know, and nothing else."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.janitor.tasks.artifact_orphans import PATH, ArtifactOrphansTask
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx

ARTIFACTS = CollectionNames.ARTIFACTS.value
RECORDS = CollectionNames.RECORDS.value
GONE, DELETED, LIVE = "a" * 24, "b" * 24, "c" * 24


class Node:
    def __init__(self, status: int = 200, existing: list[str] | None = None) -> None:
        self.status, self.existing = status, existing or []
        self.calls: list[dict] = []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        assert url == f"http://node{PATH}"
        self.calls.append(json)
        return self.status, {"existing": self.existing}


class Blobs:
    def __init__(self) -> None:
        self.purged: list[str] = []

    async def purge_document(self, org_id: str, document_id: str) -> int:
        self.purged.append(document_id)
        return 1


@pytest.fixture(autouse=True)
def _endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))


def _config() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "secret"}
    return config


def _artifact(graph: FakeGraph, key: str, conversation: str | None, *, created: int = NOW - 30 * DAY) -> None:
    graph.put(ARTIFACTS, key, orgId="org-a", conversationId=conversation)
    graph.put(RECORDS, key, orgId="org-a", createdAtTimestamp=created, externalRecordId=f"doc-{key}")


def _graph() -> FakeGraph:
    graph = FakeGraph(["org-a"])
    _artifact(graph, "art-gone", GONE)
    _artifact(graph, "art-deleted", DELETED)
    _artifact(graph, "art-live", LIVE)
    _artifact(graph, "art-unscoped", None)
    return graph


async def test_erases_artifacts_of_conversations_node_does_not_know() -> None:
    graph, node, blobs = _graph(), Node(existing=[DELETED, LIVE]), Blobs()

    result = await ArtifactOrphansTask(node, blobs).run_batch(make_ctx(graph, config=_config()))

    assert node.calls == [{"ids": sorted([GONE, DELETED, LIVE])}]
    assert not graph.has(ARTIFACTS, "art-gone") and not graph.has(RECORDS, "art-gone")
    assert blobs.purged == ["doc-art-gone"]
    assert all(graph.has(ARTIFACTS, k) for k in ("art-deleted", "art-live", "art-unscoped"))
    assert result.deleted == 1 and result.cursor == {} and not result.more


async def test_young_artifacts_are_kept() -> None:
    graph = FakeGraph(["org-a"])
    _artifact(graph, "art-new", GONE, created=NOW - 1000)

    result = await ArtifactOrphansTask(Node(), Blobs()).run_batch(make_ctx(graph, config=_config()))

    assert graph.has(ARTIFACTS, "art-new") and result.skipped == 1 and result.deleted == 0


async def test_node_error_deletes_nothing_and_keeps_the_cursor() -> None:
    graph = _graph()

    result = await ArtifactOrphansTask(Node(status=500), Blobs()).run_batch(make_ctx(graph, config=_config()))

    assert graph.has(ARTIFACTS, "art-gone") and result.failed == 1
    assert result.cursor is None and not result.more


async def test_dry_run_only_counts() -> None:
    graph, blobs = _graph(), Blobs()

    result = await ArtifactOrphansTask(Node(existing=[DELETED, LIVE]), blobs).run_batch(
        make_ctx(graph, config=_config(), dry_run=True),
    )

    assert graph.has(ARTIFACTS, "art-gone") and not blobs.purged and result.deleted == 1


async def test_ids_that_are_not_node_session_ids_are_never_asked_about() -> None:
    graph, node = FakeGraph(["org-a"]), Node()
    _artifact(graph, "art-other", "slack-thread-1")

    await ArtifactOrphansTask(node, Blobs()).run_batch(make_ctx(graph, config=_config()))

    assert node.calls == [] and graph.has(ARTIFACTS, "art-other")
