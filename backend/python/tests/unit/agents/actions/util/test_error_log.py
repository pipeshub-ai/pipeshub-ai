"""An upstream error body is never logged, in every Atlassian toolset (``log_upstream_error``).

On 10 Dec a Jira 401 answered with Atlassian's whole HTML sign-in page, and ``Jira._handle_response`` logged all of
it at ERROR level (hundreds of lines). The logging contract never logs a response body (docs/logging.md): a short
body can name a person and pass redaction. The log line is now the static ``atlassian.http_error`` event with the status,
its error class, the media type and the error text's length, at the class's level (WARNING for an upstream 4xx or 5xx);
the text goes only to the agent, in the returned ``details``.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.confluence.confluence import Confluence
from app.agents.actions.confluence_data_center.confluence_data_center import (
    ConfluenceDataCenter,
)
from app.agents.actions.jira.jira import Jira
from app.agents.actions.jira_data_center.jira_data_center import JiraDataCenter
from app.agents.actions.util.error_log import (
    UPSTREAM_ERROR_EVENT,
    log_upstream_error,
    media_type,
)
from tests.support.log_capture import assert_not_logged, logged_line

# An Atlassian-style HTML error page: many lines, far longer than any log line should be.
_HTML_PAGE = "<!DOCTYPE html>\n<html>\n" + "\n".join(
    f'  <div class="aui-page-panel">line {i} of the sign-in page</div>' for i in range(400)
) + "\n</html>\n"
# A short JSON error that names a person: nothing a secret redaction would mask.
_PERSONAL_BODY = '{"errorMessages":["User dana.reyes@acme.example does not have permission"]}'
_ATLASSIAN_TOOLSETS = [Jira, JiraDataCenter, Confluence, ConfluenceDataCenter]


class TestMediaType:
    def test_it_keeps_the_type_and_subtype_alone(self) -> None:
        assert media_type({"Content-Type": "Text/HTML; charset=UTF-8"}) == "text/html"

    def test_the_header_name_is_read_in_any_case(self) -> None:
        assert media_type({"content-type": "application/json"}) == "application/json"

    def test_a_parameter_that_holds_an_address_is_dropped(self) -> None:
        assert media_type({"Content-Type": 'text/html; name="dana.reyes@acme.example"'}) == "text/html"

    @pytest.mark.parametrize("value", [
        "dana.reyes@acme.example", "text/html dana@acme.example", "not a type", "x" * 70 + "/html", "", 7,
    ])
    def test_a_value_that_is_not_a_media_type_is_left_out(self, value: object) -> None:
        assert media_type({"Content-Type": value}) is None

    @pytest.mark.parametrize("headers", [None, MagicMock(), "text/html"])
    def test_headers_that_are_not_a_mapping_name_none(self, headers: object) -> None:
        assert media_type(headers) is None


@pytest.mark.parametrize(
    ("status", "error_class", "level"),
    [
        (400, "bad_request", logging.WARNING),
        (401, "auth_expired", logging.WARNING),
        (403, "forbidden", logging.WARNING),
        (404, "not_found", logging.WARNING),
        (429, "rate_limited", logging.WARNING),
        (502, "upstream_5xx", logging.WARNING),
        (503, "unavailable", logging.WARNING),
        (200, "internal", logging.ERROR),
        ("401", "internal", logging.ERROR),
        (None, "internal", logging.ERROR),
    ],
)
def test_the_level_is_the_error_class_level(
    status: object, error_class: str, level: int, caplog: pytest.LogCaptureFixture,
) -> None:
    """An upstream 4xx or 5xx is WARNING (docs/logging.md: ``level_for``); a status that is no error is our fault: ERROR."""
    caplog.set_level(logging.DEBUG)

    log_upstream_error(logging.getLogger("test.error_log"), "jira", status, "denied")

    record = logged_line(caplog.records, level, UPSTREAM_ERROR_EVENT)
    assert (record.error_class, record.error_text_chars) == (error_class, len("denied"))


def _response(status: int, body: str, content_type: str) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.is_json = False
    response.headers = {"Content-Type": content_type}
    response.text = MagicMock(return_value=body)
    response.json = MagicMock(side_effect=ValueError("not json"))
    return response


def _toolset(cls: type) -> object:
    toolset = cls.__new__(cls)
    toolset.client = MagicMock()
    return toolset


@pytest.mark.parametrize("cls", _ATLASSIAN_TOOLSETS)
def test_an_html_error_page_is_not_logged(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    ok, _payload = _toolset(cls)._handle_response(_response(401, _HTML_PAGE, "text/html"), "ignored")

    assert ok is False
    record = logged_line(caplog.records, logging.WARNING, UPSTREAM_ERROR_EVENT)
    assert record.getMessage() == UPSTREAM_ERROR_EVENT
    assert (record.status, record.error_class, record.content_type, record.error_text_chars) == (
        401, "auth_expired", "text/html", len(_HTML_PAGE),
    )
    assert_not_logged(caplog.records, "<!DOCTYPE html>", "aui-page-panel", "sign-in page")


@pytest.mark.parametrize("cls", _ATLASSIAN_TOOLSETS)
def test_a_short_body_that_names_a_person_is_not_logged(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    ok, _payload = _toolset(cls)._handle_response(_response(403, _PERSONAL_BODY, "text/plain"), "ignored")

    assert ok is False
    record = logged_line(caplog.records, logging.WARNING, UPSTREAM_ERROR_EVENT)
    assert (record.status, record.error_class, record.content_type) == (403, "forbidden", "text/plain")
    assert_not_logged(caplog.records, "dana.reyes@acme.example", "does not have permission")


@pytest.mark.parametrize("cls", _ATLASSIAN_TOOLSETS)
def test_an_address_in_a_content_type_parameter_is_not_logged(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    response = _response(401, "denied", 'text/html; name="dana.reyes@acme.example"')

    ok, _payload = _toolset(cls)._handle_response(response, "ignored")

    assert ok is False
    assert logged_line(caplog.records, logging.WARNING, UPSTREAM_ERROR_EVENT).content_type == "text/html"
    assert_not_logged(caplog.records, "dana.reyes@acme.example")


def test_jira_still_returns_the_same_cut_details(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)

    ok, payload = _toolset(Jira)._handle_response(_response(401, _HTML_PAGE, "text/html"), "ignored")

    assert ok is False
    assert json.loads(payload)["details"] == _HTML_PAGE[:500]


async def test_a_failed_jira_search_logs_no_page(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    jira = _toolset(Jira)
    jira.client.search_and_reconsile_issues_using_jql_post = AsyncMock(
        return_value=_response(401, _HTML_PAGE, "text/html"),
    )

    ok, _payload = await jira.search_issues("project = PT")

    assert ok is False
    # Logged once: the shared event, and no other WARNING-or-above line for the same failure.
    assert logged_line(caplog.records, logging.WARNING, UPSTREAM_ERROR_EVENT).status == 401
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [UPSTREAM_ERROR_EVENT]
    assert_not_logged(caplog.records, "<!DOCTYPE html>", "aui-page-panel", "sign-in page")


def _ok_response(body: object, text: str) -> MagicMock:
    response = MagicMock()
    response.status = 200
    response.headers = {"Content-Type": "application/json"}
    response.text = MagicMock(return_value=text)
    if isinstance(body, Exception):
        response.json = MagicMock(side_effect=body)
    else:
        response.json = MagicMock(return_value=body)
    return response


async def test_a_successful_jira_search_logs_no_issue_content(caplog: pytest.LogCaptureFixture) -> None:
    """The DEBUG dump of the first 2000 characters of the search response is gone: issues carry people and text."""
    caplog.set_level(logging.DEBUG)
    data = {"issues": [{"key": "PT-1", "fields": {"summary": "Payroll for dana.reyes@acme.example"}}], "total": 1}
    jira = _toolset(Jira)
    jira.client.search_and_reconsile_issues_using_jql_post = AsyncMock(
        return_value=_ok_response(data, json.dumps(data)),
    )
    jira._read_remaining_pages = AsyncMock(side_effect=lambda _jql, page, _max: (page, None))
    jira._fetch_and_cache_field_schema = AsyncMock(return_value={})
    jira._normalize_issues_in_response = AsyncMock(side_effect=lambda page, _schema: page)
    jira._get_site_url = AsyncMock(return_value=None)

    ok, payload = await jira.search_issues("project = PT")

    assert ok is True
    assert "Payroll for dana.reyes@acme.example" in payload
    logged_line(caplog.records, logging.INFO, "Jira search API response - total issues: 1")
    assert_not_logged(caplog.records, "dana.reyes@acme.example", "Payroll", "PT-1")


async def test_a_jira_search_page_that_is_not_json_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A 200 whose text is not JSON (a proxy's HTML page) logs the status and error class, never the text."""
    caplog.set_level(logging.DEBUG)
    jira = _toolset(Jira)
    jira.client.search_and_reconsile_issues_using_jql_post = AsyncMock(
        return_value=_ok_response(ValueError("Expecting value: line 1 column 1 (char 0)"), _HTML_PAGE),
    )

    ok, payload = await jira.search_issues("project = PT")

    assert ok is False
    assert json.loads(payload)["error"] == "Failed to parse response: Expecting value: line 1 column 1 (char 0)"
    logged_line(
        caplog.records,
        logging.ERROR,
        "Failed to parse successful Jira search response as JSON - Status: 200, Error: ValueError",
    )
    assert_not_logged(caplog.records, "<!DOCTYPE html>", "aui-page-panel", "sign-in page")
