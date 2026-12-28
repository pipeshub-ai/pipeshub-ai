"""A person who opens a filter list gets an answer soon; a sync keeps its patient retries.

The real route, connector runtime and client run; only the service behind them is faked. Times are scaled down: the
person waits ``WAIT`` seconds instead of 15.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests

from app.connectors.api import router as routes
from app.connectors.sources.github_teams import runtime as github_runtime
from app.connectors.sources.github_teams.filters import FiltersHelper as GitHubFilters
from app.connectors.sources.github_teams.runtime import RuntimeHelper as GitHubRuntime
from app.connectors.sources.gitlab.filters import FiltersHelper as GitLabFilters
from app.connectors.sources.gitlab.runtime import RuntimeHelper as GitLabRuntime
from app.sources.client.github.github import GitHubResponse
from app.sources.client.gitlab.gitlab import GitLabClientViaToken
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from app.utils.request_deadline import PersonWaiting, person_waits, source_answered
from tests.unit.connectors.api.test_router_filter_options_failures import _options_for

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.asyncio

WAIT = 0.6
LOG = logging.getLogger("test.filter_patience")


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "FILTER_OPTIONS_WAIT_SECONDS", WAIT)


def _connector(runtime: type, filters: type, source: object) -> Any:  # noqa: ANN401
    connector = SimpleNamespace(
        logger=LOG, connector_id="c1-abcdefgh", display_name="Source", data_source=source, external_client=None,
        run_state=SimpleNamespace(rate_limited=False, rejected=None), _is_admin=True, _is_auditor=False,
        _github_login="alice", scope=MagicMock(list_groups_scope_kwargs=MagicMock(return_value={})),
    )
    connector.runtime = runtime(connector)
    connector.runtime.refresh_token_if_needed = AsyncMock()
    connector.filters = filters(connector)
    connector.get_filter_options = connector.filters.get_filter_options
    connector.users = SimpleNamespace(_resolve_target_orgs=AsyncMock(return_value=(["a", "b", "c"], True)))
    return connector


def _github(answer: Callable[..., Any]) -> Any:  # noqa: ANN401
    source = SimpleNamespace(list_user_orgs=answer, list_org_repos=answer, search_repositories=answer)
    return _connector(GitHubRuntime, GitHubFilters, source)


@pytest.fixture
def gitlab() -> Iterator[Callable[..., Any]]:
    """A GitLab connector over the real client, whose HTTP answers are ``send(request, timeout)``."""
    made: list[Any] = []

    def make(send: Callable[[Any, float], requests.Response]) -> Any:  # noqa: ANN401
        client = GitLabClientViaToken("t", "https://gitlab.example", 60, retry_transient_errors=True, obey_rate_limit=False)
        client.create_client()
        for prefix in list(client._sdk.session.adapters):
            client._sdk.session.adapters[prefix] = SimpleNamespace(
                send=lambda request, timeout=None, **_: send(request, timeout), close=lambda: None)
        source = GitLabDataSource.__new__(GitLabDataSource)
        source._sdk = client._sdk
        connector = _connector(GitLabRuntime, GitLabFilters, source)
        made.append(connector)
        return connector

    yield make
    for connector in made:
        connector.runtime.shutdown()


def _http(request: Any, status: int, body: bytes = b"[]", **headers: str) -> requests.Response:  # noqa: ANN401
    response = requests.Response()
    response.status_code, response.request, response.url = status, request, request.url
    response._content, response.headers = body, requests.structures.CaseInsensitiveDict(
        {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}})
    return response


async def _timed(connector: Any, key: str, **kw: Any) -> tuple[int, str, dict[str, Any], float]:  # noqa: ANN401
    started = time.monotonic()
    code, detail, headers = await asyncio.wait_for(_options_for(connector, key, **kw), 20)
    return code, str(detail), headers, time.monotonic() - started


@pytest.mark.parametrize(("key", "search"), [("org_ids", None), ("repo_ids", None), ("repo_ids", "widg")])
async def test_a_silent_github_is_told_once_the_wait_is_over(key: str, search: str | None) -> None:
    async def silent(*_: object, **__: object) -> GitHubResponse:
        await asyncio.sleep(30)

    code, detail, _, took = await _timed(_github(silent), key, search=search)
    assert code == 504 and "timed out" in detail
    assert took < WAIT + 1, "every organisation and search shares one wait"


async def test_a_busy_github_says_so_at_once_and_leaves_the_running_sync_alone() -> None:
    async def busy(*_: object, **__: object) -> GitHubResponse:
        return GitHubResponse(success=False, status_code=429, retry_after_seconds=30, error="slow down")

    connector = _github(busy)
    code, detail, headers, took = await _timed(connector, "org_ids")
    assert (code, headers.get("Retry-After")) == (429, "30") and "Too many requests" in detail
    assert took < WAIT
    assert connector.run_state.rate_limited is False


async def test_a_spent_search_budget_is_told_not_waited_for() -> None:
    connector = _github(AsyncMock())
    connector.runtime._search_call_times.extend([time.monotonic()] * github_runtime.GITHUB_SEARCH_WINDOW_BUDGET)
    code, _, headers, took = await _timed(connector, "repo_ids", search="widg")
    assert code == 429 and int(headers["Retry-After"]) > 30
    assert took < WAIT


async def test_a_slow_list_that_keeps_coming_is_not_cut() -> None:
    async def slow(org: str, *_: object, **__: object) -> GitHubResponse:
        await asyncio.sleep(WAIT * 0.6)
        return GitHubResponse(success=True, data=[SimpleNamespace(full_name=f"{org}/app")])

    connector = _github(slow)
    started = time.monotonic()
    with PersonWaiting(WAIT):
        answer = await connector.get_filter_options("repo_ids")
    assert time.monotonic() - started > WAIT, "longer than one wait in all"
    assert [o.id for o in answer.options] == ["a/app", "b/app", "c/app"]


@pytest.mark.parametrize(("key", "group_path"), [("group_ids", None), ("project_ids", "team"), ("branch", "team/app")])
async def test_a_silent_gitlab_is_told_and_its_thread_stops(
    gitlab: Callable[..., Any], key: str, group_path: str | None,
) -> None:
    timeouts: list[float] = []

    def silent(_: object, timeout: float) -> requests.Response:
        timeouts.append(timeout)
        time.sleep(timeout)
        raise requests.exceptions.ReadTimeout("no answer")

    code, detail, _, took = await _timed(gitlab(silent), key, group_path=group_path)
    assert code == 504 and "timed out" in detail
    assert took < WAIT + 1
    assert max(timeouts) <= WAIT, "the thread cannot be cancelled, so its request ends by itself"
    sent = len(timeouts)
    await asyncio.sleep(WAIT)
    assert len(timeouts) == sent, "and asks no more"


async def test_a_gitlab_that_is_down_gives_its_own_answer_after_fewer_retries(
    gitlab: Callable[..., Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("gitlab.utils.time.sleep", lambda _: None)
    sent: list[int] = []

    def down(request: object, _: float) -> requests.Response:
        sent.append(1)
        return _http(request, 503)

    connector = gitlab(down)
    code, detail, _, _ = await _timed(connector, "group_ids")
    assert code == 502 and "Could not reach" in detail
    assert len(sent) == 7

    sent.clear()
    response = await connector.runtime.ds_call(connector.data_source.list_groups, get_all=False)
    assert response.status_code == 503 and len(sent) == 11, "nobody waits: all of python-gitlab's retries"


async def test_a_busy_gitlab_says_so_at_once_and_leaves_the_running_sync_alone(gitlab: Callable[..., Any]) -> None:
    connector = gitlab(lambda request, _: _http(request, 429, Retry_After="30"))
    code, _, headers, took = await _timed(connector, "group_ids")
    assert (code, headers.get("Retry-After")) == (429, "30")
    assert took < WAIT
    assert connector.run_state.rate_limited is False


async def test_a_call_nobody_waits_for_keeps_its_time() -> None:
    async def slow(*_: object) -> GitHubResponse:
        await asyncio.sleep(WAIT * 1.5)
        return GitHubResponse(success=True, data=[])

    connector = _github(slow)
    assert (await connector.runtime.ds_call(slow)).success is True


async def test_work_started_during_the_wait_is_not_limited_after_it() -> None:
    go = asyncio.Event()

    async def later() -> float | None:
        await go.wait()
        source_answered()
        return person_waits()

    with PersonWaiting(WAIT):
        assert person_waits() is not None
        task = asyncio.create_task(later())
        await asyncio.sleep(0)
    go.set()
    assert await task is None
    assert person_waits() is None
