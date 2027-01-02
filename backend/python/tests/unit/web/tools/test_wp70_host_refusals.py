"""WP70-403: a host that refuses or rate-limits this reader is counted, and the engine is told to change course.

A deep research run: 15 of 22 failed reads were api.github.com's anonymous 403s ("it may need a sign-in"), retried
across batches. GitHub is read by cloning (``ph git clone``) or, for one file, through raw.githubusercontent.com; any
other host that refuses twice in a run is a host to stop calling.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from web_behaviour_fakes import FakeWeb, Page

from app.web.chain import Cooldowns
from app.web.errors import (
    AuthFailed,
    Blocked,
    RateLimited,
    TimedOut,
    UpstreamError,
    WebError,
)
from app.web.fetch.builtin import BuiltinFetcher
from app.web.fetch.http import FetchedBody, check_page_status
from app.web.gate import DefaultWebAccessGate
from app.web.models import CallerContext, WebPage
from app.web.services import WebFetchService
from app.web.tools.fetch_url import REFUSALS_BEFORE_STOP, create_fetch_url_tool

if TYPE_CHECKING:
    from app.web.deadline import Deadline
    from app.web.ports import HopCheck

CALLER = CallerContext(org_id="org-1", user_id="user-1")


def _tool(*errors: Exception) -> object:
    service = MagicMock()
    service.fetch = AsyncMock(side_effect=list(errors))
    return create_fetch_url_tool(service, CALLER)


async def _read(tool: object, url: str) -> dict[str, object]:
    return json.loads(await tool.ainvoke({"url": url}))  # type: ignore[attr-defined]


def _refused(url: str, status: int = 403) -> Blocked:
    return Blocked(f"{url} refused the request (HTTP {status}); it may need a sign-in", status=status)


async def test_wp70_403_github_api_refusals_point_to_a_clone_or_a_raw_file() -> None:
    url = "https://api.github.com/repos/onyx-dot-app/onyx/contents/README.md"
    tool = _tool(_refused(url), _refused(url))
    first = await _read(tool, url)
    assert first["error_type"] == "blocked" and first["refused_by_host"] == 1
    hint = str(first["hint"])
    assert "ph git clone https://github.com/<owner>/<repo>" in hint and "raw.githubusercontent.com" in hint
    assert "Do not call api.github.com again" in hint
    second = await _read(tool, url)
    assert second["refused_by_host"] == REFUSALS_BEFORE_STOP and second["retryable"] is False


async def test_wp70_403_a_host_that_refuses_twice_is_one_to_stop_calling() -> None:
    first_url, second_url = "https://www.linkedin.com/posts/a", "https://www.linkedin.com/posts/b"
    tool = _tool(_refused(first_url), _refused(second_url))
    first = await _read(tool, first_url)
    assert first["refused_by_host"] == 1 and "Stop calling it" not in str(first["hint"])
    second = await _read(tool, second_url)
    assert second["refused_by_host"] == 2 and second["retryable"] is False
    assert "www.linkedin.com refuses this reader: it has refused 2 requests in this task. Stop calling it" in str(
        second["hint"]
    )


async def test_wp70_403_rate_limits_are_counted_per_host_and_other_failures_are_not() -> None:
    limited = "https://docs.example.com/a"
    tool = _tool(
        RateLimited(f"{limited} is rate limiting requests (HTTP 429)", status=429),
        UpstreamError("https://other.example.org/x returned HTTP 500", status=500),
        RateLimited(f"{limited} is rate limiting requests (HTTP 429)", status=429),
    )
    first = await _read(tool, limited)
    assert first["refused_by_host"] == 1 and "Do not retry it now" in str(first["hint"])
    other = await _read(tool, "https://other.example.org/x")
    assert "refused_by_host" not in other
    again = await _read(tool, limited)
    assert again["refused_by_host"] == 2 and "is rate limiting this reader" in str(again["hint"])
    assert again["retryable"] is False


# The real service wraps every fetcher's failure in one ``ChainFailed``; the tests below go through it.


class FailingFetcher:
    """A reader that fails every page: with the site's own answer (a status) or with a failure of its own."""

    def __init__(self, name: str, failure: int | WebError) -> None:
        self.id = self.cooldown_key = name
        self._failure = failure

    async def fetch(self, url: str, deadline: Deadline, *, allow_hop: HopCheck | None = None) -> WebPage:
        if isinstance(self._failure, WebError):
            raise self._failure
        check_page_status(FetchedBody(url, self._failure, None, b""))
        raise AssertionError("the status given is not a failure")


def _service_tool(*fetchers: object) -> object:
    service = WebFetchService(fetchers, DefaultWebAccessGate(), cooldowns=Cooldowns())  # type: ignore[arg-type]
    return create_fetch_url_tool(service, CALLER)


async def test_a_site_that_refuses_the_real_fetch_service_is_counted(fake_web: FakeWeb) -> None:
    for path in ("a", "b"):
        fake_web.add(f"http://site.test/{path}", Page(status=403, body=b"no"))
    tool = _service_tool(BuiltinFetcher())
    first = await _read(tool, "http://site.test/a")
    assert first["error_type"] == "blocked" and first["refused_by_host"] == 1
    second = await _read(tool, "http://site.test/b")
    assert second["refused_by_host"] == 2 and second["retryable"] is False
    assert "site.test refuses this reader: it has refused 2 requests" in str(second["hint"])
    missing = await _read(tool, "http://site.test/missing")
    assert missing["error_type"] == "upstream_error" and "refused_by_host" not in missing


async def test_a_refusal_after_a_redirect_counts_for_the_host_that_refused(fake_web: FakeWeb) -> None:
    for link, page in (("1", "one.test/a"), ("2", "two.test/a"), ("3", "one.test/b")):
        fake_web.redirect(f"http://short.test/{link}", f"http://{page}")
        fake_web.add(f"http://{page}", Page(status=403, body=b"no"))
    tool = _service_tool(BuiltinFetcher())
    for link in ("1", "2"):
        payload = await _read(tool, f"http://short.test/{link}")
        assert payload["refused_by_host"] == 1 and "Stop calling it" not in str(payload["hint"])
    again = await _read(tool, "http://short.test/3")
    assert again["refused_by_host"] == 2 and again["retryable"] is False
    assert "one.test refuses this reader: it has refused 2 requests" in str(again["hint"])
    assert "short.test" not in str(again["hint"])


async def test_a_rate_limit_through_the_service_is_named_as_one() -> None:
    tool = _service_tool(FailingFetcher("builtin", 429))
    first = await _read(tool, "https://docs.example.com/a")
    assert first["refused_by_host"] == 1 and "Do not retry it now" in str(first["hint"])
    second = await _read(tool, "https://docs.example.com/b")
    assert second["retryable"] is False and "is rate limiting this reader" in str(second["hint"])


@pytest.mark.parametrize(
    ("builtin", "remote", "counted"),
    [
        (403, AuthFailed("the page service rejected the API key (HTTP 401)", status=401), True),
        (403, 404, False),  # the site's last answer: the page is not there
        (TimedOut("no answer"), RateLimited("the page service is rate limiting requests", status=429), False),
        (404, RateLimited("the page service is rate limiting requests", status=429), False),
    ],
)
async def test_only_the_sites_own_last_answer_counts_when_several_readers_fail(
    builtin: int | WebError, remote: int | WebError, counted: bool,
) -> None:
    tool = _service_tool(FailingFetcher("builtin", builtin), FailingFetcher("remote", remote))
    payload = await _read(tool, "https://docs.example.com/a")
    assert payload["ok"] is False and payload.get("refused_by_host") == (1 if counted else None)
