"""GitHub rate limits are rate limits, not permission denials.

GitHub answers an exhausted primary limit ("API rate limit exceeded for user
ID ...") and a secondary limit with 403. Read as a 403, every such item was
streamed to indexing as "access denied" and marked FAILED for good. These
tests pin the classification, the bounded wait in ``ds_call``, the headroom
reserve that keeps PipesHub from draining the user's hourly budget, and the
status a rate-limited stream finally reports. No request reaches GitHub: the
HTTP layer is an ``httpx.MockTransport``.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
    reset_run_sync_id,
    set_run_sync_id,
)
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.runtime import RuntimeHelper
from app.connectors.sources.github_teams.streaming import StreamingHelper
from app.models.entities import TicketRecord
from app.sources.client.github.github import (
    GitHubClient,
    GitHubClientViaToken,
    GitHubResponse,
    github_retry_after_seconds,
    is_github_rate_limit,
)
from app.sources.external.github import github_async
from app.sources.external.github.github_async import (
    GitHubAsyncDataSource,
    rate_limit_reserve_exempt,
)
from tests.unit.connectors.sources.test_github_teams.conftest import make_mock_connector

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.anyio

PRIMARY_MESSAGE = "API rate limit exceeded for user ID 1234."
SECONDARY_MESSAGE = (
    "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."
)
DENIED_MESSAGE = "Resource not accessible by personal access token"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture()
def no_sleep() -> Iterator[AsyncMock]:
    with patch(
        "app.connectors.sources.github_teams.runtime.asyncio.sleep", new=AsyncMock()
    ) as sleep:
        yield sleep


def _data_source(handler) -> GitHubAsyncDataSource:
    inner = GitHubClientViaToken(token="dummy-token", per_page=90)
    inner.create_client()
    return GitHubAsyncDataSource(GitHubClient(inner), transport=httpx.MockTransport(handler))


def _budget_headers(*, remaining: int, reset_in: int, limit: int = 5000, resource: str = "core") -> dict:
    return {
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(int(time.time()) + reset_in),
        "x-ratelimit-resource": resource,
    }


def _primary_limit(reset_in: int) -> httpx.Response:
    return httpx.Response(
        403,
        json={"message": PRIMARY_MESSAGE},
        headers=_budget_headers(remaining=0, reset_in=reset_in),
    )


def _runtime_over(ds: GitHubAsyncDataSource) -> tuple[MagicMock, RuntimeHelper]:
    c = make_mock_connector()
    c.data_source = ds
    runtime = RuntimeHelper(c)
    c.runtime = runtime
    return c, runtime


class TestClassification:
    @pytest.mark.parametrize(
        ("status", "headers", "message"),
        [
            (429, {}, None),
            (403, {"X-RateLimit-Remaining": "0"}, None),
            (403, {"Retry-After": "60"}, None),
            (403, {}, PRIMARY_MESSAGE),
            (403, {}, SECONDARY_MESSAGE),
        ],
    )
    def test_rate_limits(self, status: int, headers: dict, message: str | None) -> None:
        assert is_github_rate_limit(status, headers, message) is True

    @pytest.mark.parametrize(
        ("status", "headers", "message"),
        [
            (403, {"x-ratelimit-remaining": "4999"}, DENIED_MESSAGE),
            (403, None, "Must have admin rights to Repository."),
            (404, {"x-ratelimit-remaining": "0"}, "Not Found"),
            (401, {}, "Bad credentials"),
            (None, {}, None),
        ],
    )
    def test_not_rate_limits(self, status: int | None, headers: dict | None, message: str | None) -> None:
        assert is_github_rate_limit(status, headers, message) is False

    def test_retry_after_wins_over_reset(self) -> None:
        headers = {"Retry-After": "30", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"}
        assert github_retry_after_seconds(headers) == 30

    def test_reset_counts_only_when_exhausted(self) -> None:
        now = 1_000_000.0
        assert github_retry_after_seconds(
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1000120"}, now=now
        ) == 120
        assert github_retry_after_seconds(
            {"x-ratelimit-remaining": "17", "x-ratelimit-reset": "1000120"}, now=now
        ) is None

    def test_accepts_httpx_headers(self) -> None:
        assert github_retry_after_seconds(httpx.Headers({"Retry-After": "5"})) == 5

    def test_response_property(self) -> None:
        assert GitHubResponse(success=False, status_code=403, retry_after_seconds=10).is_rate_limited
        assert GitHubResponse(success=False, status_code=403, api_message=SECONDARY_MESSAGE).is_rate_limited
        assert not GitHubResponse(success=False, status_code=403, api_message=DENIED_MESSAGE).is_rate_limited
        assert not GitHubResponse(success=True, status_code=429).is_rate_limited


class TestDataSourceReportsRateLimitsAs429:
    async def test_primary_limit(self) -> None:
        ds = _data_source(lambda request: _primary_limit(reset_in=1800))
        res = await ds.get_issue("acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert res.is_rate_limited is True
        assert res.api_message == PRIMARY_MESSAGE
        assert 1790 <= (res.retry_after_seconds or 0) <= 1800

    async def test_secondary_limit_with_retry_after(self) -> None:
        ds = _data_source(lambda request: httpx.Response(
            403, json={"message": SECONDARY_MESSAGE}, headers={"retry-after": "60"},
        ))
        res = await ds.get_issue("acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert res.retry_after_seconds == 60

    async def test_secondary_limit_body_only(self) -> None:
        ds = _data_source(lambda request: httpx.Response(403, json={"message": SECONDARY_MESSAGE}))
        res = await ds.get_issue("acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert res.retry_after_seconds is None

    async def test_permission_denial_stays_403(self) -> None:
        ds = _data_source(lambda request: httpx.Response(
            403, json={"message": DENIED_MESSAGE},
            headers=_budget_headers(remaining=4200, reset_in=1800),
        ))
        res = await ds.get_issue("acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.FORBIDDEN.value
        assert res.is_rate_limited is False
        assert res.retry_after_seconds is None


class TestReserve:
    async def test_stops_before_the_reserve_and_sends_nothing(self) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return httpx.Response(200, json={"number": 1}, headers=_budget_headers(remaining=500, reset_in=1800))

        ds = _data_source(handler)
        first = await ds.get_issue("acme", "widgets", 1)
        second = await ds.get_issue("acme", "widgets", 2)

        assert first.success is True
        assert len(sent) == 1
        assert second.success is False
        assert second.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert second.exception_type == "GitHubRateLimitReserveError"
        assert 1790 <= (second.retry_after_seconds or 0) <= 1800

    async def test_above_the_reserve_keeps_sending(self) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return httpx.Response(200, json={"number": 1}, headers=_budget_headers(remaining=501, reset_in=1800))

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)
        res = await ds.get_issue("acme", "widgets", 2)

        assert res.success is True
        assert len(sent) == 2

    async def test_a_reset_window_reopens_the_budget(self) -> None:
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return httpx.Response(200, json={"number": 1}, headers=_budget_headers(remaining=0, reset_in=-5))

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)
        res = await ds.get_issue("acme", "widgets", 2)

        assert res.success is True
        assert len(sent) == 2

    async def test_pools_are_tracked_separately(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/graphql":
                return httpx.Response(200, json={"data": {"ok": True}}, headers=_budget_headers(
                    remaining=4000, reset_in=1800, resource="graphql",
                ))
            return httpx.Response(200, json={"number": 1}, headers=_budget_headers(remaining=10, reset_in=1800))

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)

        assert (await ds.graphql_query("{ viewer { login } }")).success is True
        assert (await ds.get_issue("acme", "widgets", 2)).is_rate_limited is True

    async def test_reserve_can_be_switched_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_RATE_LIMIT_RESERVE_PERCENT", "0")
        ds = _data_source(lambda request: httpx.Response(
            200, json={"number": 1}, headers=_budget_headers(remaining=3, reset_in=1800),
        ))
        await ds.get_issue("acme", "widgets", 1)

        assert (await ds.get_issue("acme", "widgets", 2)).success is True

    async def test_an_invalid_setting_keeps_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_RATE_LIMIT_RESERVE_PERCENT", "lots")
        ds = _data_source(lambda request: httpx.Response(
            200, json={"number": 1}, headers=_budget_headers(remaining=3, reset_in=1800),
        ))
        await ds.get_issue("acme", "widgets", 1)

        assert (await ds.get_issue("acme", "widgets", 2)).is_rate_limited is True


def _ok(*, remaining: int, reset_at: int, resource: str = "core") -> httpx.Response:
    return httpx.Response(200, json={"number": 1}, headers={
        "x-ratelimit-limit": "5000",
        "x-ratelimit-remaining": str(remaining),
        "x-ratelimit-reset": str(reset_at),
        "x-ratelimit-resource": resource,
    })


class TestReserveWindow:
    """The reserve must hold for the whole window once it has tripped."""

    async def test_a_late_higher_remaining_does_not_reopen_the_pool(self) -> None:
        reset_at = int(time.time()) + 1800
        slow_may_finish = asyncio.Event()
        sent: list[int] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            number = int(request.url.path.rsplit("/", 1)[-1])
            sent.append(number)
            if number == 1:
                # Served by a region that has not yet counted the other calls.
                await slow_may_finish.wait()
                return _ok(remaining=4000, reset_at=reset_at)
            return _ok(remaining=400, reset_at=reset_at)

        ds = _data_source(handler)
        slow = asyncio.create_task(ds.get_issue("acme", "widgets", 1))
        await asyncio.sleep(0)
        assert (await ds.get_issue("acme", "widgets", 2)).success is True
        slow_may_finish.set()
        assert (await slow).success is True

        res = await ds.get_issue("acme", "widgets", 3)

        assert res.is_rate_limited is True
        assert res.exception_type == "GitHubRateLimitReserveError"
        assert sent == [1, 2]

    async def test_the_pool_reopens_once_its_window_resets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = {"t": 1_000_000}
        monkeypatch.setattr(github_async, "time", SimpleNamespace(time=lambda: now["t"]))
        responses = iter([
            _ok(remaining=400, reset_at=1_001_800),
            _ok(remaining=4999, reset_at=1_005_400),
            # A straggler from the window that just ended must not close the new one.
            _ok(remaining=0, reset_at=1_001_800),
            _ok(remaining=4997, reset_at=1_005_400),
        ])
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return next(responses)

        ds = _data_source(handler)
        await ds.get_issue("acme", "widgets", 1)
        assert (await ds.get_issue("acme", "widgets", 2)).is_rate_limited is True

        now["t"] = 1_001_800
        assert (await ds.get_issue("acme", "widgets", 3)).success is True
        assert (await ds.get_issue("acme", "widgets", 4)).success is True
        assert (await ds.get_issue("acme", "widgets", 5)).success is True
        assert len(sent) == 4


class TestStreamIsExemptFromTheReserve:
    async def test_stream_calls_spend_the_reserve(self) -> None:
        reset_at = int(time.time()) + 1800
        ds = _data_source(lambda request: _ok(remaining=400, reset_at=reset_at))
        await ds.get_issue("acme", "widgets", 1)
        assert (await ds.get_issue("acme", "widgets", 2)).is_rate_limited is True

        with rate_limit_reserve_exempt():
            assert (await ds.get_issue("acme", "widgets", 3)).success is True

        assert (await ds.get_issue("acme", "widgets", 4)).is_rate_limited is True

    async def test_stream_calls_stop_at_a_spent_pool(self) -> None:
        sent: list[str] = []
        reset_at = int(time.time()) + 1800

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return _ok(remaining=0, reset_at=reset_at)

        ds = _data_source(handler)
        with rate_limit_reserve_exempt():
            await ds.get_issue("acme", "widgets", 1)
            res = await ds.get_issue("acme", "widgets", 2)

        assert len(sent) == 1
        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert res.api_message == "GitHub core rate limit exhausted"
        assert 1790 <= (res.retry_after_seconds or 0) <= 1800

    async def test_stream_record_streams_a_ticket_past_the_reserve(self, no_sleep: AsyncMock) -> None:
        reset_at = int(time.time()) + 1800

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repositories/42":
                return httpx.Response(200, json={"id": 42, "name": "widgets", "owner": {"login": "acme"}},
                                      headers=_ok(remaining=400, reset_at=reset_at).headers)
            return httpx.Response(200, json={"number": 7, "title": "Crash", "body": "b",
                                             "html_url": "https://github.com/acme/widgets/issues/7"},
                                  headers=_ok(remaining=399, reset_at=reset_at).headers)

        ds = _data_source(handler)
        c, _runtime = _runtime_over(ds)
        c.issues = IssuesSync(c)
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))
        await ds.get_issue("acme", "widgets", 1)
        assert (await ds.get_issue("acme", "widgets", 2)).is_rate_limited is True

        response = await StreamingHelper(c).stream_record(TestStreamReportsRateLimitNotAccessDenied._ticket())

        assert response.status_code == HttpStatusCode.SUCCESS.value


class TestIndexingKeepsTheReserve:
    """Indexing stops at the reserve like sync, and is told when to come back."""

    async def test_streaming_to_indexing_stops_at_the_reserve_with_the_reset_as_retry_after(
        self, no_sleep: AsyncMock
    ) -> None:
        reset_at = int(time.time()) + 1800
        sent: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.path)
            return httpx.Response(200, json={"number": 7, "title": "Crash", "body": "b",
                                             "html_url": "https://github.com/acme/widgets/issues/7"},
                                  headers=_ok(remaining=400, reset_at=reset_at).headers)

        ds = _data_source(handler)
        c, _runtime = _runtime_over(ds)
        c.issues = IssuesSync(c)
        await ds.get_issue("acme", "widgets", 1)
        before = len(sent)

        with streaming_for_indexing(), pytest.raises(HTTPException) as exc:
            await StreamingHelper(c).stream_record(TestStreamReportsRateLimitNotAccessDenied._ticket())

        assert exc.value.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert 1790 <= int((exc.value.headers or {})["Retry-After"]) <= 1800
        assert len(sent) == before, "nothing more was spent from the reserve"
        no_sleep.assert_not_awaited()

    async def test_the_same_record_opened_by_a_person_is_still_served(self, no_sleep: AsyncMock) -> None:
        reset_at = int(time.time()) + 1800

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repositories/42":
                return httpx.Response(200, json={"id": 42, "name": "widgets", "owner": {"login": "acme"}},
                                      headers=_ok(remaining=400, reset_at=reset_at).headers)
            return httpx.Response(200, json={"number": 7, "title": "Crash", "body": "b",
                                             "html_url": "https://github.com/acme/widgets/issues/7"},
                                  headers=_ok(remaining=399, reset_at=reset_at).headers)

        ds = _data_source(handler)
        c, _runtime = _runtime_over(ds)
        c.issues = IssuesSync(c)
        c.comments.embed_images_as_base64 = AsyncMock(return_value="body")
        c.comments.make_child_records_of_attachments = AsyncMock(return_value=([], []))
        c.comments.build_issue_comment_blocks = AsyncMock(return_value=([], []))
        await ds.get_issue("acme", "widgets", 1)
        ticket = TestStreamReportsRateLimitNotAccessDenied._ticket()

        with streaming_for_indexing(), pytest.raises(HTTPException):
            await StreamingHelper(c).stream_record(ticket)
        response = await StreamingHelper(c).stream_record(ticket)

        assert response.status_code == HttpStatusCode.SUCCESS.value


class TestDsCallWaitsOutShortLimits:
    async def test_waits_for_retry_after_then_succeeds(self, no_sleep: AsyncMock) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(403, json={"message": SECONDARY_MESSAGE}, headers={"retry-after": "30"})
            return httpx.Response(200, json={"number": 7})

        ds = _data_source(handler)
        c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        assert calls["n"] == 2
        [wait] = [call.args[0] for call in no_sleep.await_args_list]
        assert 31 <= wait <= 34
        logged = " ".join(str(call.args[0]) for call in c.logger.warning.call_args_list)
        assert "GitHub rate limit" in logged
        assert "permission" not in logged.lower()

    async def test_secondary_limit_without_retry_after_waits_a_minute(self, no_sleep: AsyncMock) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(403, json={"message": SECONDARY_MESSAGE})
            return httpx.Response(200, json={"number": 7})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        [wait] = [call.args[0] for call in no_sleep.await_args_list]
        assert 61 <= wait <= 67

    async def test_a_transient_retry_does_not_lengthen_the_first_secondary_wait(self, no_sleep: AsyncMock) -> None:
        """A 5xx retry before a secondary limit without Retry-After used to count towards its
        exponent: 120s, over the 90s cap, so the call gave up instead of waiting the minute."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(500, json={"message": "Server Error"})
            if calls["n"] == 2:
                return httpx.Response(403, json={"message": SECONDARY_MESSAGE})
            return httpx.Response(200, json={"number": 7})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        assert calls["n"] == 3
        _transient, secondary = [call.args[0] for call in no_sleep.await_args_list]
        assert 61 <= secondary <= 67

    async def test_a_distant_reset_returns_at_once_with_the_reset_time(self, no_sleep: AsyncMock) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _primary_limit(reset_in=2400)

        ds = _data_source(handler)
        c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert calls["n"] == 1
        no_sleep.assert_not_awaited()
        [warning] = c.logger.warning.call_args_list
        assert "GitHub rate limit" in warning.args[0]
        assert PRIMARY_MESSAGE in warning.args
        assert any(isinstance(a, str) and a.endswith(" UTC") for a in warning.args)

    async def test_gives_up_after_the_retry_budget(self, no_sleep: AsyncMock) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(429, json={"message": "slow down"}, headers={"retry-after": "1"})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.is_rate_limited is True
        assert calls["n"] == 3
        assert no_sleep.await_count == 2

    async def test_a_permission_denial_is_not_retried(self, no_sleep: AsyncMock) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(403, json={"message": DENIED_MESSAGE})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.FORBIDDEN.value
        assert calls["n"] == 1
        no_sleep.assert_not_awaited()



@pytest.fixture()
def in_sync_run() -> Iterator[SyncRunStats]:
    """What sync_runner binds around run_sync: the run's id and its tally."""
    stats = SyncRunStats()
    run, tally = set_run_sync_id("run-1"), bind_run_stats(stats)
    try:
        yield stats
    finally:
        reset_run_stats(tally)
        reset_run_sync_id(run)


class TestSyncRunWaitsForTheReset:
    """A sync used to stop at a primary limit whose reset was more than 90s away and fail,
    so it finished only on a later scheduled run. Inside a sync run nobody waits on the
    call: it waits until x-ratelimit-reset and reads on, as GitHub asks."""

    async def test_a_distant_reset_is_waited_out_and_the_sync_reads_on(
        self, no_sleep: AsyncMock, in_sync_run: SyncRunStats,
    ) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _primary_limit(reset_in=2400) if calls["n"] == 1 else httpx.Response(200, json={"number": 7})

        clock = [time.time()]

        async def sleep(seconds: float) -> None:
            clock[0] += seconds

        no_sleep.side_effect = sleep
        ds = _data_source(handler)
        c, runtime = _runtime_over(ds)
        with patch.object(github_async, "time", SimpleNamespace(time=lambda: clock[0])):
            res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        assert calls["n"] == 2
        [wait] = [call.args[0] for call in no_sleep.await_args_list]
        assert 2399 <= wait <= 2407
        assert 2399 <= in_sync_run.backoff_wait_s <= 2407
        logged = " ".join(str(a) for call in c.logger.warning.call_args_list for a in call.args)
        assert "until" in logged and " UTC" in logged

    async def test_a_wait_past_one_window_still_stops(self, no_sleep: AsyncMock, in_sync_run: SyncRunStats) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"message": SECONDARY_MESSAGE}, headers={"retry-after": "7200"})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.is_rate_limited is True
        no_sleep.assert_not_awaited()

    async def test_a_secondary_limit_without_retry_after_backs_off_exponentially(
        self, no_sleep: AsyncMock, in_sync_run: SyncRunStats,
    ) -> None:
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(403, json={"message": SECONDARY_MESSAGE})
            return httpx.Response(200, json={"number": 7})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        first, second = [call.args[0] for call in no_sleep.await_args_list]
        assert 61 <= first <= 67
        assert 121 <= second <= 133

    async def test_a_reset_in_the_past_backs_off_instead_of_retrying_at_once(
        self, no_sleep: AsyncMock, in_sync_run: SyncRunStats,
    ) -> None:
        """Our clock ahead of GitHub's: the reset looks passed while GitHub still refuses."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _primary_limit(reset_in=-30) if calls["n"] <= 2 else httpx.Response(200, json={"number": 7})

        ds = _data_source(handler)
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.success is True
        assert calls["n"] == 3
        first, second = [call.args[0] for call in no_sleep.await_args_list]
        assert first < 3  # the reset second itself
        assert second >= 120

    async def test_outside_a_sync_run_a_distant_reset_still_returns_at_once(self, no_sleep: AsyncMock) -> None:
        ds = _data_source(lambda request: _primary_limit(reset_in=2400))
        _c, runtime = _runtime_over(ds)
        res = await runtime.ds_call(ds.get_issue, "acme", "widgets", 7)

        assert res.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        no_sleep.assert_not_awaited()


class TestStreamReportsRateLimitNotAccessDenied:
    @staticmethod
    def _ticket() -> TicketRecord:
        return TicketRecord(
            id="r1", org_id="org-1", record_name="x", record_type="TICKET",
            version=0, origin="CONNECTOR", connector_name="GITHUB TEAMS", connector_id="c-1",
            external_record_id="42/issues/7", external_record_group_id="42-work-items",
        )

    async def test_rate_limited_issue_streams_as_429(self, no_sleep: AsyncMock) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repositories/42":
                return httpx.Response(200, json={"id": 42, "name": "widgets", "owner": {"login": "acme"}})
            return _primary_limit(reset_in=1800)

        c, _runtime = _runtime_over(_data_source(handler))
        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(self._ticket())

        assert exc.value.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
        assert "permission" not in str(exc.value.detail).lower()
        assert 1790 <= int((exc.value.headers or {})["Retry-After"]) <= 1800

    async def test_denied_issue_still_streams_as_403(self, no_sleep: AsyncMock) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repositories/42":
                return httpx.Response(200, json={"id": 42, "name": "widgets", "owner": {"login": "acme"}})
            return httpx.Response(403, json={"message": DENIED_MESSAGE})

        c, _runtime = _runtime_over(_data_source(handler))
        with pytest.raises(HTTPException) as exc:
            await IssuesSync(c).build_ticket_blocks(self._ticket())

        assert exc.value.status_code == HttpStatusCode.FORBIDDEN.value
