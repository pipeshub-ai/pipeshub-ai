"""An upstream error body is never logged, in every Atlassian toolset (``error_log_line``).

On 10 Dec a Jira 401 answered with Atlassian's whole HTML sign-in page, and ``Jira._handle_response`` logged all of
it at ERROR level (hundreds of lines). The logging contract never logs a response body (docs/logging.md): a short
body can name a person and pass redaction. The log line now carries the status, the content type and the body's
length; the body goes only to the agent, in the returned ``details``.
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
from app.agents.actions.util.error_log import error_log_line
from tests.support.log_capture import assert_not_logged, logged_line

# An Atlassian-style HTML error page: many lines, far longer than any log line should be.
_HTML_PAGE = "<!DOCTYPE html>\n<html>\n" + "\n".join(
    f'  <div class="aui-page-panel">line {i} of the sign-in page</div>' for i in range(400)
) + "\n</html>\n"
# A short JSON error that names a person: nothing a secret redaction would mask.
_PERSONAL_BODY = '{"errorMessages":["User dana.reyes@acme.example does not have permission"]}'
_ATLASSIAN_TOOLSETS = [Jira, JiraDataCenter, Confluence, ConfluenceDataCenter]


class TestErrorLogLine:
    def test_it_names_the_status_the_content_type_and_the_length(self) -> None:
        line = error_log_line(401, "x" * 1200, {"Content-Type": "text/html; charset=UTF-8"})
        assert line == "HTTP error 401 (text/html; charset=UTF-8, 1200 characters)"

    def test_without_a_content_type_it_gives_the_length_alone(self) -> None:
        assert error_log_line(500, "boom") == "HTTP error 500 (4 characters)"

    def test_the_header_name_is_read_in_any_case(self) -> None:
        assert error_log_line(403, "", {"content-type": "application/json"}) == "HTTP error 403 (application/json, 0 characters)"

    @pytest.mark.parametrize("headers", [MagicMock(), {"Content-Type": 7}, {"Content-Type": "x" * 500}, "text/html"])
    def test_a_header_that_is_not_a_short_text_is_left_out(self, headers: object) -> None:
        assert error_log_line(401, "ab", headers) == "HTTP error 401 (2 characters)"

    def test_no_body_text_is_in_the_line(self) -> None:
        assert "dana.reyes" not in error_log_line(403, _PERSONAL_BODY, {"Content-Type": "application/json"})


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
    logged = logged_line(caplog.records, logging.ERROR, "HTTP error 401").getMessage()
    assert logged == f"HTTP error 401 (text/html, {len(_HTML_PAGE)} characters)"
    assert_not_logged(caplog.records, "<!DOCTYPE html>", "aui-page-panel", "sign-in page")


@pytest.mark.parametrize("cls", _ATLASSIAN_TOOLSETS)
def test_a_short_body_that_names_a_person_is_not_logged(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)

    ok, _payload = _toolset(cls)._handle_response(_response(403, _PERSONAL_BODY, "text/plain"), "ignored")

    assert ok is False
    logged_line(caplog.records, logging.ERROR, "HTTP error 403 (text/plain")
    assert_not_logged(caplog.records, "dana.reyes@acme.example", "does not have permission")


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
    logged_line(caplog.records, logging.ERROR, "JIRA search_issues failed - Status: 401")
    logged_line(caplog.records, logging.ERROR, "HTTP error 401 (text/html")
    assert_not_logged(caplog.records, "<!DOCTYPE html>", "aui-page-panel", "sign-in page")
