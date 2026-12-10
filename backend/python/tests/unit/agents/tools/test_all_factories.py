"""Tests for all agent tool factory create_client methods.

Each factory's create_client delegates to the respective client's build_from_toolset.
These tests mock that call and verify the factory correctly passes through config.
"""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    from app.sources.client.jira.jira import JiraClient


class TestDropboxFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.dropbox import DropboxClientFactory
        factory = DropboxClientFactory()
        with patch("app.agents.tools.factories.dropbox.DropboxClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            MockClient.build_from_toolset.assert_awaited_once()
            assert result is not None



class TestLinearFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.linear import LinearClientFactory
        factory = LinearClientFactory()
        with patch("app.agents.tools.factories.linear.LinearClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestMariadbFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.mariadb import MariaDBClientFactory
        factory = MariaDBClientFactory()
        with patch("app.agents.tools.factories.mariadb.MariaDBClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestNotionFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.notion import NotionClientFactory
        factory = NotionClientFactory()
        with patch("app.agents.tools.factories.notion.NotionClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestSlackFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.slack import SlackClientFactory
        factory = SlackClientFactory()
        with patch("app.agents.tools.factories.slack.SlackClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestSalesforceFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.salesforce import SalesforceClientFactory
        factory = SalesforceClientFactory()
        with patch("app.agents.tools.factories.salesforce.SalesforceClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestConfluenceFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.confluence import ConfluenceClientFactory
        factory = ConfluenceClientFactory()
        with patch("app.agents.tools.factories.confluence.ConfluenceClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestConfluenceDataCenterFactory:
    """The DC factory adds an auth-type guardrail before delegating to the shared
    ConfluenceClient.build_from_toolset: only API_TOKEN / BASIC_AUTH may reach it, so
    a DC instance never routes through the Cloud OAuth / cloud-id proxy."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_type", ["API_TOKEN", "BASIC_AUTH", "basic_auth", " api_token "])
    async def test_supported_auth_delegates_to_client(self, auth_type):
        from app.agents.tools.factories.confluence import ConfluenceDataCenterClientFactory
        factory = ConfluenceDataCenterClientFactory()
        with patch("app.agents.tools.factories.confluence.ConfluenceClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"authType": auth_type}, state=None,
            )
            assert result is not None
            MockClient.build_from_toolset.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_type", ["OAUTH", "oauth", "BEARER_TOKEN", "unexpected"])
    async def test_unsupported_auth_rejected(self, auth_type):
        from app.agents.tools.factories.confluence import ConfluenceDataCenterClientFactory
        factory = ConfluenceDataCenterClientFactory()
        with patch("app.agents.tools.factories.confluence.ConfluenceClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            with pytest.raises(ValueError, match="API_TOKEN"):
                await factory.create_client(
                    config_service=MagicMock(), logger=MagicMock(),
                    toolset_config={"authType": auth_type}, state=None,
                )
            MockClient.build_from_toolset.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_auth_type_rejected(self):
        from app.agents.tools.factories.confluence import ConfluenceDataCenterClientFactory
        factory = ConfluenceDataCenterClientFactory()
        with pytest.raises(ValueError, match="missing"):
            await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={}, state=None,
            )


class TestJiraFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.jira import JiraClientFactory
        factory = JiraClientFactory()
        with patch("app.agents.tools.factories.jira.JiraClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None

    @pytest.mark.asyncio
    async def test_create_client_translates_multi_site_to_toolset_auth_error(self):
        """A provider-specific AtlassianMultiSiteError from build_from_toolset is
        translated to the generic ToolsetAuthError the wrapper handles."""
        from app.agents.tools.factories.base import ToolsetAuthError
        from app.agents.tools.factories.jira import JiraClientFactory
        from app.sources.external.common.atlassian import AtlassianMultiSiteError
        factory = JiraClientFactory()
        with patch("app.agents.tools.factories.jira.JiraClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(
                side_effect=AtlassianMultiSiteError("multiple Jira sites")
            )
            with pytest.raises(ToolsetAuthError, match="multiple Jira sites"):
                await factory.create_client(
                    config_service=MagicMock(), logger=MagicMock(),
                    toolset_config={"key": "val"}, state=None
                )


class TestJiraSiteUrlCheck:
    """PP-205: an email + API token is sent to the toolset's base URL itself."""

    @staticmethod
    def _client(base_url: str) -> "JiraClient":
        from app.sources.client.jira.jira import JiraClient, JiraRESTClientViaApiKey
        return JiraClient(JiraRESTClientViaApiKey(base_url, "me@acme.com", "token"))

    @pytest.mark.asyncio
    async def test_the_cloud_toolset_refuses_a_site_that_is_not_atlassian_cloud(self) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset",
                   AsyncMock(return_value=self._client("http://10.0.0.5:8080"))):
            with pytest.raises(ValueError, match="your-company.atlassian.net"):
                await JiraClientFactory().create_client(
                    config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "API_TOKEN"}, state=None,
                )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url", ["https://acme.atlassian.net", "https://acme.atlassian.net/jira/your-work"])
    async def test_the_cloud_toolset_talks_to_the_atlassian_site_root(self, base_url: str) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        client = self._client(base_url)
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset", AsyncMock(return_value=client)):
            assert await JiraClientFactory().create_client(
                config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "API_TOKEN"}, state=None,
            ) is client
        assert client.get_client().get_base_url() == "https://acme.atlassian.net"

    @pytest.mark.asyncio
    async def test_a_token_without_an_email_also_goes_to_the_https_site_root(self) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        from app.sources.client.jira.jira import JiraClient, JiraRESTClientViaToken
        client = JiraClient(JiraRESTClientViaToken("http://acme.atlassian.net/jira", "token", "Bearer"))
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset", AsyncMock(return_value=client)):
            await JiraClientFactory().create_client(
                config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "API_TOKEN"}, state=None,
            )
        assert client.get_client().get_base_url() == "https://acme.atlassian.net"

    @pytest.mark.asyncio
    async def test_an_oauth_client_keeps_the_gateway_url_it_was_given(self) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        from app.sources.client.jira.jira import JiraClient, JiraRESTClientViaToken
        gateway = "https://api.atlassian.com/ex/jira/cloud-id"
        client = JiraClient(JiraRESTClientViaToken(gateway, "token"))
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset", AsyncMock(return_value=client)):
            await JiraClientFactory().create_client(
                config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "OAUTH"}, state=None,
            )
        assert client.get_client().get_base_url() == gateway

    @pytest.mark.asyncio
    async def test_the_data_center_toolset_keeps_its_private_address(self) -> None:
        from app.agents.tools.factories.jira import JiraDataCenterClientFactory
        client = self._client("http://jira.corp.internal:8080")
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset", AsyncMock(return_value=client)):
            assert await JiraDataCenterClientFactory().create_client(
                config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "API_TOKEN"}, state=None,
            ) is client

    @pytest.mark.asyncio
    async def test_a_site_that_is_not_atlassian_is_a_settings_problem_not_a_crash(self) -> None:
        """The agent tells the user an admin must fix the site, instead of the toolset quietly vanishing."""
        from app.agents.tools.factories.base import ToolsetMisconfiguredError
        from app.agents.tools.factories.jira import JiraClientFactory
        with patch("app.agents.tools.factories.jira.JiraClient.build_from_toolset",
                   AsyncMock(return_value=self._client("https://jira.example.com"))):
            with pytest.raises(ToolsetMisconfiguredError, match="your-company.atlassian.net"):
                await JiraClientFactory().create_client(
                    config_service=MagicMock(), logger=MagicMock(), toolset_config={"authType": "API_TOKEN"}, state=None,
                )


class TestJiraSiteUrlCheckOnSave:
    """The same rule, checked when the site URL is saved, so a bad one never reaches an agent run."""

    MESSAGE = "The Jira Cloud site URL must be your Atlassian site, like https://your-company.atlassian.net"

    @pytest.mark.parametrize("base_url", ["https://jira.example.com", "http://10.0.0.5:8080", "acme.atlassian.net.evil.io"])
    def test_a_site_that_is_not_atlassian_is_refused(self, base_url: str) -> None:
        from app.agents.tools.factories.base import ToolsetMisconfiguredError
        from app.agents.tools.factories.jira import JiraClientFactory
        with pytest.raises(ToolsetMisconfiguredError) as exc:
            JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": base_url})
        assert str(exc.value) == self.MESSAGE

    @pytest.mark.parametrize("base_url", [123, ["https://acme.atlassian.net"], {"url": "https://acme.atlassian.net"}, True])
    def test_a_site_that_is_not_text_is_refused(self, base_url: object) -> None:
        from app.agents.tools.factories.base import ToolsetMisconfiguredError
        from app.agents.tools.factories.jira import JiraClientFactory
        with pytest.raises(ToolsetMisconfiguredError) as exc:
            JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": base_url})
        assert str(exc.value) == self.MESSAGE

    @pytest.mark.parametrize("base_url", ["https://acme.atlassian.net", "acme.atlassian.net/jira/your-work", "", None])
    def test_an_atlassian_site_or_none_yet_is_accepted(self, base_url: object) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": base_url})

    def test_an_operator_allowed_host_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        monkeypatch.setenv("PIPESHUB_ATLASSIAN_ALLOWED_SITE_HOSTS", "jira-sim.test")
        JiraClientFactory().check_settings("API_TOKEN", {"baseUrl": "http://jira-sim.test:8080"})

    def test_oauth_matches_the_site_against_the_token_instead(self) -> None:
        from app.agents.tools.factories.jira import JiraClientFactory
        JiraClientFactory().check_settings("OAUTH", {"baseUrl": "https://jira.example.com"})

    def test_data_center_keeps_its_private_address(self) -> None:
        from app.agents.tools.factories.jira import JiraDataCenterClientFactory
        JiraDataCenterClientFactory().check_settings("API_TOKEN", {"baseUrl": "http://jira.corp.internal:8080"})

    def test_other_toolsets_accept_any_settings_by_default(self) -> None:
        from app.agents.tools.factories.confluence import ConfluenceClientFactory
        ConfluenceClientFactory().check_settings("API_TOKEN", {"baseUrl": "https://wiki.example.com"})


class TestJiraDataCenterFactory:
    """The DC factory adds an auth-type guardrail before delegating to the shared
    JiraClient.build_from_toolset: only API_TOKEN / BASIC_AUTH may reach it, so a
    DC instance never routes through the Cloud OAuth / cloud-id proxy."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_type", ["API_TOKEN", "BASIC_AUTH", "basic_auth", " api_token "])
    async def test_supported_auth_delegates_to_client(self, auth_type):
        from app.agents.tools.factories.jira import JiraDataCenterClientFactory
        factory = JiraDataCenterClientFactory()
        with patch("app.agents.tools.factories.jira.JiraClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"authType": auth_type}, state=None,
            )
            assert result is not None
            MockClient.build_from_toolset.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_type", ["OAUTH", "oauth", "SAML", "unexpected"])
    async def test_unsupported_auth_rejected(self, auth_type):
        from app.agents.tools.factories.jira import JiraDataCenterClientFactory
        factory = JiraDataCenterClientFactory()
        with patch("app.agents.tools.factories.jira.JiraClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            with pytest.raises(ValueError, match="API_TOKEN"):
                await factory.create_client(
                    config_service=MagicMock(), logger=MagicMock(),
                    toolset_config={"authType": auth_type}, state=None,
                )
            MockClient.build_from_toolset.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_auth_type_rejected(self):
        from app.agents.tools.factories.jira import JiraDataCenterClientFactory
        factory = JiraDataCenterClientFactory()
        with pytest.raises(ValueError, match="missing"):
            await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={}, state=None,
            )


class TestZoomFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.zoom import ZoomClientFactory
        factory = ZoomClientFactory()
        with patch("app.agents.tools.factories.zoom.ZoomClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestClickupFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.clickup import ClickUpClientFactory
        factory = ClickUpClientFactory()
        with patch("app.agents.tools.factories.clickup.ClickUpClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None

class TestMSGraphOneDriveFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.microsoft import MSGraphClientFactory
        factory = MSGraphClientFactory(service_name="one_drive")
        with patch("app.agents.tools.factories.microsoft.MSGraphClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=MagicMock())
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            assert result is not None


class TestGoogleDriveFactory:
    @pytest.mark.asyncio
    async def test_create_client(self):
        from app.agents.tools.factories.google import GoogleClientFactory
        factory = GoogleClientFactory(service_name="drive")
        mock_google_client = MagicMock()
        mock_google_client.get_client.return_value = MagicMock()
        with patch("app.agents.tools.factories.google.GoogleClient") as MockClient:
            MockClient.build_from_toolset = AsyncMock(return_value=mock_google_client)
            result = await factory.create_client(
                config_service=MagicMock(), logger=MagicMock(),
                toolset_config={"key": "val"}, state=None
            )
            MockClient.build_from_toolset.assert_awaited_once()
            assert result is not None
