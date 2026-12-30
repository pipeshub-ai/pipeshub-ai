"""A person who opens a filter list gets an answer soon; a sync keeps its patient retries.

The real route, connector runtime and client run; only the service behind them is faked. Times are scaled down: the
person waits ``WAIT`` seconds instead of 15.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from concurrent.futures import Future
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from fastapi import HTTPException
from gitlab.exceptions import GitlabHttpError

from app.connectors.api import router as routes
from app.connectors.core.base.connector.instance_lock import connector_init_lock
from app.connectors.core.registry.filters import FilterOptionsResponse
from app.connectors.sources.github_teams import runtime as github_runtime
from app.connectors.sources.github_teams.filters import FiltersHelper as GitHubFilters
from app.connectors.sources.github_teams.runtime import RefreshOutcome
from app.connectors.sources.github_teams.runtime import RuntimeHelper as GitHubRuntime
from app.connectors.sources.gitlab.connector import GitLabConnector
from app.connectors.sources.gitlab.filters import FiltersHelper as GitLabFilters
from app.connectors.sources.gitlab.runtime import RuntimeHelper as GitLabRuntime
from app.sources.client.github.github import GitHubResponse
from app.sources.client.gitlab.gitlab import GitLabClientViaToken, GitLabResponse
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from app.utils.api_call import ApiCallError
from app.utils.request_deadline import PersonWaiting, person_waits, source_answered
from tests.support.settle import settle
from tests.unit.connectors.api import test_router_filter_options_failures as failures
from tests.unit.connectors.api.test_router_filter_options_failures import _options_for
from tests.unit.connectors.api.test_router_vendor_errors import _options_request

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.asyncio

WAIT = 0.6
LOG = logging.getLogger("test.filter_patience")


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "FILTER_OPTIONS_WAIT_SECONDS", WAIT)
    _type_of_the_connector(monkeypatch, "GitLab")


def _type_of_the_connector(monkeypatch: pytest.MonkeyPatch, connector_type: str) -> None:
    def request() -> MagicMock:
        made = _options_request()
        made.app.state.connector_registry.get_connector_instance.return_value["type"] = connector_type
        return made

    monkeypatch.setattr(failures, "_options_request", request)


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


async def _ask(connector: Any, key: str, **kw: Any) -> tuple[int, str, dict[str, Any]]:  # noqa: ANN401
    code, detail, headers = await settle(_options_for(connector, key, **kw))
    return code, str(detail), headers


@pytest.mark.parametrize(("key", "search"), [("org_ids", None), ("repo_ids", None), ("repo_ids", "widg")])
async def test_a_silent_github_is_told_once_the_wait_is_over(key: str, search: str | None) -> None:
    asked: list[int] = []

    async def silent(*_: object, **__: object) -> GitHubResponse:
        asked.append(1)
        await asyncio.Event().wait()

    code, detail, _ = await _ask(_github(silent), key, search=search)
    assert code == 504 and "timed out" in detail
    assert len(asked) == 1, "one wait for the whole list: the next organisation or search is not asked"


@pytest.mark.parametrize("seconds", [30, 3600])
async def test_a_busy_github_says_so_at_once_and_leaves_the_running_sync_alone(seconds: int) -> None:
    asked: list[int] = []

    async def busy(*_: object, **__: object) -> GitHubResponse:
        asked.append(1)
        return GitHubResponse(success=False, status_code=429, retry_after_seconds=seconds, error="slow down")

    connector = _github(busy)
    code, detail, headers = await _ask(connector, "org_ids")
    assert (code, headers.get("Retry-After")) == (429, str(seconds)) and "Too many requests" in detail
    assert len(asked) == 1
    assert connector.run_state.rate_limited is False


async def test_a_spent_search_budget_is_told_not_waited_for() -> None:
    search = AsyncMock()
    connector = _github(search)
    connector.runtime._search_call_times.extend([time.monotonic()] * github_runtime.GITHUB_SEARCH_WINDOW_BUDGET)
    code, _, headers = await _ask(connector, "repo_ids", search="widg")
    assert code == 429 and int(headers["Retry-After"]) > 30
    search.assert_not_awaited()


async def test_a_slow_list_that_keeps_coming_is_not_cut() -> None:
    async def slow(org: str, *_: object, **__: object) -> GitHubResponse:
        await asyncio.sleep(WAIT * 0.3)
        return GitHubResponse(success=True, data=[SimpleNamespace(full_name=f"{org}/app")])

    connector = _github(slow)
    connector.users._resolve_target_orgs = AsyncMock(return_value=(list("abcdef"), True))
    started = time.monotonic()
    with PersonWaiting(WAIT):
        answer = await connector.get_filter_options("repo_ids")
    assert time.monotonic() - started > WAIT, "longer than one wait in all"
    assert [o.id for o in answer.options] == [f"{org}/app" for org in "abcdef"]


@pytest.mark.parametrize(("key", "group_path"), [("group_ids", None), ("project_ids", "team"), ("branch", "team/app")])
async def test_a_silent_gitlab_is_told_and_its_thread_stops(
    gitlab: Callable[..., Any], key: str, group_path: str | None,
) -> None:
    timeouts: list[float] = []

    def silent(_: object, timeout: float) -> requests.Response:
        timeouts.append(timeout)
        time.sleep(timeout)
        raise requests.exceptions.ReadTimeout("no answer")

    code, detail, _ = await _ask(gitlab(silent), key, group_path=group_path)
    assert code == 504 and "timed out" in detail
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
    code, detail, _ = await _ask(connector, "group_ids")
    assert code == 502 and "Could not reach" in detail
    assert len(sent) == 7

    sent.clear()
    response = await connector.runtime.ds_call(connector.data_source.list_groups, get_all=False)
    assert response.status_code == 503 and len(sent) == 11, "nobody waits: all of python-gitlab's retries"


async def test_a_busy_gitlab_says_so_at_once_and_leaves_the_running_sync_alone(gitlab: Callable[..., Any]) -> None:
    sent: list[int] = []

    def busy(request: object, _: float) -> requests.Response:
        sent.append(1)
        return _http(request, 429, Retry_After="30")

    connector = gitlab(busy)
    code, _, headers = await _ask(connector, "group_ids")
    assert (code, headers.get("Retry-After")) == (429, "30")
    assert len(sent) == 1
    assert connector.run_state.rate_limited is False


async def test_a_gitlab_call_that_queued_past_the_wait_is_not_sent(
    gitlab: Callable[..., Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("gitlab.utils.time.sleep", lambda _: None)
    sent: list[int] = []

    def answer(request: object, _: float) -> requests.Response:
        sent.append(1)
        return _http(request, 200)

    connector = gitlab(answer)
    connector.runtime.shutdown()
    queued: list[Callable[[], object]] = []

    def submit(fn: Callable[..., object], *args: object) -> Future:
        queued.append(partial(fn, *args))
        return Future()

    connector.runtime._executor = SimpleNamespace(submit=submit, shutdown=lambda **_: None)
    with PersonWaiting(WAIT):
        response = await settle(connector.runtime.ds_call(connector.data_source.list_groups, get_all=False))
    assert response.status_code == 504

    late = await asyncio.to_thread(queued[0])  # a worker takes it only now
    assert late.success is False
    assert sent == []


async def test_gitlab_pages_that_keep_coming_are_not_cut(gitlab: Callable[..., Any]) -> None:
    connector = gitlab(lambda request, _: _http(request, 200))

    def pages(**_: object) -> GitLabResponse:
        def rows() -> Iterator[int]:
            for n in range(6):
                time.sleep(WAIT * 0.3)
                yield n
        return GitLabResponse(success=True, data=rows())

    with PersonWaiting(WAIT):
        response = await settle(connector.runtime.paged_list(pages, progress_label="groups"))
    assert (response.success, response.data) == (True, list(range(6)))


@pytest.mark.parametrize(("failure", "status"), [
    (requests.exceptions.ReadTimeout("no answer"), 504),
    (GitlabHttpError("busy", response_code=429), 429),
    (GitlabHttpError("down", response_code=503), 503),
])
async def test_a_later_gitlab_page_that_fails_keeps_its_reason(
    gitlab: Callable[..., Any], failure: Exception, status: int,
) -> None:
    connector = gitlab(lambda request, _: _http(request, 200))

    def pages(**_: object) -> GitLabResponse:
        def rows() -> Iterator[int]:
            yield 1
            raise failure
        return GitLabResponse(success=True, data=rows())

    with PersonWaiting(WAIT):
        response = await settle(connector.runtime.paged_list(pages, progress_label="groups"))
    assert (response.success, response.data, response.status_code) == (False, [1], status)


async def test_a_later_gitlab_page_refused_by_the_rate_limit_is_not_a_missing_permission(gitlab: Callable[..., Any]) -> None:
    def answer(request: Any, _: float) -> requests.Response:  # noqa: ANN401
        if "page=2" in request.url:
            return _http(request, 403, b"{}", Retry_After="30")
        return _http(request, 200, b'[{"id": 1}]', Link=f'<{request.url}&page=2>; rel="next"')

    connector = gitlab(answer)
    with PersonWaiting(WAIT):
        response = await settle(connector.runtime.paged_list(connector.data_source.list_groups, progress_label="groups"))
    assert (response.success, len(response.data), response.status_code, response.retry_after) == (False, 1, 429, 30)
    assert connector.run_state.rate_limited is False


async def test_requests_at_once_each_use_the_repository_they_were_sent(gitlab: Callable[..., Any]) -> None:
    """The one connector answers them all, and the picker reads its repository only after the token check."""
    def answer(request: Any, _: float) -> requests.Response:  # noqa: ANN401
        return _http(request, 200, b'[{"name": "main-of-%s", "default": true}]' % (b"a" if "team%2Fa" in request.url else b"b"))

    connector = GitLabConnector.__new__(GitLabConnector)
    vars(connector).update(vars(gitlab(answer)))
    connector.filters = GitLabFilters(connector)
    connector.get_filter_options = connector.filters.get_filter_options
    checking, checked = asyncio.Event(), asyncio.Event()

    async def token_check() -> None:
        if not checking.is_set():
            checking.set()
            await checked.wait()

    connector.runtime.refresh_token_if_needed = token_check
    first = asyncio.create_task(_options_for(connector, "branch", group_path="team/a"))
    await checking.wait()
    of_b, of_none = await _options_for(connector, "branch", group_path="team/b"), await _options_for(connector, "branch")
    checked.set()

    shown = [[option["id"] for option in body["options"]] for _, body, _ in (await first, of_b, of_none)]
    assert shown == [["main-of-a"], ["main-of-b"], []]


async def test_a_group_whose_own_request_timed_out_first_is_told(gitlab: Callable[..., Any]) -> None:
    """The socket's timeout wins over the caller's: it carries the same status."""
    def answer(request: Any, _: float) -> requests.Response:  # noqa: ANN401
        if "slow" in request.url:
            raise requests.exceptions.ReadTimeout("no answer")
        return _http(request, 200)

    connector = gitlab(answer)
    connector.data_source._sdk.retry_transient_errors = False
    connector._request_filter_context_group_paths = ["quick", "slow"]
    with PersonWaiting(WAIT), pytest.raises(ApiCallError) as told:
        await settle(connector.get_filter_options("project_ids"))
    assert told.value.status_code == 504


async def test_a_start_somebody_else_makes_is_not_waited_for_past_the_wait() -> None:
    lock = connector_init_lock("c-starting")
    with pytest.raises(HTTPException) as told:
        async with lock:
            with PersonWaiting(WAIT):
                await settle(routes._ensure_connector_initialized(
                    SimpleNamespace(connectors_map={}), "c-starting", "GitHub", MagicMock(), AsyncMock(), "u", "o",
                    is_admin=True, logger=LOG))
    assert told.value.status_code == 504
    assert not lock.locked()


async def test_a_call_nobody_waits_for_keeps_its_time() -> None:
    async def slow(*_: object) -> GitHubResponse:
        await asyncio.sleep(WAIT * 1.5)
        return GitHubResponse(success=True, data=[])

    connector = _github(slow)
    assert (await connector.runtime.ds_call(slow)).success is True


@pytest.mark.parametrize(("connector_type", "limited"), [
    ("Github", True), ("GitHub Teams", True), ("GitLab", True), ("GitLab Personal", True), ("Slack", False),
])
async def test_only_the_patient_sources_are_limited(
    monkeypatch: pytest.MonkeyPatch, connector_type: str, limited: bool,
) -> None:
    _type_of_the_connector(monkeypatch, connector_type)
    seen: list[float | None] = []

    async def options(**_: object) -> FilterOptionsResponse:
        seen.append(person_waits())
        return FilterOptionsResponse(success=True, options=[], page=1, limit=20, has_more=False)

    # _options_for reads an answer that is an error; the list itself is not what this test is about.
    with contextlib.suppress(Exception):
        await _options_for(SimpleNamespace(get_filter_options=options, display_name="Source"), "org_ids")
    assert [s is not None for s in seen] == [limited]


async def test_a_queued_github_search_is_told_once_the_wait_is_over() -> None:
    search = AsyncMock()
    connector = _github(search)
    runtime = connector.runtime
    async with runtime._search_lock:
        assert (await _ask(connector, "repo_ids", search="widg"))[0] == 504
    search.assert_not_awaited()

    search.return_value = GitHubResponse(success=True, data=[])
    assert (await runtime.search_call(search, "widg")).success is True
    assert not runtime._search_lock.locked(), "and nothing stays taken"


@pytest.mark.parametrize("source", ["github", "gitlab"])
async def test_a_slow_token_refresh_leaves_the_call_its_time(gitlab: Callable[..., Any], source: str) -> None:
    async def refreshed() -> RefreshOutcome:
        await asyncio.sleep(WAIT * 1.5)
        return RefreshOutcome.REFRESHED

    if source == "github":
        connector = _github(AsyncMock(side_effect=[
            GitHubResponse(success=False, status_code=401, error="expired"), GitHubResponse(success=True, data=[])]))
        call = connector.runtime.ds_call(connector.data_source.list_user_orgs)
    else:
        answers = [401, 200]
        connector = gitlab(lambda request, _: _http(request, answers.pop(0)))
        call = connector.runtime.ds_call(connector.data_source.list_groups, get_all=False)
    connector.runtime.force_refresh_oauth_token = refreshed
    with PersonWaiting(WAIT):
        assert (await settle(call)).success is True


async def test_a_short_gitlab_limit_that_no_longer_fits_is_told(gitlab: Callable[..., Any]) -> None:
    sent: list[int] = []

    def busy(request: object, _: float) -> requests.Response:
        sent.append(1)
        return _http(request, 429, Retry_After="1")

    code, _, headers = await _ask(gitlab(busy), "group_ids")
    assert (code, headers.get("Retry-After"), len(sent)) == (429, "1", 1)


async def test_a_refused_credential_check_leaves_the_running_sync_alone(gitlab: Callable[..., Any]) -> None:
    answers = [401, 429]
    connector = gitlab(lambda request, _: _http(request, answers.pop(0)))
    connector.runtime.force_refresh_oauth_token = AsyncMock(return_value=False)
    connector.runtime._cannot_refresh = "an access token is not renewed automatically"
    code, _, _ = await _ask(connector, "group_ids")
    assert (code, answers, connector.run_state.rate_limited) == (409, [], False)


async def test_a_group_that_was_cut_off_is_told_not_left_out(gitlab: Callable[..., Any]) -> None:
    def answer(request: Any, timeout: float) -> requests.Response:  # noqa: ANN401
        if "slow" in request.url:
            time.sleep(timeout)
            raise requests.exceptions.ReadTimeout("no answer")
        return _http(request, 200)

    connector = gitlab(answer)
    connector._request_filter_context_group_paths = ["quick", "slow"]
    with PersonWaiting(WAIT), pytest.raises(ApiCallError) as told:
        await settle(connector.get_filter_options("project_ids"))
    assert told.value.status_code == 504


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
