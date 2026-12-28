"""No Atlassian code logs an upstream response body or request text (docs/logging.md: never log request or
response bodies).

A Jira or Confluence error body can be a whole HTML sign-in page, or a short JSON error that names a person; a
search or issue body is the organisation's own content. Request text is the same: a JQL or CQL query, or a user lookup's query,
holds the names, emails and search terms the agent or the person asked for. The handlers log the HTTP status, their
own context and lengths instead.

The guard reads every Atlassian module (agent toolsets, connectors, clients, permission sync) and fails on:

* a log call whose arguments read a body: ``response.text()``, a name assigned from one, or ``json.dumps(...)``;
* a log call whose arguments hold request text: a name or attribute called ``*jql*``, ``*cql*`` or ``*query``;
* a ``raise`` whose message does either: the exception text reaches the sync and stream logs as ``{e}``.

A body or a query may still be read for a decision (``"free plan" in body``), measured (``len(jql)``) or returned to
the agent; only logging it is refused.
"""

from __future__ import annotations

import ast
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.jira.enrichment import issue_fetcher
from tests.support.log_capture import assert_not_logged, logged_line

_APP = Path(__file__).resolve().parents[5] / "app"
_ATLASSIAN = ("jira", "confluence", "atlassian")
_LOG_LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
_PERSONAL_BODY = '{"errorMessages":["User dana.reyes@acme.example does not have permission"]}'
# A name that holds request text: a JQL or CQL query, or a search or lookup query.
_REQUEST_TEXT = re.compile(r"jql|cql|query$", re.IGNORECASE)


def _atlassian_modules() -> list[Path]:
    return sorted(
        path for path in _APP.rglob("*.py")
        if any(word in part.lower() for part in path.relative_to(_APP).parts for word in _ATLASSIAN)
    )


def _reads_body(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "text"
        and not node.args
    )


def _is_log_call(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LOG_LEVELS):
        return False
    owner = node.func.value
    name = owner.id if isinstance(owner, ast.Name) else owner.attr if isinstance(owner, ast.Attribute) else ""
    return "log" in name.lower()


def _measured(name: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """``len(body)`` or ``type(body)`` says nothing of the content."""
    parent = parents.get(name)
    return isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id in {"len", "type"}


def _body_in(args: list[ast.AST], bodies: set[str], parents: dict[ast.AST, ast.AST]) -> str | None:
    for arg in args:
        for node in ast.walk(arg):
            if _reads_body(node):
                return "response.text()"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "dumps":
                return "json.dumps(...)"
            if isinstance(node, ast.Name) and node.id in bodies and not _measured(node, parents):
                return node.id
            text = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
            if text and _REQUEST_TEXT.search(text) and not _measured(node, parents):
                return text
    return None


def _body_logs(source: str, name: str) -> list[str]:
    """Each ``name:line`` in ``source`` where a log call or a raised message reads a response body or request text."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bodies = {
            target.id
            for node in ast.walk(function) if isinstance(node, ast.Assign) and any(map(_reads_body, ast.walk(node.value)))
            for target in node.targets if isinstance(target, ast.Name)
        }
        for node in ast.walk(function):
            if _is_log_call(node):
                args = [*node.args, *(keyword.value for keyword in node.keywords)]
            elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                args = [*node.exc.args, *(keyword.value for keyword in node.exc.keywords)]
            else:
                continue
            body = _body_in(args, bodies, parents)
            if body:
                found.append(f"{name}:{node.lineno} logs {body}")
    return sorted(set(found))


def test_the_guard_reads_the_atlassian_modules() -> None:
    names = {path.relative_to(_APP).as_posix() for path in _atlassian_modules()}

    assert {
        "agents/actions/jira/jira.py",
        "agents/actions/confluence/confluence.py",
        "connectors/sources/atlassian/jira_cloud/connector.py",
        "connectors/sources/atlassian/jira_data_center/connector.py",
        "connectors/sources/atlassian/jira/enrichment/issue_fetcher.py",
    } <= names


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('def f(r):\n    logger.warning("failed: %s", r.text())', "response.text()"),
        ('def f(r):\n    body = r.text()\n    self.logger.error(f"failed: {body}")', "body"),
        ('def f(r):\n    raise Exception(f"Failed to fetch users: {r.text()}")', "response.text()"),
        ('def f(d):\n    logger.debug(f"full response: {json.dumps(d)[:2000]}")', "json.dumps(...)"),
        ('def f(jql):\n    logger.info(f"Calling Jira search API with JQL: {jql}")', "jql"),
        ('def f(query, r):\n    logger.warning("Jira user lookup for %r failed: HTTP %s", query, r.status)', "query"),
        ('def f(self):\n    self.logger.info("CQL: %s", self.cql)', "cql"),
        ('def f(fixed_jql):\n    raise ValueError(f"Invalid JQL: {fixed_jql}")', "fixed_jql"),
    ],
)
def test_the_guard_finds_a_logged_body(snippet: str, expected: str) -> None:
    last_line = snippet.count("\n") + 1

    assert _body_logs(snippet, "probe.py") == [f"probe.py:{last_line} logs {expected}"]


@pytest.mark.parametrize(
    "snippet",
    [
        'def f(r):\n    body = r.text()\n    if "free plan" in body:\n        logger.warning("refused: HTTP %s", r.status)',
        'def f(r):\n    body = r.text()\n    logger.error("failed", extra={"body_chars": len(body)})',
        'def f(r):\n    raise Exception(f"Failed to fetch users: HTTP {r.status}")',
        'def f(jql):\n    logger.info("Calling Jira search API: JQL of %d characters", len(jql))',
        'def f(jql, e):\n    error_class.log_failure(logger, "jira.search_issues", e, include_error_text=False, jql_chars=len(jql))',
    ],
)
def test_the_guard_lets_a_body_be_read_without_logging_it(snippet: str) -> None:
    assert _body_logs(snippet, "probe.py") == []


def test_no_atlassian_module_logs_a_response_body_or_request_text() -> None:
    found = [
        line
        for path in _atlassian_modules()
        for line in _body_logs(path.read_text(encoding="utf-8-sig"), path.relative_to(_APP.parent).as_posix())
    ]

    assert found == [], "Log the status and your own context, not the response body:\n" + "\n".join(found)


async def test_a_failed_issue_batch_search_logs_the_status_not_the_body(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(issue_fetcher, "logger", logging.getLogger("test.jira_issue_fetcher"))
    caplog.set_level(logging.DEBUG)
    response = MagicMock()
    response.status = 403
    response.text = MagicMock(return_value=_PERSONAL_BODY)
    data_source = MagicMock()
    data_source.search_and_reconsile_issues_using_jql_post = AsyncMock(return_value=response)

    result = await issue_fetcher.batch_fetch_issues(
        data_source, is_cloud=True, issue_ids=["100"], discovered_custom_ids={},
    )

    assert result == {}
    logged_line(caplog.records, logging.WARNING, "Jira batch search HTTP 403")
    assert_not_logged(caplog.records, "dana.reyes@acme.example", "does not have permission")
