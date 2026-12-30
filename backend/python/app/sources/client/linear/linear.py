import logging
from typing import Any, Dict, Optional, Union

from pydantic import BaseModel, Field  #type: ignore

from app.config.configuration_service import ConfigurationService
from app.sources.client.graphql.client import GraphQLClient
from app.sources.client.iclient import IClient
from app.utils.error_class import error_text


class LinearGraphQLClientViaToken(GraphQLClient):
    """Linear GraphQL client via API token."""

    def __init__(self, token: str, timeout: int = 30) -> None:
        token = token.strip() if token else ""
        if not token:
            raise ValueError("Linear API token cannot be empty")

        headers = {
            "Authorization": token,
            "Content-Type": "application/json",
        }
        super().__init__(
            endpoint="https://api.linear.app/graphql",
            headers=headers,
            timeout=timeout
        )
        self.token = token

    def get_endpoint(self) -> str:
        """Get the GraphQL endpoint."""
        return self.endpoint

    def get_auth_header(self) -> Optional[str]:
        """Get the authorization header value."""
        return self.token

    def get_token(self) -> str:
        """Get the token."""
        return self.token

    def set_token(self, token: str) -> None:
        """Set the token and update Authorization header."""
        self.token = token
        self.headers["Authorization"] = token


class LinearGraphQLClientViaOAuth(GraphQLClient):
    """Linear GraphQL client via OAuth token."""

    def __init__(self, oauth_token: str, timeout: int = 30) -> None:
        # Format token as Bearer token if not already formatted
        if oauth_token and not oauth_token.startswith("Bearer "):
            auth_header = f"Bearer {oauth_token}"
        else:
            auth_header = oauth_token

        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json",
        }
        super().__init__(
            endpoint="https://api.linear.app/graphql",
            headers=headers,
            timeout=timeout
        )
        self.oauth_token = oauth_token

    def get_endpoint(self) -> str:
        """Get the GraphQL endpoint."""
        return self.endpoint

    def get_auth_header(self) -> Optional[str]:
        """Get the authorization header value."""
        oauth_token = self.oauth_token
        if oauth_token and not oauth_token.startswith("Bearer "):
            return f"Bearer {oauth_token}"
        return oauth_token

    def get_token(self) -> str:
        """Get the OAuth token."""
        return self.oauth_token

    def set_token(self, token: str) -> None:
        """Set the OAuth token and update Authorization header."""
        self.oauth_token = token
        # Format token as Bearer token if not already formatted
        if token and not token.startswith("Bearer "):
            self.headers["Authorization"] = f"Bearer {token}"
        else:
            self.headers["Authorization"] = token

class LinearTokenConfig(BaseModel):
    """Configuration for Linear GraphQL client via API token.
    Args:
        token: Linear API token
        timeout: Request timeout in seconds
        endpoint: GraphQL endpoint (defaults to Linear's endpoint)
    """
    token: str = Field(..., description="Linear API token")
    timeout: int = Field(default=30, description="Request timeout in seconds", gt=0)
    endpoint: str = Field(default="https://api.linear.app/graphql", description="GraphQL endpoint URL")

    def create_client(self) -> LinearGraphQLClientViaToken:
        """Create a Linear GraphQL client."""
        return LinearGraphQLClientViaToken(self.token, self.timeout)


class LinearOAuthConfig(BaseModel):
    """Configuration for Linear GraphQL client via OAuth token.
    Args:
        oauth_token: OAuth access token
        timeout: Request timeout in seconds
        endpoint: GraphQL endpoint (defaults to Linear's endpoint)
    """
    oauth_token: str = Field(..., description="OAuth access token")
    timeout: int = Field(default=30, description="Request timeout in seconds", gt=0)
    endpoint: str = Field(default="https://api.linear.app/graphql", description="GraphQL endpoint URL")

    def create_client(self) -> LinearGraphQLClientViaOAuth:
        """Create a Linear GraphQL client."""
        return LinearGraphQLClientViaOAuth(self.oauth_token, self.timeout)


class LinearClient(IClient):
    """Builder class for Linear GraphQL clients with different construction methods."""

    def __init__(
        self,
        client: Union[LinearGraphQLClientViaToken, LinearGraphQLClientViaOAuth],
    ) -> None:
        """Initialize with a Linear GraphQL client object."""
        self.client = client

    def get_client(self) -> Union[LinearGraphQLClientViaToken, LinearGraphQLClientViaOAuth]:
        """Return the Linear GraphQL client object."""
        return self.client

    @classmethod
    def build_with_config(
        cls,
        config: Union[LinearTokenConfig, LinearOAuthConfig],
    ) -> "LinearClient":
        """Build LinearClient with configuration.

        Args:
            config: Linear configuration instance
        Returns:
            LinearClient instance
        """
        return cls(config.create_client())

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
    ) -> "LinearClient":
        """Build LinearClient using configuration service
        Args:
            logger: Logger instance
            config_service: Configuration service instance
        Returns:
            LinearClient instance
        """
        try:
            # Get Linear configuration from the configuration service
            config = await cls._get_connector_config(logger, config_service, connector_instance_id)

            if not config:
                raise ValueError("Failed to get Linear connector configuration")

            # Extract configuration values
            auth_config = config.get("auth", {})
            auth_type = auth_config.get("authType", "API_TOKEN")  # API_TOKEN or OAUTH
            timeout = config.get("timeout", 30)

            # Create appropriate client based on auth type
            if auth_type == "OAUTH":
                credentials_config = config.get("credentials", {})
                oauth_token = credentials_config.get("access_token", "")
                if not oauth_token:
                    raise ValueError("OAuth token required for oauth auth type")
                client = LinearGraphQLClientViaOAuth(oauth_token, timeout)

            elif auth_type == "API_TOKEN":
                token = auth_config.get("apiToken", "")
                if not token:
                    raise ValueError("Token required for token auth type")
                client = LinearGraphQLClientViaToken(token, timeout)

            return cls(client)

        except Exception as e:
            logger.error(f"Failed to build Linear client from services: {error_text(e)}")
            raise

    @staticmethod
    async def _get_connector_config(logger: logging.Logger, config_service: ConfigurationService, connector_instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch connector config from etcd for Linear."""
        try:
            config = await config_service.get_config(f"/services/connectors/{connector_instance_id}/config")
            if not config:
                raise ValueError(f"Failed to get Linear connector configuration for instance {connector_instance_id}")
            return config
        except Exception as e:
            logger.error(f"Failed to get Linear connector config: {error_text(e)}")
            raise ValueError(f"Failed to get Linear connector configuration for instance {connector_instance_id}")

