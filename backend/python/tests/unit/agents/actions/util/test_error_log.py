"""An upstream error body is logged on one bounded line (``clip_for_log``), in every Atlassian toolset.

On 10 Dec a Jira 401 answered with Atlassian's whole HTML sign-in page, and ``Jira._handle_response`` logged all of
it at ERROR level (hundreds of lines). The answer it returned was already cut; the log line now is too.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

import pytest

from app.agents.actions.confluence.confluence import Confluence
from app.agents.actions.confluence_data_center.confluence_data_center import (
    ConfluenceDataCenter,
)
from app.agents.actions.jira.jira import Jira
from app.agents.actions.jira_data_center.jira_data_center import JiraDataCenter
from app.agents.actions.util.error_log import ERROR_LOG_LIMIT, clip_for_log

# An Atlassian-style HTML error page: many lines, far longer than the limit.
_HTML_PAGE = "<!DOCTYPE html>\n<html>\n" + "\n".join(
    f'  <div class="aui-page-panel">line {i} of the sign-in page</div>' for i in range(400)
) + "\n</html>\n"


class TestClipForLog:
    def test_a_short_text_is_kept_whole(self) -> None:
        assert clip_for_log("Client must be authenticated") == "Client must be authenticated"

    def test_a_long_text_is_cut_to_the_limit_and_says_how_much_was_left_out(self) -> None:
        clipped = clip_for_log("x" * 1200, limit=100)
        assert clipped == "x" * 100 + "… (1100 more characters)"

    def test_the_line_breaks_of_a_page_become_single_spaces(self) -> None:
        assert clip_for_log("a\n\n  b\tc\r\n") == "a b c"

    def test_text_exactly_at_the_limit_is_not_marked_as_cut(self) -> None:
        assert clip_for_log("y" * 10, limit=10) == "y" * 10

    def test_a_non_string_body_is_logged_as_text(self) -> None:
        assert clip_for_log({"errors": {"summary": "bad"}}) == "{'errors': {'summary': 'bad'}}"


def _html_response(status: int) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.is_json = False
    response.headers = {}
    response.text = MagicMock(return_value=_HTML_PAGE)
    return response


def _toolset(cls: type) -> object:
    toolset = cls.__new__(cls)
    toolset.client = MagicMock()
    return toolset


@pytest.mark.parametrize("cls", [Jira, JiraDataCenter, Confluence, ConfluenceDataCenter])
def test_an_html_error_page_is_logged_on_one_bounded_line(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)

    ok, _payload = _toolset(cls)._handle_response(_html_response(401), "ignored")

    assert ok is False
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR and "HTTP error" in r.getMessage()]
    assert len(errors) == 1
    logged = errors[0]
    assert "\n" not in logged
    assert len(logged) <= len("HTTP error 401: ") + ERROR_LOG_LIMIT + len("… (99999 more characters)")
    assert logged.startswith("HTTP error 401: <!DOCTYPE html> <html>")
    assert "more characters)" in logged


def test_jira_still_returns_the_same_cut_details(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)

    ok, payload = _toolset(Jira)._handle_response(_html_response(401), "ignored")

    assert ok is False
    assert json.loads(payload)["details"] == _HTML_PAGE[:500]
