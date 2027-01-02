"""A source outage inside a connector's own code answers what the stream routes answer, not "verify your credentials".

Each connector's ``test_connection_and_access`` (run when a connector is turned on, and before cold filter options)
used to turn every failure into False, which the route answers 400 "verify your credentials". An outage (rate limit,
source down or unreachable, timeout) now escapes, and the route answers 429 (+ Retry-After) / 502 / 504; anything
else still answers 400. Connectors that turned a status into a cause-less error now keep it, so the same mapping
applies (start-up: ConnectorInitError raised from the status; filter options: ApiCallError with the status).

Every case runs the real connector method through the real route code (``_build_and_store_connector`` and
``get_filter_field_options``); only the source calls are faked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from box_sdk_gen.box.errors import BoxAPIError, RequestInfo, ResponseInfo
from gitlab.exceptions import GitlabAuthenticationError, GitlabHttpError
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse as SlackSdkResponse

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.api import router as routes
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter.connector import (
    ConfluenceDataCenterConnector,
)
from app.connectors.sources.atlassian.confluence_datacenter_personal.connector import (
    ConfluenceDataCenterPersonalConnector,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.azure_blob.connector import AzureBlobConnector
from app.connectors.sources.azure_files.connector import AzureFilesConnector
from app.connectors.sources.bookstack.connector import BookStackConnector
from app.connectors.sources.box.connector import BoxConnector
from app.connectors.sources.cifs.connector import CifsConnector
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox_individual.connector import (
    DropboxIndividualConnector,
)
from app.connectors.sources.drupal_wiki.connector import DrupalWikiConnector
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.gitlab.connector import GitLabConnector
from app.connectors.sources.google.drive.individual.connector import (
    GoogleDriveIndividualConnector,
)
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.google.gmail.individual import connector as gmail_individual
from app.connectors.sources.google.gmail.team import connector as gmail_team
from app.connectors.sources.google_cloud_storage.connector import GCSConnector
from app.connectors.sources.linear.connector import LinearConnector
from app.connectors.sources.mariadb.connector import MariaDBConnector
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.network_share.errors import NetworkShareAuthError
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.postgres.connector import PostgreSQLConnector
from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
from app.connectors.sources.slack.team.connector import (
    SlackConnector as SlackTeamConnector,
)
from app.connectors.sources.smb.connector import SmbConnector
from app.connectors.sources.snowflake.connector import SnowflakeConnector
from app.connectors.sources.zammad.connector import ZammadConnector
from app.connectors.sources.zendesk.connector import ZendeskConnector
from app.connectors.sources.zoom.connector import ZoomConnector
from app.sources.client.gitlab.gitlab import GitLabReadTimeout
from app.sources.client.snowflake.snowflake import SnowflakeResponse
from app.sources.external.box.box import _failure as box_failure
from app.sources.external.github.github_async import (
    GitHubAsyncDataSource,
    GitHubHTTPError,
)
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource
from app.sources.external.slack.slack import SlackDataSource
from app.sources.external.snowflake.statements import SnowflakeStatementRunner
from app.utils.api_call import ApiCallError
from tests.unit.connectors.api.test_router_vendor_errors import (
    LOG,
    NAME,
    Outcome,
    _build,
    _fake_connector,
    _httpx_status,
    _options_request,
    _outcome,
    _unreachable,
)

pytestmark = pytest.mark.asyncio

VERIFY_CREDENTIALS = "Connection test failed. Please verify your credentials have proper access."

# (id, failure, status, Retry-After)
OUTAGES = [
    ("503", _httpx_status(503), 502, None),
    ("429", _httpx_status(429, {"Retry-After": "7"}), 429, "7"),
    ("unreachable", _unreachable(), 502, None),
    ("timeout", asyncio.TimeoutError(), 504, None),
]
# Not an outage: the connector's own answer (400) is kept.
NOT_OUTAGES = [("401", _httpx_status(401)), ("403", _httpx_status(403)), ("bug", KeyError("token-abc"))]


def _bare(cls: type, **attrs: Any) -> Any:  # noqa: ANN401
    connector = cls.__new__(cls)
    connector.logger = LOG
    for name, value in attrs.items():
        setattr(connector, name, value)
    return connector


def _ds(**calls: AsyncMock) -> AsyncMock:
    """A fresh-datasource getter whose datasource has these calls."""
    return AsyncMock(return_value=MagicMock(**calls))


def _gmail_policy(module: Any, fail: AsyncMock) -> Any:  # noqa: ANN401
    """GmailCallPolicy retries transient failures for up to 15 s; the policy itself is not under test."""
    return patch.object(module, "GmailCallPolicy", return_value=MagicMock(run=fail))


# id -> builds the connector whose source call is ``fail``; returns (connector, patch or None)
Factory = Callable[[AsyncMock], tuple[Any, Any]]
CONNECTORS: dict[str, Factory] = {
    "confluence_datacenter": lambda fail: (_bare(
        ConfluenceDataCenterConnector, external_client=MagicMock(), _get_fresh_datasource=_ds(get_spaces_v1=fail)), None),
    "confluence_datacenter_personal": lambda fail: (_bare(
        ConfluenceDataCenterPersonalConnector, external_client=MagicMock(),
        _get_fresh_datasource=_ds(get_spaces_v1=fail)), None),
    "jira_cloud": lambda fail: (_bare(
        JiraConnector, site_url="https://acme.atlassian.net", data_source=MagicMock(), _get_fresh_datasource=_ds(get_current_user=fail)), None),
    "jira_data_center": lambda fail: (_bare(
        JiraDataCenterConnector, site_url="https://jira.example", data_source=MagicMock(), _get_fresh_datasource=_ds(get_current_user_v2=fail)), None),
    "azure_files": lambda fail: (_bare(AzureFilesConnector, data_source=MagicMock(), _access_problem=fail), None),
    "bookstack": lambda fail: (_bare(BookStackConnector, data_source=MagicMock(
        list_books=fail, list_users=AsyncMock(), list_roles=AsyncMock(), list_audit_log=AsyncMock())), None),
    "box": lambda fail: (_bare(BoxConnector, data_source=MagicMock(get_current_user=fail)), None),
    "dropbox": lambda fail: (_bare(DropboxConnector, data_source=MagicMock(team_token_get_authenticated_admin=fail)), None),
    "dropbox_individual": lambda fail: (_bare(
        DropboxIndividualConnector, data_source=MagicMock(users_get_current_account=fail)), None),
    "github_teams": lambda fail: (_bare(GitHubTeamsConnector, data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), ds_call=fail)), None),
    "gitlab": lambda fail: (_bare(GitLabConnector, data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), call_with_auth_retry=fail)), None),
    "drive_individual": lambda fail: (_bare(
        GoogleDriveIndividualConnector, drive_data_source=MagicMock(about_get=fail), google_client=MagicMock(),
        _get_fresh_datasource=AsyncMock()), None),
    "drive_team": lambda fail: (_bare(
        GoogleDriveTeamConnector, drive_data_source=MagicMock(), admin_data_source=MagicMock(users_get=fail),
        drive_client=MagicMock(), admin_client=MagicMock(), config={"credentials": {"auth": {"adminEmail": "a@x.io"}}},
        _service_account_client_id=MagicMock(return_value="123")), None),
    "gmail_individual": lambda fail: (_bare(
        gmail_individual.GoogleGmailIndividualConnector, gmail_data_source=MagicMock(), gmail_client=MagicMock(),
        _get_fresh_datasource=AsyncMock()), _gmail_policy(gmail_individual, fail)),
    "gmail_team": lambda fail: (_bare(
        gmail_team.GoogleGmailTeamConnector, gmail_data_source=MagicMock(), admin_data_source=MagicMock(),
        gmail_client=MagicMock(), admin_client=MagicMock(), config={"credentials": {"auth": {"adminEmail": "a@x.io"}}},
    ), _gmail_policy(gmail_team, fail)),
    "google_cloud_storage": lambda fail: (_bare(GCSConnector, data_source=MagicMock(list_buckets=fail)), None),
    "linear": lambda fail: (_bare(
        LinearConnector, data_source=MagicMock(), _get_fresh_datasource=AsyncMock(), _with_transient_retry=fail), None),
    "mariadb": lambda fail: (_bare(MariaDBConnector, data_source=MagicMock(test_connection=fail)), None),
    "outlook": lambda fail: (_bare(
        OutlookConnector, external_outlook_client=MagicMock(), credentials=MagicMock(),
        external_users_client=MagicMock(users_user_list_user=fail)), None),
    "outlook_individual": lambda fail: (_bare(
        OutlookIndividualConnector, external_outlook_client=MagicMock(), _get_fresh_graph_client=AsyncMock(),
        _call_graph=fail), None),
    "sharepoint_online": lambda fail: (_bare(SharePointConnector, rate_limiter=MagicMock(), client=MagicMock(
        sites=MagicMock(by_site_id=MagicMock(return_value=MagicMock(get=fail))))), None),
    "notion": lambda fail: (_bare(
        NotionConnector, notion_client=MagicMock(), _get_fresh_datasource=AsyncMock(),
        _assert_required_capabilities=fail), None),
    "postgres": lambda fail: (_bare(PostgreSQLConnector, data_source=MagicMock(test_connection=fail)), None),
    "salesforce": lambda fail: (_bare(SalesforceConnector, data_source=MagicMock(), _get_api_version=fail), None),
    "slack_individual": lambda fail: (_bare(SlackIndividualConnector, _fresh_datasource=fail), None),
    "snowflake": lambda fail: (_bare(SnowflakeConnector, runner=MagicMock(run=fail)), None),
    "zammad": lambda fail: (_bare(ZammadConnector, _get_fresh_datasource=_ds(get_current_user=fail)), None),
    "zoom": lambda fail: (_bare(ZoomConnector, data_source=MagicMock(), _get_fresh_datasource=_ds(users=fail)), None),
}


async def _start(factory: Factory, fail: AsyncMock) -> Outcome:
    """Turn the connector on: the route's build runs the connector's real connection test."""
    real, patcher = factory(fail)
    fake = _fake_connector()
    fake.test_connection_and_access = real.test_connection_and_access
    if patcher is None:
        return await _build(fake)
    with patcher:
        return await _build(fake)


@pytest.mark.parametrize(("case", "failure", "status", "retry_after"), OUTAGES, ids=[o[0] for o in OUTAGES])
@pytest.mark.parametrize("name", list(CONNECTORS))
async def test_connection_test_outage_answers_the_outage_status(
    name: str, case: str, failure: BaseException, status: int, retry_after: str | None,
) -> None:
    code, detail, headers = await _start(CONNECTORS[name], AsyncMock(side_effect=failure))
    assert (code, headers.get("Retry-After")) == (status, retry_after), (code, detail, headers)
    assert detail != VERIFY_CREDENTIALS


@pytest.mark.parametrize(("case", "failure"), NOT_OUTAGES, ids=[o[0] for o in NOT_OUTAGES])
@pytest.mark.parametrize("name", list(CONNECTORS))
async def test_connection_test_failure_that_is_not_an_outage_stays_400(
    name: str, case: str, failure: BaseException,
) -> None:
    code, detail, _ = await _start(CONNECTORS[name], AsyncMock(side_effect=failure))
    assert code == HttpStatusCode.BAD_REQUEST.value, (code, detail)
    assert "token-abc" not in str(detail)


# SMB and CIFS catch only their own listing errors and OSError, so an outage there is an OSError.
NETWORK_SHARES = {
    "smb": lambda fail: _bare(SmbConnector, data_source=MagicMock(list_shares=fail), configured_share=None,
                              _auth_error=AsyncMock(), _describe=AsyncMock(return_value="refused")),
    "cifs": lambda fail: _bare(CifsConnector, data_source=MagicMock(list_shares=fail), configured_share=None,
                               _auth_error=AsyncMock()),
}


@pytest.mark.parametrize(
    ("case", "failure", "status"),
    [
        ("refused", ConnectionRefusedError(111, "Connection refused"), 502),
        ("timeout", TimeoutError("timed out"), 504),
        ("auth", NetworkShareAuthError("logon failure"), 400),
        ("permission", PermissionError(13, "denied"), 400),
    ],
    ids=["refused", "timeout", "auth", "permission"],
)
@pytest.mark.parametrize("name", list(NETWORK_SHARES))
async def test_network_share_outage_answers_the_outage_status(
    name: str, case: str, failure: BaseException, status: int,
) -> None:
    real = NETWORK_SHARES[name](AsyncMock(side_effect=failure))
    fake = _fake_connector()
    fake.test_connection_and_access = real.test_connection_and_access
    code, detail, _ = await _build(fake)
    assert code == status, (code, detail)
    real._auth_error.assert_awaited_once()  # the admin's notification is unchanged


# --- connection tests that read a raw HTTP status ---------------------------------------------------------------

RAW_STATUS_CONNECTORS = {
    name: CONNECTORS[name]
    for name in ("confluence_datacenter", "confluence_datacenter_personal", "jira_cloud", "jira_data_center")
}


@pytest.mark.parametrize(
    ("source_status", "status"), [(503, 502), (429, 429), (504, 504), (401, 400), (404, 400)],
    ids=["503", "429", "504", "401", "404"],
)
@pytest.mark.parametrize("name", list(RAW_STATUS_CONNECTORS))
async def test_connection_test_status_answers_the_outage_status(name: str, source_status: int, status: int) -> None:
    response = AsyncMock(return_value=MagicMock(status=source_status))
    code, detail, _ = await _start(RAW_STATUS_CONNECTORS[name], response)
    assert code == status, (code, detail)


@pytest.mark.parametrize("name", list(RAW_STATUS_CONNECTORS))
async def test_connection_test_ok_status_passes(name: str) -> None:
    real, _ = RAW_STATUS_CONNECTORS[name](AsyncMock(return_value=MagicMock(status=200)))
    assert await real.test_connection_and_access() is True


@pytest.mark.parametrize("name", ["confluence_datacenter", "confluence_datacenter_personal"])
async def test_confluence_data_center_no_response_stays_400(name: str) -> None:
    code, _, _ = await _start(CONNECTORS[name], AsyncMock(return_value=None))
    assert code == HttpStatusCode.BAD_REQUEST.value


# --- a connector's own words raised from a status keep the outage's status -----------------------------------------


def _confluence_cloud(status: int) -> ConfluenceConnector:
    client = MagicMock()
    client.get_client.return_value.get_base_url.return_value = "https://acme.atlassian.net/wiki/api/v2"
    response = MagicMock(status=status)
    response.text.return_value = ""
    return _bare(ConfluenceConnector, external_client=client,
                 _get_fresh_datasource=_ds(get_spaces=AsyncMock(return_value=response)))


def _github_rate_limited(retry_after_seconds: float | None) -> GitHubTeamsConnector:
    response = MagicMock(success=False, status_code=429, retry_after_seconds=retry_after_seconds,
                         api_message="API rate limit exceeded", error="rate limited")
    return _bare(GitHubTeamsConnector, data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), ds_call=AsyncMock(return_value=response)))


def _zendesk(status: int) -> ZendeskConnector:
    response = MagicMock(success=False, status_code=status, error="Service Unavailable")
    return _bare(ZendeskConnector, _call_api=AsyncMock(return_value=response), _subdomain=MagicMock(return_value="acme"))


def _azure_blob(problem: AsyncMock) -> AzureBlobConnector:
    return _bare(AzureBlobConnector, data_source=MagicMock(), _connection_problem=problem, _notify_error=AsyncMock())


def _drupal(users_status: int, spaces_status: int = 200) -> DrupalWikiConnector:
    def response(status: int) -> MagicMock:
        answer = MagicMock(status=status)
        answer.json.side_effect = ValueError("no body")
        answer.text.return_value = ""
        return answer

    return _bare(DrupalWikiConnector, client=MagicMock(), data_source=MagicMock(
        list_users=AsyncMock(return_value=response(users_status)),
        list_spaces=AsyncMock(return_value=response(spaces_status)),
    ))


@pytest.mark.parametrize(
    ("make", "status", "retry_after", "words"),
    [
        (lambda: _confluence_cloud(503), 502, None, "did not answer the connection test (HTTP 503)"),
        (lambda: _confluence_cloud(429), 429, None, "did not answer the connection test (HTTP 429)"),
        (lambda: _confluence_cloud(401), 400, None, "rejected the credentials (HTTP 401)"),
        (lambda: _confluence_cloud(404), 400, None, "No Confluence site was found"),
        (lambda: _github_rate_limited(90), 429, "90", "rate limit for this token is used up"),
        (lambda: _github_rate_limited(None), 429, None, "GitHub gave no time to wait"),
        (lambda: _zendesk(503), 502, None, "Zendesk connection test failed (HTTP 503)"),
        (lambda: _zendesk(400), 400, None, "Zendesk connection test failed (HTTP 400)"),
        (lambda: _drupal(503), 502, None, "Drupal Wiki failed the connection test"),
        (lambda: _drupal(400), 400, None, "Drupal Wiki failed the connection test"),
        (lambda: _drupal(200, 503), 502, None, "Drupal Wiki could not list spaces"),
        (lambda: _drupal(200, 400), 400, None, "Drupal Wiki could not list spaces"),
        (lambda: _azure_blob(AsyncMock(side_effect=_httpx_status(503))), 502, None, "Azure Blob: "),
        (lambda: _azure_blob(AsyncMock(side_effect=_unreachable())), 502, None, "Azure Blob: "),
        (lambda: _azure_blob(AsyncMock(side_effect=_httpx_status(403))), 400, None, "Azure Blob: "),
        (lambda: _azure_blob(AsyncMock(return_value="the account cannot list blobs")), 400, None,
         "Azure Blob: the account cannot list blobs"),
    ],
    ids=["confluence-503", "confluence-429", "confluence-401", "confluence-404", "github-429-wait", "github-429",
         "zendesk-503", "zendesk-400", "drupal-users-503", "drupal-users-400", "drupal-spaces-503", "drupal-spaces-400",
         "azure-blob-503", "azure-blob-unreachable", "azure-blob-403", "azure-blob-problem"],
)
async def test_connectors_own_words_keep_the_outage_status(
    make: Callable[[], Any], status: int, retry_after: str | None, words: str,
) -> None:
    fake = _fake_connector()
    fake.test_connection_and_access = make().test_connection_and_access
    code, detail, headers = await _build(fake)
    assert (code, headers.get("Retry-After")) == (status, retry_after), (code, detail, headers)
    assert words in detail


# --- filter options: a listing that fails with a status keeps it ---------------------------------------------------


async def _options_for(connector: Any, filter_key: str) -> Outcome:  # noqa: ANN401
    request = _options_request()
    request.app.state.connector_registry.get_connector_metadata = AsyncMock(return_value={
        "config": {"filters": {"sync": {"schema": {"fields": [{"name": filter_key, "optionSourceType": "dynamic"}]}}}},
    })
    with patch.object(routes, "check_beta_connector_access", AsyncMock()), \
         patch.object(routes, "_get_connector_from_container", return_value=connector):
        return await _outcome(routes.get_filter_field_options(
            "c1", filter_key, request, page=1, limit=20, search=None, cursor=None,
            context_group_path=None, exclude_context_group_path=None, graph_provider=AsyncMock(),
        ))


def _listing(cls: type, call: str, status: int | None, **attrs: Any) -> Any:  # noqa: ANN401
    response = None if status is None else MagicMock(status=status)
    connector = _bare(cls, _get_fresh_datasource=_ds(**{call: AsyncMock(return_value=response)}), **attrs)
    connector.connector_instance_name = NAME
    return connector


CONFLUENCE_CLIENT = MagicMock()
CONFLUENCE_CLIENT.get_client.return_value.get_base_url.return_value = "https://acme.atlassian.net/wiki/api/v2"
LISTINGS = {
    "confluence_cloud": (lambda s: _listing(ConfluenceConnector, "get_spaces", s, external_client=CONFLUENCE_CLIENT),
                         "space_keys"),
    "confluence_datacenter": (lambda s: _listing(ConfluenceDataCenterConnector, "get_spaces_v1", s), "space_keys"),
    "confluence_datacenter_personal": (
        lambda s: _listing(ConfluenceDataCenterPersonalConnector, "get_spaces_v1", s), "space_keys"),
    "jira_cloud": (lambda s: _listing(JiraConnector, "search_projects", s), "project_keys"),
    "jira_data_center": (lambda s: _listing(JiraDataCenterConnector, "list_projects_get_v2", s), "project_keys"),
}


@pytest.mark.parametrize(
    ("source_status", "status", "words"),
    [(429, 429, "Too many requests"), (503, 502, "Could not reach"), (401, 409, "Reconnect it"),
     (None, 500, "We couldn't load the options for this filter")],
    ids=["429", "503", "401", "no-response"],
)
@pytest.mark.parametrize("name", list(LISTINGS))
async def test_filter_options_listing_failure_keeps_the_source_status(
    name: str, source_status: int | None, status: int, words: str,
) -> None:
    make, filter_key = LISTINGS[name]
    code, detail, _ = await _options_for(make(source_status), filter_key)
    assert code == status, (code, detail)
    assert words in detail


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
async def test_project_listing_that_cannot_be_read_stays_the_generic_500(cls: type) -> None:
    connector = _listing(cls, "search_projects" if cls is JiraConnector else "list_projects_get_v2", 200)
    connector._safe_json_parse = MagicMock(return_value=None)
    code, detail, _ = await _options_for(connector, "project_keys")
    assert code == HttpStatusCode.INTERNAL_SERVER_ERROR.value, (code, detail)


class _EveryCall:
    """A datasource whose every listing call answers ``response``: the space, page and blog post listings, searched or not."""

    def __init__(self, response: object) -> None:
        self.response = response

    def __getattr__(self, name: str) -> AsyncMock:
        return AsyncMock(return_value=self.response)


CONFLUENCE_LISTINGS = {
    "confluence_cloud": lambda ds: _bare(ConfluenceConnector, external_client=CONFLUENCE_CLIENT,
                                         _get_fresh_datasource=AsyncMock(return_value=ds)),
    "confluence_datacenter": lambda ds: _bare(ConfluenceDataCenterConnector, _get_fresh_datasource=AsyncMock(return_value=ds)),
    "confluence_datacenter_personal": lambda ds: _bare(
        ConfluenceDataCenterPersonalConnector, _get_fresh_datasource=AsyncMock(return_value=ds)),
}


@pytest.mark.parametrize("search", [None, "road"], ids=["list", "search"])
@pytest.mark.parametrize("filter_key", ["space_keys", "page_ids", "blogpost_ids"])
@pytest.mark.parametrize("name", list(CONFLUENCE_LISTINGS))
async def test_confluence_listing_keeps_the_status_on_every_listing(name: str, filter_key: str, search: str | None) -> None:
    connector = CONFLUENCE_LISTINGS[name](_EveryCall(MagicMock(status=429)))
    connector.connector_instance_name = NAME
    with pytest.raises(ApiCallError) as raised:
        await connector.get_filter_options(filter_key=filter_key, page=1, limit=20, search=search)
    assert raised.value.status_code == 429


# --- data sources that answer a failure as an envelope with the source status --------------------------------------
# Each envelope is built by the real data-source code from the real SDK error.


def _box(status: int, headers: dict[str, str] | None = None) -> BoxConnector:
    error = BoxAPIError(RequestInfo("GET", "https://api.box.com/2.0/users/me", {}, {}),
                        ResponseInfo(status, headers or {}), str(status))
    return _bare(BoxConnector, data_source=MagicMock(get_current_user=AsyncMock(return_value=box_failure(error))))


def _github(status: int) -> GitHubTeamsConnector:
    envelope = GitHubAsyncDataSource._err(GitHubHTTPError(status, "Service Unavailable"))
    return _bare(GitHubTeamsConnector, data_source=MagicMock(), runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), ds_call=AsyncMock(return_value=envelope)))


def _gitlab(error: Exception) -> GitLabConnector:
    data_source = GitLabDataSource.__new__(GitLabDataSource)
    data_source._sdk = MagicMock(auth=MagicMock(side_effect=error), http_get=MagicMock(side_effect=error))
    return _bare(GitLabConnector, data_source=data_source, runtime=MagicMock(
        refresh_token_if_needed=AsyncMock(), call_with_auth_retry=AsyncMock(side_effect=lambda op, **_: op())))


def _snowflake(status: int, sql_state: str | None = None) -> SnowflakeConnector:
    refused = SnowflakeResponse(success=False, status_code=status, sql_state=sql_state, code="000606", error="refused")
    data_source = MagicMock(execute_sql=AsyncMock(return_value=refused))
    return _bare(SnowflakeConnector, runner=SnowflakeStatementRunner(data_source, warehouse="WH", sleep=AsyncMock()))


def _slack_auth_test(cls: type, status: int, code: str, headers: dict[str, str] | None = None) -> Any:  # noqa: ANN401
    """auth.test answered as a failed response by the real data source, from the error the SDK raises."""
    sdk_response = SlackSdkResponse(client=None, http_verb="POST", api_url="https://slack.com/api/auth.test",
                                    req_args={}, data={"ok": False, "error": code}, headers=headers or {},
                                    status_code=status)
    data_source = SlackDataSource.__new__(SlackDataSource)
    data_source.client = MagicMock()
    data_source._call = AsyncMock(side_effect=SlackApiError("The request to the Slack API failed.", sdk_response))
    return _bare(cls, _fresh_datasource=AsyncMock(return_value=data_source), connector_instance_name=NAME)


@pytest.mark.parametrize(
    ("make", "status", "retry_after"),
    [
        (lambda: _slack_auth_test(SlackIndividualConnector, 429, "ratelimited", {"retry-after": "30"}), 429, "30"),
        (lambda: _slack_auth_test(SlackIndividualConnector, 503, "service_unavailable"), 502, None),
        (lambda: _slack_auth_test(SlackIndividualConnector, 200, "invalid_auth"), 400, None),
        (lambda: _box(503), 502, None),
        (lambda: _box(429, {"retry-after": "30"}), 429, "30"),
        (lambda: _box(401), 400, None),
        (lambda: _box(404), 400, None),
        (lambda: _github(503), 502, None),
        (lambda: _github(502), 502, None),
        (lambda: _github(403), 400, None),
        (lambda: _github(404), 400, None),
        (lambda: _gitlab(GitlabHttpError("503: Service Unavailable", response_code=503)), 502, None),
        (lambda: _gitlab(GitlabHttpError("429: Too Many Requests", response_code=429)), 429, None),
        (lambda: _gitlab(GitlabAuthenticationError("401: Unauthorized", response_code=401)), 400, None),
        (lambda: _gitlab(GitlabHttpError("403: Forbidden", response_code=403)), 400, None),
        (lambda: _gitlab(GitLabReadTimeout("read timed out")), 504, None),
        (lambda: _snowflake(422, "57P03"), 502, None),  # the warehouse cannot be resumed
        (lambda: _snowflake(422, "57014"), 502, None),  # the statement timed out
        (lambda: _snowflake(422, "53200"), 502, None),  # insufficient resources
        (lambda: _snowflake(503), 502, None),
        (lambda: _snowflake(422, "42501"), 400, None),  # insufficient privileges
        (lambda: _snowflake(401), 400, None),
    ],
    ids=["slack-429", "slack-503", "slack-invalid-auth", "box-503", "box-429", "box-401", "box-404", "github-503", "github-502", "github-403", "github-404",
         "gitlab-503", "gitlab-429", "gitlab-401", "gitlab-403", "gitlab-timeout", "snowflake-57P03", "snowflake-57014",
         "snowflake-53200", "snowflake-503", "snowflake-42501", "snowflake-401"],
)
async def test_failure_envelope_with_an_outage_status_answers_the_outage_status(
    make: Callable[[], Any], status: int, retry_after: str | None,
) -> None:
    fake = _fake_connector()
    fake.test_connection_and_access = make().test_connection_and_access
    code, detail, headers = await _build(fake)
    assert (code, headers.get("Retry-After")) == (status, retry_after), (code, detail, headers)
    assert (detail == VERIFY_CREDENTIALS) is (status == HttpStatusCode.BAD_REQUEST.value), detail


@pytest.mark.parametrize(
    ("status", "code", "headers", "answer", "retry_after", "words"),
    [
        (429, "ratelimited", {"retry-after": "30"}, 429, "30", "did not answer the connection test (HTTP 429)"),
        (503, "service_unavailable", {}, 502, None, "did not answer the connection test (HTTP 503)"),
        (200, "invalid_auth", {}, 400, None, "Slack refused the token"),
    ],
    ids=["429", "503", "invalid-auth"],
)
async def test_slack_team_failed_connection_test_response_keeps_the_outage_status(
    status: int, code: str, headers: dict[str, str], answer: int, retry_after: str | None, words: str,
) -> None:
    fake = _fake_connector()
    fake.test_connection_and_access = _slack_auth_test(SlackTeamConnector, status, code, headers).test_connection_and_access
    got, detail, got_headers = await _build(fake)
    assert (got, got_headers.get("Retry-After")) == (answer, retry_after), (got, detail, got_headers)
    assert words in detail
