"""Jira toolsets never log the JQL or a user lookup's query (docs/logging.md: never log request bodies).

The agent writes the JQL and the lookup query from what a person asked: they hold names, emails and search terms. The
toolsets log the operation, the HTTP status or error class, and the text's length; the text itself still goes to
Jira and back to the agent (``jql_query`` in an error result) unchanged.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.jira.jira import Jira
from app.agents.actions.jira_data_center.jira_data_center import JiraDataCenter
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

_EMAIL = "dana.reyes@acme.example"
# "currentUser" without parentheses is auto-fixed, so this JQL takes the auto-fix path too.
_JQL = f'assignee = currentUser AND reporter = "{_EMAIL}" AND text ~ "payroll dispute"'


def _toolset(cls: type) -> object:
    toolset = cls.__new__(cls)
    toolset.client = MagicMock()
    return toolset


@pytest.mark.parametrize("cls", [Jira, JiraDataCenter])
def test_an_auto_fixed_jql_is_logged_by_its_lengths(cls: type, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    fixed, warning = _toolset(cls)._validate_and_fix_jql(_JQL)

    assert "currentUser()" in fixed and warning
    logged_line(caplog.records, logging.INFO, f"JQL auto-fixed: 1 fix(es), {len(_JQL)} -> {len(fixed)} characters")
    assert_not_logged(caplog.records, _EMAIL, "payroll dispute", "reporter")


async def test_a_jira_search_logs_the_jql_length_not_the_jql(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    jira = _toolset(Jira)
    response = MagicMock(status=500, headers={"Content-Type": "text/plain"}, is_json=False)
    response.text = MagicMock(return_value="boom")
    jira.client.search_and_reconsile_issues_using_jql_post = AsyncMock(return_value=response)

    ok, payload = await jira.search_issues(_JQL)

    assert ok is False
    assert json.loads(payload)["jql_query"]  # the agent still gets the query it sent
    logged_line(caplog.records, logging.INFO, "Calling Jira search API: JQL of")
    assert_not_logged(caplog.records, _EMAIL, "payroll dispute")


@pytest.mark.parametrize(("cls", "event"), [(Jira, "jira.request_failed"), (JiraDataCenter, "jira_data_center.search_issues")])
async def test_a_failed_search_logs_neither_the_jql_nor_the_error_text(
    cls: type, event: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """A client error can quote the request it sent: its text is left out, and so is the JQL."""
    caplog.set_level(logging.DEBUG)
    toolset = _toolset(cls)
    failure = RuntimeError(f"POST /rest/api/2/search failed for jql={_JQL}")
    toolset.client.search_and_reconsile_issues_using_jql_post = AsyncMock(side_effect=failure)
    toolset._run_search = AsyncMock(side_effect=failure)

    ok, payload = await toolset.search_issues(_JQL)

    assert ok is False
    assert json.loads(payload)["jql_query"] == _JQL
    fields = failure_line(caplog.records, event, "internal", logging.ERROR, _EMAIL, "payroll dispute")
    assert fields["jql_chars"] == len(_JQL)
    # Logged once: no other WARNING-or-above line for the same failure.
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [event]
    assert_not_logged(caplog.records, _EMAIL, "payroll dispute")


async def test_every_jira_request_that_raises_logs_its_operation_not_the_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``_jira_failure`` serves every Jira tool: the operation and the error class, never the exception text."""
    caplog.set_level(logging.DEBUG)
    jira = _toolset(Jira)
    jira.client.get_issue = AsyncMock(side_effect=RuntimeError(f"GET /issue/PT-1 failed: assignee {_EMAIL}"))

    ok, payload = await jira.get_issue("PT-1")

    assert ok is False and _EMAIL not in payload
    fields = failure_line(caplog.records, "jira.request_failed", "internal", logging.ERROR, _EMAIL)
    assert fields["operation"] == "getting issue"
    assert_not_logged(caplog.records, _EMAIL)


async def test_a_failed_jira_user_lookup_logs_the_status_not_the_query(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    jira = _toolset(Jira)
    jira.client.find_assignable_users = AsyncMock(return_value=MagicMock(status=503))

    account_id, message = await jira._resolve_user_to_account_id("PT", _EMAIL)

    assert account_id is None and _EMAIL in message  # the agent is told which person was not looked up
    logged_line(caplog.records, logging.WARNING, f"Jira user lookup failed: HTTP 503, query of {len(_EMAIL)} characters")
    assert_not_logged(caplog.records, _EMAIL)


@pytest.mark.parametrize(
    ("cls", "method", "client_call", "expected"),
    [
        (Jira, "_resolve_user_to_account_id", "find_assignable_users", "Jira user lookup failed: ConnectionError"),
        (JiraDataCenter, "_resolve_user_to_name", "find_assignable_users_v2", "Jira Data Center user lookup failed: ConnectionError"),
    ],
)
async def test_a_user_lookup_that_raises_logs_the_error_class_not_its_text(
    cls: type, method: str, client_call: str, expected: str, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    toolset = _toolset(cls)
    setattr(toolset.client, client_call, AsyncMock(side_effect=ConnectionError(f"GET /user/assignable/search?query={_EMAIL}")))

    await getattr(toolset, method)("PT", _EMAIL)

    logged_line(caplog.records, logging.WARNING, expected, f"query of {len(_EMAIL)} characters")
    assert_not_logged(caplog.records, _EMAIL, "assignable/search")
