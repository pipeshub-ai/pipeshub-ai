"""A connector whose filter options call fails lets the route answer it, instead of a 200 that carries the error text.

These connectors caught every failure of their option listing and answered 200 ``{success: false, message: str(e)}``,
so the filter dropdown showed the SDK's text (hosts, request ids) and no status ever said "rate limited" or "down".
Now the failure reaches ``get_filter_field_options``, which answers what #6693 maps: 429 (+ Retry-After), 502, 504,
409 for a reconnect, 403 for a refused account, and the generic 500 (without the text) for anything else.

Every case runs the connector's real ``get_filter_options`` through the real route; only the source call is faked.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from azure.core.exceptions import ServiceRequestError
from google.api_core import exceptions as gexc

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.api import router as routes
from app.connectors.sources.azure_files.connector import AzureFilesConnector
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.github_teams.filters import FiltersHelper as GitHubFilters
from app.connectors.sources.github_teams.users import UsersSync
from app.connectors.sources.gitlab.connector import GitLabConnector
from app.connectors.sources.gitlab.filters import FiltersHelper as GitLabFilters
from app.connectors.sources.google_cloud_storage.connector import GCSConnector
from app.connectors.sources.mariadb.connector import MariaDBConnector
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.connectors.sources.postgres.connector import PostgreSQLConnector
from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
from app.connectors.sources.slack.team.connector import SlackConnector
from app.sources.client.github.github import GitHubResponse
from app.sources.client.gitlab.gitlab import GitLabResponse
from app.sources.external.azure.azure_files import AzureFilesDataSource
from app.sources.external.gcs.gcs import GCSDataSource
from tests.unit.connectors.api.test_router_vendor_errors import (
    LOG,
    NAME,
    Outcome,
    _httpx_status,
    _options_request,
    _outcome,
    _unreachable,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.asyncio

GENERIC_500 = "We couldn't load the options for this filter."
SECRET = "https://vendor.example/api?token=sk-secret"

FAILURES = [
    ("503", _httpx_status(503), 502, "Could not reach", None),
    ("429", _httpx_status(429, {"Retry-After": "11"}), 429, "Too many requests", "11"),
    ("unreachable", _unreachable(), 502, "Could not reach", None),
    ("timeout", asyncio.TimeoutError(), 504, "timed out", None),
    ("401", _httpx_status(401), 409, "Reconnect it", None),
    ("403", _httpx_status(403), 403, "Access was denied", None),
    ("bug", RuntimeError(SECRET), 500, GENERIC_500, None),
]


def _bare(cls: type, **attrs: Any) -> Any:  # noqa: ANN401
    connector = cls.__new__(cls)
    connector.logger = LOG
    connector.connector_instance_name = NAME
    for name, value in attrs.items():
        setattr(connector, name, value)
    return connector


def _github(fail: AsyncMock) -> GitHubTeamsConnector:
    connector = _bare(GitHubTeamsConnector, connector_id="github-1", data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), ds_call=fail))
    connector.filters = GitHubFilters(connector)
    return connector


def _gitlab(fail: AsyncMock) -> GitLabConnector:
    connector = _bare(GitLabConnector, data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), ds_call=fail), scope=MagicMock(
        list_groups_scope_kwargs=MagicMock(return_value={})))
    connector.filters = GitLabFilters(connector)
    return connector


# id -> (connector whose source call is ``fail``, filter key)
CONNECTORS: dict[str, tuple[Callable[[AsyncMock], Any], str]] = {
    "google_cloud_storage": (lambda fail: _bare(GCSConnector, data_source=MagicMock(list_buckets=fail)), "buckets"),
    "azure_files": (lambda fail: _bare(AzureFilesConnector, data_source=MagicMock(list_shares_page=fail)), "shares"),
    "outlook_users": (lambda fail: _bare(
        OutlookConnector, external_users_client=MagicMock(users_user_list_user=fail)), "users"),
    "outlook_groups": (lambda fail: _bare(
        OutlookConnector, external_users_client=MagicMock(groups_list_groups=fail)), "groups"),
    "outlook_individual": (lambda fail: _bare(
        OutlookIndividualConnector, external_outlook_client=MagicMock(), creator_email="a@x.io",
        _get_fresh_graph_client=fail), "folders"),
    "mariadb": (lambda fail: _bare(MariaDBConnector, _table_filter_cache={}, _populate_filter_cache=fail), "tables"),
    "postgres": (lambda fail: _bare(
        PostgreSQLConnector, _schema_filter_cache={}, _table_filter_cache={}, _populate_filter_cache=fail), "schemas"),
    "slack_team": (lambda fail: _bare(
        SlackConnector, channel_filter_cache={}, _populate_channel_filter_cache=fail), "channel_ids"),
    "slack_individual": (lambda fail: _bare(
        SlackIndividualConnector, channel_filter_cache={}, _populate_channel_filter_cache=fail), "channel_ids"),
    "github_teams": (_github, "org_ids"),
    "gitlab": (_gitlab, "group_ids"),
}


async def _options_for(
    connector: Any, filter_key: str, *, search: str | None = None, group_path: str | None = None,  # noqa: ANN401
) -> Outcome:
    request = _options_request()
    request.app.state.connector_registry.get_connector_metadata = AsyncMock(return_value={
        "config": {"filters": {"sync": {"schema": {"fields": [{"name": filter_key, "optionSourceType": "dynamic"}]}}}},
    })
    with patch.object(routes, "check_beta_connector_access", AsyncMock()), \
         patch.object(routes, "_get_connector_from_container", return_value=connector):
        return await _outcome(routes.get_filter_field_options(
            "c1", filter_key, request, page=1, limit=20, search=search, cursor=None,
            context_group_path=[group_path] if group_path else None, exclude_context_group_path=None, graph_provider=AsyncMock(),
        ))


@pytest.mark.parametrize(("case", "failure", "status", "words", "retry_after"), FAILURES, ids=[f[0] for f in FAILURES])
@pytest.mark.parametrize("name", list(CONNECTORS))
async def test_filter_options_failure_is_answered_by_the_route(
    name: str, case: str, failure: BaseException, status: int, words: str, retry_after: str | None,
) -> None:
    make, filter_key = CONNECTORS[name]
    code, detail, headers = await _options_for(make(AsyncMock(side_effect=failure)), filter_key)
    assert (code, headers.get("Retry-After")) == (status, retry_after), (code, detail, headers)
    assert words in str(detail)
    assert "sk-secret" not in str(detail), "the source's error text never reaches the dropdown"


async def test_gcs_real_data_source_failure_is_the_generic_500_without_its_text() -> None:
    """The real GCS data source turns every failure into an envelope whose text holds Google's URL and project id."""
    client = MagicMock(list_buckets=MagicMock(side_effect=gexc.ServiceUnavailable(
        "GET https://storage.googleapis.com/storage/v1/b?project=acme-prod: backend down")))
    data_source = GCSDataSource(MagicMock(get_storage_client=MagicMock(return_value=client)))
    code, detail, _ = await _options_for(_bare(GCSConnector, data_source=data_source), "buckets")
    assert code == HttpStatusCode.INTERNAL_SERVER_ERROR.value, (code, detail)
    assert GENERIC_500 in detail and "acme-prod" not in detail


async def test_azure_files_real_data_source_failure_is_the_generic_500_without_its_text() -> None:
    data_source = AzureFilesDataSource(MagicMock())
    data_source._get_async_share_service_client = AsyncMock(side_effect=ServiceRequestError(
        "Cannot connect to host acme.file.core.windows.net:443"))
    code, detail, _ = await _options_for(_bare(AzureFilesConnector, data_source=data_source), "shares")
    assert code == HttpStatusCode.INTERNAL_SERVER_ERROR.value, (code, detail)
    assert GENERIC_500 in detail and "windows.net" not in detail


@pytest.mark.parametrize(("status", "answer", "words"), [
    (None, 500, GENERIC_500), (401, 409, "Reconnect it"), (429, 429, "Too many requests"), (503, 502, "Could not reach"),
    (504, 504, "timed out"),  # what the data source reports for a request that timed out
])
@pytest.mark.parametrize(("filter_key", "search", "group_path"), [
    ("group_ids", None, None), ("group_ids", "widg", None), ("project_ids", "widg", None), ("branch", None, "team/app"),
])
async def test_a_gitlab_error_envelope_is_an_error_status_without_its_text(
    filter_key: str, search: str | None, group_path: str | None, status: int | None, answer: int, words: str,
) -> None:
    """The GitLab data source returns its failure instead of raising it, with the server's address in the text."""
    failed = GitLabResponse(
        success=False, error="HTTPSConnectionPool(host='gitlab.internal.example', port=443): Read timed out.", status_code=status)
    connector = _gitlab(AsyncMock(return_value=failed))
    connector._is_admin, connector._is_auditor = True, False
    code, detail, _ = await _options_for(connector, filter_key, search=search, group_path=group_path)
    assert code == answer, (code, detail)
    assert words in str(detail) and "gitlab.internal" not in str(detail)


@pytest.mark.parametrize(("status", "error", "answer", "words"), [
    (None, "", 500, GENERIC_500), (401, "", 409, "Reconnect it"), (503, "", 502, "Could not reach"),
    (429, "", 429, "Too many requests"), (403, "API rate limit exceeded", 429, "Too many requests"),
])
@pytest.mark.parametrize(("filter_key", "search", "context", "orgs_listed"), [
    ("org_ids", None, None, False), ("repo_ids", None, "acme", True), ("repo_ids", None, None, True),
    ("repo_ids", None, None, False), ("repo_ids", "widg", None, False), ("repo_ids", "widg", "acme", True),
    ("repo_ids", "widg", None, True), ("branch", None, "acme/app", True),
])
async def test_a_github_error_envelope_is_an_error_status_without_its_text(
    filter_key: str, search: str | None, context: str | None, orgs_listed: bool,
    status: int | None, error: str, answer: int, words: str,
) -> None:
    """The GitHub data source returns its failure instead of raising it, with the server's address in the text."""
    failed = GitHubResponse(
        success=False, error=f"HTTPSConnectionPool(host='github.internal.example', port=443): {error}", status_code=status)
    connector = _github(AsyncMock(return_value=failed))
    connector.runtime.search_call = connector.runtime.ds_call
    connector.sync_filters = None
    connector.users = UsersSync(connector)
    if orgs_listed:
        connector.users._resolve_target_orgs = AsyncMock(return_value=([], True))
    code, detail, _ = await _options_for(connector, filter_key, search=search, group_path=context)
    assert code == answer, (code, detail)
    assert words in str(detail) and "github.internal" not in str(detail)


@pytest.mark.parametrize(("filter_key", "search"), [("group_ids", None), ("group_ids", "widg"), ("project_ids", "widg")])
async def test_an_auditors_failed_second_look_is_not_an_empty_list(filter_key: str, search: str | None) -> None:
    """An auditor whose first listing is empty gets a second, wider one; when that fails, nothing says the list is empty."""
    failed = GitLabResponse(success=False, error="down", status_code=503)
    connector = _gitlab(AsyncMock(side_effect=[GitLabResponse(success=True, data=[]), failed]))
    connector.runtime.paged_list = AsyncMock(return_value=failed)
    connector.scope.picker_kwargs_for_auditor_groups_fallback.return_value = {}
    connector.scope.picker_kwargs_for_auditor_projects_fallback.return_value = {}
    connector._is_admin, connector._is_auditor = False, True
    code, detail, _ = await _options_for(connector, filter_key, search=search)
    assert code == HttpStatusCode.BAD_GATEWAY.value, (code, detail)
