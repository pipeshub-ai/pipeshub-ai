import base64
import logging
from dataclasses import asdict, dataclass
from typing import Any, Optional

from app.config.configuration_service import ConfigurationService
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.constants import OAuthConfigKeys
from app.sources.client.config_error import (
    ADMIN_FIX_AUTH_TYPE,
    ADMIN_FIX_SITE_URL,
    USER_FIX_CREDENTIALS,
    ClientConfigError,
)
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.iclient import IClient
from app.sources.external.common.atlassian import (
    AtlassianCloudResource,
    match_atlassian_cloud_resource,
    resolve_preferred_site_with_fallback,
)
from app.utils.api_call import ApiCallError
from app.utils.error_class import error_text
from app.utils.oauth_config import fetch_toolset_oauth_config_by_id


class JiraConfigUnavailableError(ValueError):
    """The config store could not be read, as opposed to holding no usable Jira config."""


class JiraRESTClientViaUsernamePassword(HTTPClient):
    """JIRA REST client via username and password (HTTP Basic).

    Used for Jira Server / Data Center basic auth. ``token_type`` is forwarded
    to ``HTTPClient`` (default ``Basic``) so the Authorization header matches
    Confluence DC parity.
    """

    def __init__(self, base_url: str, username: str, password: str, token_type: str = "Basic") -> None:
        self.base_url = base_url.rstrip("/")
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        super().__init__(credentials, token_type)

    def get_base_url(self) -> str:
        """Get the base URL"""
        return self.base_url

class JiraRESTClientViaApiKey(HTTPClient):
    """JIRA REST client via API key (Basic auth with email:apiToken)

    Atlassian Cloud uses Basic authentication with email:apiToken format.
    The credentials are base64 encoded and sent as 'Basic <encoded>' header.

    Args:
        base_url: The base URL of the JIRA instance
        email: The email to use for authentication
        api_key: The API key/token to use for authentication
        token_type: Authorization scheme for the encoded credentials (default ``Basic``)
    """

    def __init__(self, base_url: str, email: str, api_key: str, token_type: str = "Basic") -> None:
        credentials = base64.b64encode(f"{email}:{api_key}".encode()).decode()
        super().__init__(credentials, token_type)
        self.base_url = base_url.rstrip("/")
        self.email = email

    def get_base_url(self) -> str:
        """Get the base URL"""
        return self.base_url

class JiraRESTClientViaToken(HTTPClient):
    def __init__(self, base_url: str, token: str, token_type: str = "Bearer") -> None:
        super().__init__(token, token_type)
        self.base_url = base_url
        self.token = token
        self.token_type = token_type

    def get_base_url(self) -> str:
        """Get the base URL"""
        return self.base_url

    def get_token(self) -> str:
        """Get the token (without Bearer prefix)."""
        return self.token

    def set_token(self, token: str) -> None:
        """Set the token and update Authorization header atomically."""
        self.token = token
        self.headers["Authorization"] = f"{self.token_type} {token}"

@dataclass
class JiraUsernamePasswordConfig:
    """Configuration for JIRA REST client via username and password
    Args:
        base_url: The base URL of the JIRA instance
        username: The username to use for authentication
        password: The password to use for authentication
        ssl: Whether to use SSL
    """

    base_url: str
    username: str
    password: str
    ssl: bool = False

    def create_client(self) -> JiraRESTClientViaUsernamePassword:
        return JiraRESTClientViaUsernamePassword(self.base_url, self.username, self.password, "Basic")

    def to_dict(self) -> dict:
        """Convert the configuration to a dictionary"""
        return asdict(self)

@dataclass
class JiraTokenConfig:
    """Configuration for JIRA REST client via token
    Args:
        base_url: The base URL of the JIRA instance
        token: The token to use for authentication
        ssl: Whether to use SSL
    """

    base_url: str
    token: str
    ssl: bool = False

    def create_client(self) -> JiraRESTClientViaToken:
        return JiraRESTClientViaToken(self.base_url, self.token)

    def to_dict(self) -> dict:
        """Convert the configuration to a dictionary"""
        return asdict(self)

@dataclass
class JiraApiKeyConfig:
    """Configuration for JIRA REST client via API key
    Args:
        base_url: The base URL of the JIRA instance
        email: The email to use for authentication
        api_key: The API key to use for authentication
        ssl: Whether to use SSL
    """

    base_url: str
    email: str
    api_key: str
    ssl: bool = False

    def create_client(self) -> JiraRESTClientViaApiKey:
        return JiraRESTClientViaApiKey(self.base_url, self.email, self.api_key)

    def to_dict(self) -> dict:
        """Convert the configuration to a dictionary"""
        return asdict(self)

class JiraClient(IClient):
    """Builder class for JIRA clients with different construction methods"""

    def __init__(self, client: JiraRESTClientViaUsernamePassword | JiraRESTClientViaApiKey | JiraRESTClientViaToken) -> None:
        """Initialize with a JIRA client object"""
        self.client = client
        # Resolved Atlassian site web URL (e.g. https://company.atlassian.net), set by
        # build_from_services so connectors don't re-resolve it. None on other paths.
        self.site_url: Optional[str] = None

    def get_client(self) -> JiraRESTClientViaUsernamePassword | JiraRESTClientViaApiKey | JiraRESTClientViaToken:
        """Return the JIRA client object"""
        return self.client

    def get_site_url(self) -> Optional[str]:
        """Resolved Atlassian site web URL (set by build_from_services), or None."""
        return self.site_url

    @staticmethod
    async def get_accessible_resources(token: str) -> list[AtlassianCloudResource]:
        """Get list of Atlassian sites (Confluence/Jira instances) accessible to the user
        Args:
            token: The authentication token
        Returns:
            List of accessible Atlassian Cloud resources
        """
        RESOURCE_URL = "https://api.atlassian.com/oauth/token/accessible-resources"

        if not token:
            raise ValueError("No token provided for resource fetching")

        http_client = HTTPClient(token, "Bearer")
        request = HTTPRequest(
            url=RESOURCE_URL,
            method="GET",
            headers={"Content-Type": "application/json"}
        )

        try:
            response = await http_client.execute(request)

            # Check if the response is successful
            if response.status != HttpStatusCode.SUCCESS.value:
                # Typed, so the retry classifier reads the status (a 401 is not retried like an outage).
                raise ApiCallError(f"API request failed with status {response.status}", status_code=response.status)

            # Try to parse JSON response
            try:
                response_data = response.json()
            except Exception as json_error:
                raise Exception(f"Failed to parse JSON response: {json_error}")

            # Check if response_data is a list
            if not isinstance(response_data, list):
                raise Exception(f"Expected list of resources, got {type(response_data).__name__}")

            return [
                AtlassianCloudResource(
                    id=resource["id"],
                    name=resource.get("name", ""),
                    url=resource["url"],
                    scopes=resource.get("scopes", []),
                    avatar_url=resource.get("avatarUrl"),
                )
                for resource in response_data
            ]
        except Exception as e:
            raise Exception(f"Failed to fetch accessible resources: {str(e)}") from e
        finally:
            # Close HTTP client to prevent connection leaks on Windows
            await http_client.close()

    @staticmethod
    async def get_cloud_id(token: str, site_url: str) -> str:
        """Resolve cloud ID from accessible resources using ``site_url`` (``auth.baseUrl``)."""
        resources = await JiraClient.get_accessible_resources(token)
        return match_atlassian_cloud_resource(resources, site_url, product="Jira").id

    @staticmethod
    async def get_jira_base_url(token: str, site_url: str) -> str:
        """Get the Jira proxy API base URL for the site matching ``site_url``."""
        cloud_id = await JiraClient.get_cloud_id(token, site_url)
        return f"https://api.atlassian.com/ex/jira/{cloud_id}"

    @classmethod
    def build_with_config(cls, config: JiraUsernamePasswordConfig | JiraTokenConfig | JiraApiKeyConfig) -> "JiraClient":
        """Build JiraClient with configuration (placeholder for future OAuth2/enterprise support)

        Args:
            config: JiraConfigBase instance
        Returns:
            JiraClient instance with placeholder implementation

        """
        return cls(config.create_client())

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
        connector_type: str = "Jira",
        *,
        public_only: bool = True,
    ) -> "JiraClient":
        """Build JiraClient using configuration service
        Args:
            logger: Logger instance
            config_service: Configuration service instance
            connector_instance_id: Optional connector instance ID to get specific instance config
            connector_type: Registry name of the calling connector. Selects which
                ``/services/oauth/<type>`` list the shared OAuth app is read from —
                a Cloud Personal instance's app id is not in the workspace Jira list.
            public_only: Send requests to public addresses only. The default is strict: a
                caller that builds a client for a team connector passes
                ``public_only_for_scope(scope)`` (see ``app.connectors.core.address_policy``)
        Returns:
            JiraClient instance
        """
        # Get Jira configuration from the configuration service
        config = await cls._get_connector_config(logger, config_service, connector_instance_id)
        if not config:
            raise ValueError("Failed to get Jira connector configuration")
        auth_config = config.get("auth",{}) or {}
        if not auth_config:
            raise ValueError("Auth configuration not found in Jira connector configuration")

        # Extract configuration values
        auth_type = str(auth_config.get("authType") or "BEARER_TOKEN").strip().upper()

        # Resolved Atlassian site web URL, surfaced on the returned client so the
        # connector doesn't have to re-resolve it in init().
        site_url = None

        # Create appropriate client based on auth type
        if auth_type == "API_TOKEN":
            # Cloud: email + apiToken → Basic email:apiToken against site URL.
            # Data Center PAT: apiToken only (no email) → Bearer against plain baseUrl (no Cloud proxy).
            base_url = auth_config.get("baseUrl", "").strip()
            email = auth_config.get("email", "").strip()
            api_token = auth_config.get("apiToken", "").strip()

            if not base_url:
                raise ValueError("Base URL is required for API_TOKEN auth")
            if not api_token:
                if email:
                    raise ValueError(
                        "Email and API token are required for API_TOKEN auth"
                    )
                raise ValueError("API token is required for API_TOKEN auth")

            base_url = base_url.rstrip("/")
            site_url = base_url
            if email:
                client = JiraRESTClientViaApiKey(base_url, email, api_token)
            else:
                client = JiraRESTClientViaToken(base_url, api_token, "Bearer")

        elif auth_type == "BASIC_AUTH":
            base_url = auth_config.get("baseUrl", "").strip()
            username = auth_config.get("username", "").strip()
            password = auth_config.get("password", "").strip()
            if not base_url:
                raise ValueError("Base URL is required for BASIC_AUTH")
            if not username or not password:
                raise ValueError("Username and password are required for BASIC_AUTH")
            site_url = base_url.rstrip("/")
            client = JiraRESTClientViaUsernamePassword(
                site_url, username, password, "Basic"
            )

        elif auth_type == "BEARER_TOKEN":  # Default to token auth
            token = auth_config.get("bearerToken", "")
            if not token:
                raise ValueError("Token required for token auth type")
            preferred_site = (auth_config.get("baseUrl") or "").strip()
            if not preferred_site:
                raise ValueError("Atlassian site URL (baseUrl) is required for BEARER_TOKEN auth")
            base_url = await cls.get_jira_base_url(token, preferred_site)

            if not base_url:
                raise ValueError("Jira base_url not found in configuration")

            site_url = preferred_site
            client = JiraRESTClientViaToken(base_url, token)
        elif auth_type == "OAUTH":
            credentials_config = config.get("credentials", {}) or {}
            if not credentials_config:
                raise ValueError("Credentials configuration not found for OAuth auth type")
            access_token = credentials_config.get("access_token", "")
            if not access_token:
                raise ValueError("Access token required for OAuth auth type")
            preferred_site = (auth_config.get("baseUrl") or "").strip()
            if not preferred_site:
                oauth_config_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
                if oauth_config_id:
                    from app.edition_config import fetch_oauth_config_by_id
                    shared = await fetch_oauth_config_by_id(
                        oauth_config_id=oauth_config_id,
                        connector_type=connector_type,
                        config_service=config_service,
                        logger=logger,
                        org_id=auth_config.get("inheritedFromOrgId"),
                    )
                    if shared:
                        preferred_site = (shared.get(OAuthConfigKeys.CONFIG, {}).get("baseUrl") or "").strip()
            preferred_site = await resolve_preferred_site_with_fallback(
                preferred_site, access_token, cls.get_accessible_resources, logger, "Jira",
            )
            base_url = await cls.get_jira_base_url(access_token, preferred_site)

            if not base_url:
                raise ValueError("Jira base_url not found in configuration")

            site_url = preferred_site
            client = JiraRESTClientViaToken(base_url, access_token)
        else:
            raise ValueError(f"Invalid auth type: {auth_type}")

        if public_only:
            client.require_public_addresses()
        jira_client = cls(client)
        jira_client.site_url = (site_url or "").rstrip("/") or None
        return jira_client

    @staticmethod
    async def _get_connector_config(
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None
    ) -> dict[str, Any]:
        """Fetch connector config from etcd for Jira.

        Args:
            logger: Logger instance
            config_service: Configuration service instance
            connector_instance_id: Optional connector instance ID to get specific instance config

        Returns:
            Configuration dictionary
        """

        try:
            # Without raise_on_error a failed read comes back as None, like a missing key.
            config = await config_service.get_config(
                f"/services/connectors/{connector_instance_id}/config", raise_on_error=True
            )
        except Exception as e:
            logger.error(f"Failed to get Jira connector config: {error_text(e)}")
            raise JiraConfigUnavailableError(
                f"Failed to get Jira connector configuration for instance {connector_instance_id}"
            ) from e
        if not config:
            raise ValueError(f"Failed to get Jira connector configuration for instance {connector_instance_id}")
        return config

    # =========================================================================
    # TOOLSET-BASED CLIENT CREATION (New Architecture)
    # =========================================================================

    @classmethod
    async def build_from_toolset(
        cls,
        toolset_config: dict[str, Any],
        logger: logging.Logger,
        config_service: Optional[ConfigurationService] = None,
    ) -> "JiraClient":
        """
        Build JiraClient from toolset configuration stored in etcd.

        This is the new architecture for creating clients - toolset configs
        are stored per-user at /services/toolsets/{user_id}/{toolset_type}

        Args:
            toolset_config: Toolset configuration from etcd containing:
                - auth: { email, apiToken } for API_TOKEN (user credentials)
                - credentials: { access_token, refresh_token } for OAuth
                - isAuthenticated: bool
                - instanceId: UUID of the toolset instance
            logger: Logger instance
            config_service: Configuration service for fetching instance config

        Returns:
            JiraClient instance

        Raises:
            ValueError: If configuration is invalid or missing required fields
        """
        if not toolset_config:
            raise ValueError("Toolset configuration is required")

        credentials_config = toolset_config.get("credentials", {})
        is_authenticated = toolset_config.get("isAuthenticated", False)

        if not is_authenticated:
            raise ValueError("Toolset is not authenticated. Please complete authentication first.")

        auth_type = toolset_config.get("authType", "").upper()
        jira_instance: Optional[dict[str, Any]] = None

        try:
            if auth_type == "OAUTH":
                # OAuth authentication - use access_token from credentials
                access_token = credentials_config.get("access_token", "")
                if not access_token:
                    raise ValueError("Access token not found in OAuth credentials. Please re-authenticate.")

                user_auth = toolset_config.get("auth", {}) or {}
                preferred_site = (user_auth.get("baseUrl") or toolset_config.get("baseUrl") or "").strip()
                if not preferred_site and config_service is not None:
                    oauth_config_id = (
                        user_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
                        or toolset_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
                    )
                    if oauth_config_id:
                        shared = await fetch_toolset_oauth_config_by_id(
                            oauth_config_id=oauth_config_id,
                            toolset_type="Jira",
                            config_service=config_service,
                            logger=logger,
                        )
                        if shared:
                            preferred_site = (shared.get(OAuthConfigKeys.CONFIG, {}).get("baseUrl") or "").strip()
                preferred_site = await resolve_preferred_site_with_fallback(
                    preferred_site, access_token, cls.get_accessible_resources, logger, "Jira",
                )

                base_url = await cls.get_jira_base_url(access_token, preferred_site)
                if not base_url:
                    raise ValueError("Failed to get Jira base URL")

                client = JiraRESTClientViaToken(base_url, access_token)

            elif auth_type == "API_TOKEN":
                # API Token authentication - fetch instance config for CONFIGURE fields,
                # use toolset_config for AUTHENTICATE fields (like MariaDB pattern)
                instance_id = toolset_config.get("instanceId")
                if not instance_id:
                    raise ValueError("instanceId is required for API_TOKEN auth")

                if not config_service:
                    raise ValueError("config_service is required for API_TOKEN auth")

                # Fetch instance config to get CONFIGURE-level fields (baseUrl)
                from app.edition_config import get_toolset_by_id
                jira_instance = await get_toolset_by_id(instance_id, config_service, org_id=toolset_config.get("orgId"))
                if not jira_instance:
                    raise ValueError(f"Jira instance '{instance_id}' not found")

                # Get baseUrl from instance config (CONFIGURE field)
                instance_auth = jira_instance.get("auth", {})
                base_url = instance_auth.get("baseUrl", "").strip()

                # Get email and apiToken from user config (AUTHENTICATE fields)
                user_auth = toolset_config.get("auth", {})
                email = user_auth.get("email", "").strip()
                api_token = user_auth.get("apiToken", "").strip()

                if not base_url:
                    raise ClientConfigError(
                        "Base URL is required. Admin must configure the Atlassian instance URL.", fix=ADMIN_FIX_SITE_URL
                    )
                if not api_token:
                    if email:
                        raise ClientConfigError("Email and API token are required for API_TOKEN auth", fix=USER_FIX_CREDENTIALS)
                    raise ClientConfigError("API token is required for API_TOKEN auth", fix=USER_FIX_CREDENTIALS)

                # Normalize base URL - remove trailing slash
                base_url = base_url.rstrip("/")
                # Cloud: email + apiToken → Basic email:apiToken. DC PAT: apiToken only → Bearer.
                if email:
                    client = JiraRESTClientViaApiKey(base_url, email, api_token)
                else:
                    client = JiraRESTClientViaToken(base_url, api_token, "Bearer")

            elif auth_type == "BASIC_AUTH":
                instance_id = toolset_config.get("instanceId")
                if not instance_id:
                    raise ValueError("instanceId is required for BASIC_AUTH")
                if not config_service:
                    raise ValueError("config_service is required for BASIC_AUTH")
                from app.edition_config import get_toolset_by_id
                jira_instance = await get_toolset_by_id(instance_id, config_service, org_id=toolset_config.get("orgId"))
                if not jira_instance:
                    raise ValueError(f"Jira instance '{instance_id}' not found")
                instance_auth = jira_instance.get("auth", {})
                base_url = instance_auth.get("baseUrl", "").strip()
                user_auth = toolset_config.get("auth", {}) or {}
                username = user_auth.get("username", "").strip()
                password = user_auth.get("password", "").strip()
                if not base_url:
                    raise ClientConfigError(
                        "Base URL is required. Admin must configure the Atlassian instance URL.", fix=ADMIN_FIX_SITE_URL
                    )
                if not username or not password:
                    raise ClientConfigError("Username and password are required for BASIC_AUTH", fix=USER_FIX_CREDENTIALS)
                client = JiraRESTClientViaUsernamePassword(
                    base_url.rstrip("/"), username, password, "Basic"
                )

            else:
                raise ClientConfigError(
                    f"Unsupported auth type: {auth_type}. Supported: OAUTH, API_TOKEN, BASIC_AUTH",
                    fix=ADMIN_FIX_AUTH_TYPE,
                )

            # A personal action's address is its owner's: connect only to the public one checked.
            from app.agents.toolset_store import is_personal

            if jira_instance is not None and is_personal(jira_instance):
                client.require_public_addresses()
            logger.info(f"Created Jira client from toolset config (auth type: {auth_type})")
            return cls(client)

        except ClientConfigError:
            raise
        except Exception as e:
            logger.error(f"Failed to build Jira client from toolset: {error_text(e)}")
            raise ValueError(f"Failed to create Jira client: {str(e)}") from e
