"""
Client factories for Jira.
"""

from typing import Any, Optional

from app.agents.tools.factories.base import (
    ClientFactory,
    ToolsetAuthError,
    ToolsetMisconfiguredError,
)
from app.config.redaction import REDACTED_PLACEHOLDER
from app.modules.agents.qna.chat_state import ChatState
from app.sources.client.config_error import ADMIN_FIX_AUTH_TYPE
from app.sources.client.jira.jira import (
    JiraClient,
    JiraRESTClientViaApiKey,
    JiraRESTClientViaToken,
)
from app.sources.external.common.atlassian import (
    AtlassianMultiSiteError,
    atlassian_cloud_site_root,
    resolve_preferred_site_with_fallback,
)

# An Atlassian API token is one run of letters, digits and a few symbols. Spaces or quote marks mean something
# else was pasted (a sentence, a quoted value), which Atlassian would only answer with 401 at the first call.
_NOT_IN_AN_API_TOKEN = frozenset("\"'`\u201c\u201d\u2018\u2019")
API_TOKEN_SHAPE_MESSAGE = (
    "That is not a Jira API token: it has spaces or quote marks in it. Create an API token at "
    "https://id.atlassian.com/manage-profile/security/api-tokens and paste the token itself."
)


def _looks_pasted(token: str) -> bool:
    """True when ``token`` (once trimmed, as the client sends it) has whitespace or a quote mark inside it."""
    return any(ch.isspace() or ch in _NOT_IN_AN_API_TOKEN for ch in token.strip())


# ============================================================================
# Jira Client Factory
# ============================================================================

class JiraClientFactory(ClientFactory):
    """
    Factory for creating Jira clients.

    - Toolset-based authentication (new architecture): Uses toolset config from etcd
    """

    # Notification heading for setup failures (the OAuth callback passes it through).
    _AUTH_ERROR_TITLE = "Jira action: Resource-restricted OAuth required"
    # An API token (Basic with an email, Bearer without) is sent to the configured URL, which must
    # then be an Atlassian site.
    _CLOUD_SITE_ONLY = True

    async def create_client(
        self,
        config_service: object,
        logger: Optional[object],
        toolset_config: dict[str, Any],
        state: Optional[ChatState] = None
    ) -> JiraClient:
        """
        Create Jira client instance from toolset configuration.

        Args:
            config_service: Configuration service instance
            logger: Logger instance
            state: Chat state (optional)
            toolset_config: Toolset configuration from etcd (REQUIRED)

        Returns:
            JiraClient instance
        """
        try:
            client = await JiraClient.build_from_toolset(
                toolset_config=toolset_config,
                logger=logger,
                config_service=config_service,
            )
            rest_client = client.get_client()
            if (
                self._CLOUD_SITE_ONLY
                and (toolset_config.get("authType") or "").strip().upper() == "API_TOKEN"
                and isinstance(rest_client, (JiraRESTClientViaApiKey, JiraRESTClientViaToken))
            ):
                rest_client.base_url = self._cloud_site_root(rest_client.get_base_url())
                client.site_url = rest_client.base_url
            return client
        except AtlassianMultiSiteError as e:
            # Translate the provider-specific error to the generic toolset error the
            # wrapper handles, so no Atlassian knowledge leaks into generic code.
            raise ToolsetAuthError(str(e), title=self._AUTH_ERROR_TITLE) from e

    def check_settings(self, auth_type: str, settings: dict[str, Any]) -> None:
        # OAuth needs no check here: its site is matched against the sites the token can reach.
        if not self._CLOUD_SITE_ONLY or (auth_type or "").strip().upper() != "API_TOKEN":
            return
        token = (settings or {}).get("apiToken")
        # A missing token is the route's to refuse; the masked form stands for the stored token and is kept.
        if isinstance(token, str) and token != REDACTED_PLACEHOLDER and _looks_pasted(token):
            raise ToolsetMisconfiguredError(API_TOKEN_SHAPE_MESSAGE)
        site = (settings or {}).get("baseUrl")
        if site is None or (isinstance(site, str) and not site.strip()):
            return  # no site saved yet
        # A value that is not text is no site; refused like one, it never reaches a client build.
        self._cloud_site_root(site if isinstance(site, str) else "")

    @staticmethod
    def _cloud_site_root(site_url: str) -> str:
        try:
            return atlassian_cloud_site_root(site_url)
        except ValueError as e:
            raise ToolsetMisconfiguredError(str(e)) from e

    async def test_connection(
        self,
        *,
        access_token: str,
        auth_config: dict[str, Any],
        config_service: object,
        logger: object | None,
    ) -> None:
        """Reject an OAuth token that can reach multiple Jira sites when no specific
        site (``baseUrl``) is configured — the agent can't know which one to use."""
        base_url = ((auth_config or {}).get("baseUrl") or "").strip()
        try:
            await resolve_preferred_site_with_fallback(
                base_url, access_token, JiraClient.get_accessible_resources,
                logger, "Jira",
            )
        except AtlassianMultiSiteError as e:
            raise ToolsetAuthError(str(e), title=self._AUTH_ERROR_TITLE) from e


class JiraDataCenterClientFactory(JiraClientFactory):
    """Factory for creating Jira Data Center / Server clients.

    Shares ``JiraClient.build_from_toolset`` with the Cloud factory (the toolset
    config store, ``/services/toolsets/...``, is per-user — unlike the connector's
    ``build_from_services`` which reads ``/services/connectors/...``). The only
    Data-Center specialization is a guardrail that mirrors the DC *connector*'s
    ``init`` (connector.py: authType required, restricted to API_TOKEN/BASIC_AUTH):
    it rejects any auth type that would route through the Cloud OAuth / cloud-id
    proxy, so a DC instance always resolves to PAT→Bearer or username/password→Basic
    against the plain instance ``baseUrl``.
    """

    _SUPPORTED_AUTH_TYPES = {"API_TOKEN", "BASIC_AUTH"}
    # A Data Center instance is self-hosted, often on a private address.
    _CLOUD_SITE_ONLY = False

    async def create_client(
        self,
        config_service: object,
        logger: Optional[object],
        toolset_config: dict[str, Any],
        state: Optional[ChatState] = None
    ) -> JiraClient:
        auth_type = str(toolset_config.get("authType", "")).strip().upper()
        if auth_type not in self._SUPPORTED_AUTH_TYPES:
            raise ToolsetMisconfiguredError(
                "Jira Data Center toolset requires authType API_TOKEN (Personal Access "
                f"Token) or BASIC_AUTH (username/password), got '{auth_type or 'missing'}'",
                fix=ADMIN_FIX_AUTH_TYPE,
            )
        return await super().create_client(
            config_service=config_service,
            logger=logger,
            toolset_config=toolset_config,
            state=state,
        )
