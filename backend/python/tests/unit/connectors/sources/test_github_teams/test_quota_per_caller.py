"""The commit-date backfill and the sync draw on one GitHub pool, under different contracts.

The backfill is started inside ``run_sync``. It must not inherit the sync's run id: under it ``ds_call`` waits a primary
limit out for up to an hour like the sync does, although the backfill's own contract is to stop and let the next sync
resume it. No request leaves the process: the HTTP layer is an ``httpx.MockTransport``.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.connectors.core.sync.run_context import reset_run_sync_id, set_run_sync_id
from app.connectors.sources.github_teams.repos import ReposSync
from app.connectors.sources.github_teams.runtime import RuntimeHelper
from app.sources.client.github.github import GitHubClient, GitHubClientViaToken
from app.sources.external.github.github_async import GitHubAsyncDataSource
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.anyio


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture()
def no_sleep() -> Iterator[AsyncMock]:
    with patch("app.connectors.sources.github_teams.runtime.asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


def _headers(*, remaining: int, reset_in: int, resource: str = "core", limit: int = 5000) -> dict:
    return {
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(int(time.time()) + reset_in),
        "x-ratelimit-resource": resource,
    }


def _data_source(handler) -> GitHubAsyncDataSource:
    inner = GitHubClientViaToken(token="dummy-token", per_page=90)
    inner.create_client()
    return GitHubAsyncDataSource(GitHubClient(inner), transport=httpx.MockTransport(handler))


class TestBackfillStopsAtARateLimit:
    async def test_a_backfill_started_by_a_sync_does_not_wait_out_the_reset(self, no_sleep: AsyncMock) -> None:
        """timestamps.py: "A rate limit stops the backfill run ... the next sync resumes it". Started inside
        run_sync, the task inherited the run id, so ds_call slept to the reset (sync cap 3660 s) instead."""
        graphql_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            graphql_calls.append(request.url.path)
            return httpx.Response(
                403,
                json={"message": "API rate limit exceeded for user ID 1."},
                headers=_headers(remaining=0, reset_in=1200, resource="graphql"),
            )

        c = make_mock_connector()
        ds = _data_source(handler)
        c.data_source = ds
        c.runtime = RuntimeHelper(c)
        repos = ReposSync(c)
        c.repos = repos
        repo = make_repo(repo_id=1)
        c.projects._resolve_repos_with_filters = AsyncMock(return_value=[repo])
        node = {
            "id": "n1", "externalRecordId": "/1/blob/README",
            "sourceCreatedAtTimestamp": None, "sourceLastModifiedTimestamp": None,
        }
        c.data_entities_processor.get_nodes_by_filters = AsyncMock(side_effect=[[node], [node], []])

        token = set_run_sync_id("run-1")  # what sync_runner binds around run_sync
        try:
            repos.timestamps.schedule()
            task = repos.timestamps._task
        finally:
            reset_run_sync_id(token)
        assert task is not None
        await task

        assert graphql_calls == ["/graphql"]
        assert [round(call.args[0]) for call in no_sleep.await_args_list] == []
        logged = " ".join(str(a) for call in c.logger.info.call_args_list for a in call.args)
        assert "paused" in logged
