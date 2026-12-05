"""``projectPurge`` walks the orgs and asks Node to purge each org's due projects."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import jwt
import pytest

from app.services.janitor.tasks.project_purge import PATH, ProjectPurgeTask
from tests.unit.services.janitor.support import DAY, NOW, FakeGraph, make_ctx


class Node:
    def __init__(self, *answers: tuple[int, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict, dict]] = []

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        self.calls.append((url, json, headers))
        return self.answers.pop(0) if self.answers else (200, {"found": 0, "purged": 0, "more": False})

    def org(self, index: int) -> str:
        token = self.calls[index][2]["Authorization"].removeprefix("Bearer ")
        return jwt.decode(token, options={"verify_signature": False})["orgId"]


@pytest.fixture(autouse=True)
def _endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))


def _config() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "secret"}
    return config


async def test_one_org_per_batch_with_the_window() -> None:
    node = Node((200, {"found": 2, "purged": 2, "more": False}))
    graph = FakeGraph(["org-a", "org-b"])

    result = await ProjectPurgeTask(node).run_batch(make_ctx(graph, config=_config()))

    url, body, _ = node.calls[0]
    assert url == f"http://node{PATH}" and node.org(0) == "org-a"
    assert body == {"deletedBefore": NOW - 30 * DAY, "deletedSince": NOW, "limit": 50, "dryRun": False}
    assert result.deleted == 2 and result.more and result.cursor == {"since": NOW, "org": "org-b"}


async def test_a_full_page_stays_on_the_org_and_the_last_org_ends_the_walk() -> None:
    node = Node((200, {"found": 50, "purged": 50, "more": True}), (200, {"found": 1, "purged": 1, "more": False}))
    graph = FakeGraph(["org-a"])

    first = await ProjectPurgeTask(node).run_batch(make_ctx(graph, config=_config()))
    second = await ProjectPurgeTask(node).run_batch(make_ctx(graph, config=_config(), cursor=first.cursor))

    assert first.cursor == {"since": NOW, "org": "org-a"} and first.more
    assert second.cursor == {"since": NOW} and not second.more


async def test_include_preexisting_and_dry_run_reach_node() -> None:
    node = Node((200, {"found": 3, "purged": 0, "more": False}))
    raw = {"tasks": {"projectPurge": {"includePreexisting": True}}}

    result = await ProjectPurgeTask(node).run_batch(
        make_ctx(FakeGraph(), config=_config(), raw=raw, dry_run=True, env={"PROJECT_PURGE_GRACE_SECONDS": "60"}),
    )

    body = node.calls[0][1]
    assert body["deletedSince"] is None and body["dryRun"] is True and body["deletedBefore"] == NOW - 60_000
    assert result.deleted == 3


async def test_a_node_failure_counts_against_the_org_and_moves_on() -> None:
    node = Node((503, None))
    ctx = make_ctx(FakeGraph(["org-a", "org-b"]), config=_config())

    result = await ProjectPurgeTask(node).run_batch(ctx)

    assert result.failed == 1 and result.cursor == {"since": NOW, "org": "org-b"}
    assert "org:org-a" in ctx.attempts._entries


async def test_the_since_marker_is_kept_across_batches() -> None:
    node = Node()
    cursor = {"since": NOW - 5 * DAY, "org": "org-a"}

    await ProjectPurgeTask(node).run_batch(make_ctx(FakeGraph(), config=_config(), cursor=cursor))

    assert node.calls[0][1]["deletedSince"] == NOW - 5 * DAY


def test_ships_dry_run() -> None:
    task = ProjectPurgeTask()
    assert (task.default_enabled, task.default_dry_run) == (True, True)
