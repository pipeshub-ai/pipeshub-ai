"""A spent core pool pauses the whole connector, and is logged once per reset window.

When the core pool is spent, or at the reserve, every call indexing would make is
refused until the reset, whatever record it is for. The stream's 429 then says so
(``X-Source-Paused-Scope: connector``), and indexing stops asking for the
connector's records until then instead of asking for each one. Any other 429 (a
secondary limit, another pool) keeps its per-record meaning. No request reaches
GitHub: the HTTP layer is an ``httpx.MockTransport``.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.runtime import RuntimeHelper
from app.connectors.sources.github_teams.streaming import StreamingHelper
from app.models.entities import TicketRecord
from app.sources.client.github.github import GitHubClient, GitHubClientViaToken
from app.sources.external.github.github_async import GitHubAsyncDataSource
from tests.unit.connectors.sources.test_github_teams.conftest import make_mock_connector

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.anyio

PRIMARY_MESSAGE = "API rate limit exceeded for user ID 1234."
SECONDARY_MESSAGE = "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."
REPO = "/repositories/42"
SEED = "/repos/acme/widgets/issues/1"
STREAMED = "/repos/acme/widgets/issues/7"
# Spelled out: the header is the contract between the connectors service and indexing.
SOURCE_PAUSED_SCOPE_HEADER = "X-Source-Paused-Scope"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_sleep() -> Iterator[AsyncMock]:
    with patch("app.connectors.sources.github_teams.runtime.asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


def _headers(*, remaining: int, reset_in: int = 1800, resource: str = "core", limit: int = 5000) -> dict[str, str]:
    return {
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(int(time.time()) + reset_in),
        "x-ratelimit-resource": resource,
    }


def _data_source(handler: Callable[[httpx.Request], httpx.Response]) -> GitHubAsyncDataSource:
    inner = GitHubClientViaToken(token="dummy-token", per_page=90)
    inner.create_client()
    return GitHubAsyncDataSource(GitHubClient(inner), transport=httpx.MockTransport(handler))


def _connector(ds: GitHubAsyncDataSource) -> MagicMock:
    c = make_mock_connector()
    c.data_source = ds
    c.runtime = RuntimeHelper(c)
    c.issues = IssuesSync(c)
    c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
    c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
    c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))
    return c


def _ticket() -> TicketRecord:
    return TicketRecord(
        id="r1", org_id="org-1", record_name="x", record_type="TICKET",
        version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
        external_record_id="42/issues/7", external_record_group_id="42-work-items",
    )


def _secondary() -> httpx.Response:
    return httpx.Response(403, json={"message": SECONDARY_MESSAGE},
                          headers={"retry-after": "120", **_headers(remaining=4000)})


def _primary() -> httpx.Response:
    return httpx.Response(403, json={"message": PRIMARY_MESSAGE}, headers=_headers(remaining=0))


def _ok(headers: dict[str, str]) -> httpx.Response:
    return httpx.Response(200, json={"number": 1, "title": "t", "body": "b"}, headers=headers)


# (seed response for issue 1, the streamed issue's response, header expected)
_CASES = {
    "reserve on core": (_ok(_headers(remaining=400)), _ok(_headers(remaining=399)), True),
    "github spent core": (_ok(_headers(remaining=4000)), _primary(), True),
    "secondary limit": (_ok(_headers(remaining=4000)), _secondary(), False),
    "spent search pool": (_ok(_headers(remaining=0, resource="search")), _secondary(), False),
    "graphql at reserve": (_ok(_headers(remaining=0, resource="graphql")), _secondary(), False),
}


async def _stream_for_indexing(seed: httpx.Response, streamed: httpx.Response) -> HTTPException:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == REPO:
            return httpx.Response(200, json={"id": 42, "name": "widgets", "owner": {"login": "acme"}},
                                  headers=_headers(remaining=4000))
        return seed if request.url.path == SEED else streamed

    ds = _data_source(handler)
    await ds.get_issue("acme", "widgets", 1)
    with streaming_for_indexing(), pytest.raises(HTTPException) as raised:
        await StreamingHelper(_connector(ds)).stream_record(_ticket())
    return raised.value


class TestStreamSaysWhenTheConnectorIsPaused:
    @pytest.mark.parametrize("case", list(_CASES))
    async def test_only_a_closed_core_pool_pauses_the_connector(self, case: str) -> None:
        seed, streamed, paused = _CASES[case]
        exc = await _stream_for_indexing(seed, streamed)

        assert exc.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        headers = exc.headers or {}
        assert "Retry-After" in headers
        assert (headers.get(SOURCE_PAUSED_SCOPE_HEADER) == "connector") is paused

    async def test_a_person_opening_a_record_is_not_told_about_a_pause(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"number": 1}, headers=_headers(remaining=0))

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)
        with pytest.raises(HTTPException) as raised:
            await StreamingHelper(_connector(ds)).stream_record(_ticket())

        assert raised.value.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert SOURCE_PAUSED_SCOPE_HEADER not in (raised.value.headers or {})

    async def test_a_refusal_that_is_not_a_rate_limit_is_never_marked(self) -> None:
        ds = _data_source(lambda request: _ok(_headers(remaining=0)))
        await ds.get_issue("acme", "widgets", 1)
        assert ds.paused_until("core") is not None
        with streaming_for_indexing(), patch.object(
            IssuesSync, "build_ticket_blocks", AsyncMock(side_effect=HTTPException(404, "gone"))
        ), pytest.raises(HTTPException) as gone:
            await StreamingHelper(_connector(ds)).stream_record(_ticket())

        assert gone.value.status_code == 404
        assert SOURCE_PAUSED_SCOPE_HEADER not in (gone.value.headers or {})


class TestPausedUntil:
    async def test_the_reset_while_core_is_at_the_reserve(self) -> None:
        reset_at = int(time.time()) + 1800
        headers = _headers(remaining=400)
        headers["x-ratelimit-reset"] = str(reset_at)
        ds = _data_source(lambda request: _ok(headers))
        assert ds.paused_until("core") is None
        await ds.get_issue("acme", "widgets", 1)
        assert ds.paused_until("core") == reset_at
        assert ds.paused_until("graphql") is None

    async def test_none_above_the_reserve_or_after_the_reset(self) -> None:
        ds = _data_source(lambda request: _ok(_headers(remaining=4000)))
        await ds.get_issue("acme", "widgets", 1)
        assert ds.paused_until("core") is None

        past = _data_source(lambda request: _ok(_headers(remaining=0, reset_in=-5)))
        await past.get_issue("acme", "widgets", 1)
        assert past.paused_until("core") is None

    async def test_the_free_rate_limit_endpoint_is_sent_past_the_reserve(self) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            if request.url.path == "/rate_limit":
                return httpx.Response(200, json={"resources": {}})
            return _ok(_headers(remaining=0))

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)
        res = await ds.get_rate_limit()

        assert res.success is True
        assert sent == [SEED, "/rate_limit"]


class TestOneWarningPerResetWindow:
    async def test_calls_refused_until_one_reset_log_one_warning_and_a_count(self) -> None:
        ds = _data_source(lambda request: _primary())
        c = _connector(ds)
        for number in range(50):
            res = await c.runtime.ds_call(ds.get_issue, "acme", "widgets", number)
            assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value

        assert len(c.logger.warning.call_args_list) == 1
        c.runtime.flush_refusals()
        [summary] = [call for call in c.logger.info.call_args_list if "left to a later retry" in call.args[0]]
        assert 49 in summary.args

    async def test_a_new_reset_window_logs_again_and_counts_the_old_one(self) -> None:
        reset_in = {"s": 1800}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"message": PRIMARY_MESSAGE},
                                  headers=_headers(remaining=0, reset_in=reset_in["s"]))

        ds = _data_source(handler)
        c = _connector(ds)
        for number in range(3):
            await c.runtime.ds_call(ds.get_issue, "acme", "widgets", number)
        # The reserve keeps refusing locally against the window it recorded; a new window comes from a new reset.
        c.runtime._refusals = (c.runtime._refusals[0] - 3600, c.runtime._refusals[1])
        await c.runtime.ds_call(ds.get_issue, "acme", "widgets", 9)

        assert len(c.logger.warning.call_args_list) == 2
        [summary] = [call for call in c.logger.info.call_args_list if "left to a later retry" in call.args[0]]
        assert 2 in summary.args

    async def test_cleanup_logs_the_count(self) -> None:
        ds = _data_source(lambda request: _primary())
        c = _connector(ds)
        for number in range(3):
            await c.runtime.ds_call(ds.get_issue, "acme", "widgets", number)
        c.runtime.flush_refusals()
        c.runtime.flush_refusals()

        summaries = [call for call in c.logger.info.call_args_list if "left to a later retry" in call.args[0]]
        assert len(summaries) == 1


class TestBudgetAtSyncStart:
    async def test_logs_core_and_graphql(self) -> None:
        reset = int(time.time()) + 600

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/rate_limit"
            return httpx.Response(200, json={"resources": {
                "core": {"limit": 5000, "remaining": 4200, "used": 800, "reset": reset},
                "graphql": {"limit": 5000, "remaining": 4990, "used": 10, "reset": reset},
                "search": {"limit": 30, "remaining": 30, "used": 0, "reset": reset},
            }})

        c = _connector(_data_source(handler))
        await c.runtime.log_rate_budget()

        [line] = [call for call in c.logger.info.call_args_list if "sync start" in call.args[0]]
        text = line.args[1]
        assert "core 4200/5000 left, 800 used" in text
        assert "graphql 4990/5000 left, 10 used" in text
        assert "search" not in text

    async def test_an_unreadable_answer_logs_nothing_and_does_not_raise(self) -> None:
        c = _connector(_data_source(lambda request: httpx.Response(500, json={"message": "boom"})))
        await c.runtime.log_rate_budget()
        assert not [call for call in c.logger.info.call_args_list if "sync start" in call.args[0]]
