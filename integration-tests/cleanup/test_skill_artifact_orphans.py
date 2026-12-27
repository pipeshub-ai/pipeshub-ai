"""What a deleted skill or a vanished chat leaves behind, and the janitor sweeps that remove it.

Deleting a skill takes its versions in ``agentSkillVersions`` and its stored files with it; ``skillOrphans`` removes
versions a failed delete left once they are older than ``orphanGraphNodeMinAgeDays``. ``artifactOrphans`` erases artifacts whose chat no longer exists at all (Node does not know it, deleted
ones included); an artifact with no chat belongs to its owner and is left.

The stack shortens the windows and intervals (``DATA_RETENTION_ORPHAN_GRAPH_NODE_MIN_AGE_SECONDS``,
``JANITOR_*_INTERVAL_SECONDS`` in the integration Compose files). The artifact sweep is a dry run by default; its test
turns it on and puts the setting back.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Awaitable, Callable

import pytest
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from helper.data_retention import retention_changed
from helper.graph_provider import GraphProviderProtocol  # type: ignore[import-not-found]

pytestmark = [pytest.mark.integration, pytest.mark.cleanup, pytest.mark.asyncio(loop_scope="session")]

SWEEP_TIMEOUT_SEC = int(os.getenv("ORPHAN_SWEEP_IT_TIMEOUT", "600"))
LIVE = {"enabled": True, "dryRun": False}
SKILL_VERSIONS = "agentSkillVersions"
ARTIFACTS = "artifacts"


async def _until(check: Callable[[], Awaitable[bool]], what: str, timeout: float = SWEEP_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, f"timed out after {timeout}s waiting for {what}"
        await asyncio.sleep(10)


async def test_a_deleted_skill_takes_its_versions_with_it(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    name = f"it-orphan-{uuid.uuid4().hex[:8]}"
    made = client.request("POST", "/api/v1/skills", json={
        "name": name, "description": "A skill the cleanup test deletes.", "body": "# Checklist\n\n1. Freeze.\n",
    })
    if made.status_code == 403:
        pytest.skip(f"skills are off on this stack: {made.text[:200]}")
    assert made.status_code == 201, f"creating skill {name}: {made.status_code} {made.text[:300]}"
    resp = client.request("DELETE", f"/api/v1/skills/{name}")
    assert resp.status_code == 200, f"deleting skill {name}: {resp.status_code} {resp.text[:300]}"
    assert client.request("GET", f"/api/v1/skills/{name}").status_code == 404, "the deleted skill can still be read"
    left = await graph_provider.get_nodes_by_filters(SKILL_VERSIONS, {"orgId": client.org_id, "name": name})
    assert not left, f"the delete left versions of skill {name}: {left}"


async def test_artifacts_of_a_chat_that_no_longer_exists_are_erased(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    # No API removes a chat without its artifacts any more (a delete keeps the chat until its purge, which takes
    # them), so the leftover a chat removed some other way would leave is written straight into the graph.
    client = pipeshub_client
    orphan, owned = f"it-orphan-{uuid.uuid4().hex}", f"it-owned-{uuid.uuid4().hex}"
    await graph_provider.batch_upsert_nodes([
        {"id": orphan, "orgId": client.org_id, "name": "orphan.txt", "conversationId": uuid.uuid4().hex[:24]},
        {"id": owned, "orgId": client.org_id, "name": "owned.txt"},
    ], ARTIFACTS)
    try:
        with retention_changed(client, tasks={"artifactOrphans": LIVE}):
            async def erased() -> bool:
                return await graph_provider.get_document(orphan, ARTIFACTS) is None
            await _until(erased, f"artifactOrphans to erase artifact {orphan} of a chat that does not exist")
        assert await graph_provider.get_document(owned, ARTIFACTS) is not None, (
            "an artifact with no chat was erased; it belongs to its owner and must be left")
    finally:
        for key in (orphan, owned):
            if await graph_provider.get_document(key, ARTIFACTS) is not None:
                await graph_provider.delete_nodes([key], ARTIFACTS)
