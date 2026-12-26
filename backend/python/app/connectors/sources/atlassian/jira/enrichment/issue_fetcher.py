from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from app.connectors.sources.atlassian.jira.enrichment.field_registry import build_search_field_list
from app.config.constants.arangodb import Connectors
from app.config.constants.http_status_code import HttpStatusCode
from app.sources.external.jira.jira import JiraDataSource
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.sources.client.http.http_response import HTTPResponse

logger = create_logger("jira_issue_fetcher")

BATCH_ID_CHUNK_SIZE = 50


def _hostname_from_url(url: str) -> str:
    if not url:
        return ""
    normalized = url if "://" in url else f"https://{url}"
    return (urlparse(normalized).hostname or "").lower()


def is_jira_cloud_base_url(base_url: str) -> bool:
    if not base_url:
        return False
    normalized = base_url if "://" in base_url else f"https://{base_url}"
    parsed = urlparse(normalized)
    if (parsed.hostname or "").lower() != "api.atlassian.com":
        return False
    return "/ex/jira" in (parsed.path or "")


def _is_atlassian_cloud_site_url(base_url: str) -> bool:
    hostname = _hostname_from_url(base_url)
    return hostname.endswith(".atlassian.net")


def resolve_is_cloud_api(
    connector_name: Connectors | str | None,
    base_url: str = "",
) -> bool:
    """Pick Cloud v3 vs DC v2 endpoints from connector type, with URL fallback."""
    if connector_name is not None:
        if isinstance(connector_name, str):
            try:
                connector_name = Connectors(connector_name)
            except ValueError:
                connector_name = None
        if connector_name in (
            Connectors.JIRA,
            Connectors.JIRA_PERSONAL,
            Connectors.JIRA_CLOUD_PERSONAL,
        ):
            return True
        if connector_name in (Connectors.JIRA_DATA_CENTER, Connectors.JIRA_DATA_CENTER_PERSONAL):
            return False
    if is_jira_cloud_base_url(base_url):
        return True
    return _is_atlassian_cloud_site_url(base_url)


def _chunk_ids(issue_ids: list[str], chunk_size: int) -> list[list[str]]:
    if not issue_ids:
        return []
    return [issue_ids[i : i + chunk_size] for i in range(0, len(issue_ids), chunk_size)]


def _build_jql_for_ids(issue_ids: list[str]) -> str:
    quoted = ", ".join(str(i) for i in issue_ids)
    return f"id in ({quoted})"


# Only well-formed keys reach JQL, so a stored value cannot change the query.
_ISSUE_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")


def _build_jql_for_keys(keys: list[str]) -> str:
    return "key in ({})".format(", ".join(f'"{k}"' for k in keys if _ISSUE_KEY_RE.fullmatch(k)))


class IssuesNotRead(Exception):
    """Jira answered a search with an error, so an issue missing from the result says nothing about the issue."""


# Data Center's answer to a search by an id it does not have (Cloud answers with no issue).
_NO_SUCH_ID_RE = re.compile(r"does not exist for the field 'id'", re.IGNORECASE)


def _says_no_such_id(response: Any) -> bool:  # noqa: ANN401 - the client's response
    if response.status != HttpStatusCode.BAD_REQUEST.value:
        return False
    try:
        messages = response.json().get("errorMessages")
    except Exception:
        return False
    return isinstance(messages, list) and len(messages) > 0 and all(_NO_SUCH_ID_RE.search(str(m)) for m in messages)


async def batch_fetch_issues(
    data_source: JiraDataSource,
    *,
    is_cloud: bool,
    issue_ids: list[str],
    discovered_custom_ids: dict[str, list[str]],
    by_key: bool = False,
    site_field_ids: Sequence[str] = (),
    must_read: bool = False,
    on_answer: Callable[[HTTPResponse], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch issues by numeric id (or, with ``by_key``, by issue key) in chunked JQL searches.

    ``by_key`` is for resolving keys to ids: it asks for the summary only.
    With ``must_read`` a failed search raises (``IssuesNotRead`` for an error answer); an issue then missing from the result is
    one Jira does not have, or does not show this account. ``on_answer`` is given each response, which may name the account.
    """
    if not issue_ids:
        return {}

    unique_ids = list(dict.fromkeys(str(i) for i in issue_ids if i))
    if by_key:
        unique_ids = [k for k in unique_ids if _ISSUE_KEY_RE.fullmatch(k)]
    fields = ["summary"] if by_key else build_search_field_list(discovered_custom_ids)
    if not by_key:
        fields = list(dict.fromkeys([*fields, *site_field_ids]))
    result: dict[str, dict[str, Any]] = {}

    for id_chunk in _chunk_ids(unique_ids, BATCH_ID_CHUNK_SIZE):
        jql = _build_jql_for_keys(id_chunk) if by_key else _build_jql_for_ids(id_chunk)
        try:
            if is_cloud:
                response = await data_source.search_and_reconsile_issues_using_jql_post(
                    jql=jql,
                    fields=fields,
                    maxResults=len(id_chunk),
                )
            else:
                response = await data_source.search_issues_post_v2(
                    jql=jql,
                    fields=fields,
                    maxResults=len(id_chunk),
                    startAt=0,
                )
        except Exception as exc:
            logger.warning("Jira batch search failed: %s", exc)
            if must_read:
                raise
            continue

        if on_answer is not None:
            on_answer(response)
        if response.status != HttpStatusCode.OK.value:
            logger.warning("Jira batch search HTTP %s", response.status)
            if must_read and not _says_no_such_id(response):
                raise IssuesNotRead(f"HTTP {response.status}")
            continue

        try:
            payload = response.json()
        except Exception as exc:
            logger.warning("Jira batch search JSON parse failed: %s", exc)
            if must_read:
                raise
            continue

        issues = payload.get("issues") if isinstance(payload, dict) else None
        if not isinstance(issues, list):
            if must_read:
                raise IssuesNotRead("no issue list in the answer")
            continue

        for issue in issues:
            if isinstance(issue, dict) and issue.get("id"):
                result[str(issue["id"])] = issue

    return result
