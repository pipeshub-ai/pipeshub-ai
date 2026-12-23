import base64
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Union

from app.sources.client.http.http_request import HTTPRequest

try:
    from dropbox import Dropbox, DropboxTeam  # type: ignore
    from dropbox.stone_base import Union as StoneUnion  # type: ignore
except ImportError:
    raise ImportError("dropbox is not installed. Please install it with `pip install dropbox`")

from app.config.configuration_service import ConfigurationService
from app.sources.client.dropbox.endpoint import session_for_base_url
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.iclient import IClient
from app.utils.error_class import error_text


def to_plain(value: Any) -> Any:  # noqa: ANN401 - any SDK value
    """A Dropbox SDK value as plain JSON data.

    The SDK returns Stone structs and unions (``FileMetadata``, ``ListFolderResult``), which ``json`` cannot
    write: every tool answer built from one failed. Structs become objects of their set fields; unions become
    ``{".tag": tag}`` with their value; datetimes become ISO strings. A raw HTTP response (``files/download``
    returns one with the metadata) carries nothing to show and is dropped.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return None
    if isinstance(value, (list, tuple)):
        return [to_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, StoneUnion):
        out: dict[str, Any] = {".tag": value._tag}
        if value._value is not None:
            out[value._tag] = to_plain(value._value)
        return out
    fields = getattr(type(value), "_all_field_names_", None)
    if fields is not None:
        out = {}
        kind = type(value).__name__
        if kind in ("FileMetadata", "FolderMetadata", "DeletedMetadata"):
            out[".tag"] = kind[: -len("Metadata")].lower()
        for name in sorted(fields):
            field_value = getattr(value, name, None)
            if field_value is not None and type(field_value).__name__ != "NotSet":
                out[name] = to_plain(field_value)
        return out
    if type(value).__name__ == "Response" and hasattr(value, "status_code"):
        return None
    return str(value)


@dataclass
class DropboxResponse:
    """Standardized Dropbox API response wrapper."""
    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"success": self.success, "data": to_plain(self.data), "error": self.error, "message": self.message}

    def to_json(self) -> str:
        return json.dumps(self.to_dict())


class DropboxRESTClientViaToken:
    """Dropbox client via short/long‑lived OAuth2 access token."""
    def __init__(
        self,
        access_token: str,
        refresh_token: Optional[str] = None,
        app_key: Optional[str] = None,
        app_secret: Optional[str] = None,
        timeout: Optional[float] = None,
        is_team: bool = False
    ) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.app_key = app_key
        self.app_secret = app_secret
        self.timeout = timeout
        self.is_team = is_team
        self.dropbox_client = None

    def create_client(self) -> Dropbox: # type: ignore[valid-type]
        # `timeout` is supported by SDK constructor
        # A test stack's simulator, when DROPBOX_API_BASE_URL names one; the SDK's own session otherwise.
        session = session_for_base_url()
        extra = {"session": session} if session is not None else {}
        if self.is_team:
            self.dropbox_client = DropboxTeam(
                oauth2_access_token=self.access_token,
                timeout=self.timeout,
                oauth2_refresh_token=self.refresh_token,
                app_key=self.app_key,
                app_secret=self.app_secret,
                **extra,
            ) # type: ignore[valid-type]
        else:
            self.dropbox_client = Dropbox(
                oauth2_access_token=self.access_token,
                timeout=self.timeout,
                oauth2_refresh_token=self.refresh_token,
                app_key=self.app_key,
                app_secret=self.app_secret,
                **extra,
            ) # type: ignore[valid-type]
        return self.dropbox_client

    def get_dropbox_client(self) -> Dropbox: # type: ignore[valid-type]
        if self.dropbox_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.dropbox_client

class DropboxRESTClientWithAppKeySecret:
    """
    Dropbox client via refresh token + app key/secret (recommended for servers).

    Args:
        app_key: Dropbox app key
        app_secret: Dropbox app secret
        timeout: Optional request timeout (seconds)
    """
    def __init__(
        self,
        app_key: str,
        app_secret: str,
        token: str,
        timeout: Optional[float] = None,
        is_team: bool = False,
    ) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.timeout = timeout
        self.is_team = is_team
        self.token = token
        self.dropbox_client = None

    def create_client(self) -> Dropbox:# type: ignore[valid-type]
        if self.is_team:
                self.dropbox_client = DropboxTeam(
                oauth2_access_token=self.token,
                app_key=self.app_key,
                app_secret=self.app_secret,
                timeout=self.timeout,
            )
        else:
                self.dropbox_client = Dropbox(oauth2_access_token=self.token,
                                        app_key=self.app_key,
                                        app_secret=self.app_secret,
                                        timeout=self.timeout)
        return self.dropbox_client

    def get_dropbox_client(self) -> Dropbox: # type: ignore[valid-type]
        if self.dropbox_client is None:
            raise RuntimeError("Client not initialized. Call create_client() first.")
        return self.dropbox_client

@dataclass
class DropboxTokenConfig:
    """
    Configuration for Dropbox client via access token.

    Args:
        access_token: OAuth2 access token (user or app-scoped)
        timeout: Optional request timeout in seconds
        base_url: Present for API parity with Slack config; ignored by Dropbox SDK
        ssl: Unused; kept for interface parity
    """
    token: str
    refresh_token: Optional[str] = None
    app_key: Optional[str] = None
    app_secret: Optional[str] = None
    timeout: Optional[float] = None
    base_url: str = "https://api.dropboxapi.com"   # not used by SDK, for parity only
    ssl: bool = True

    async def create_client(self, is_team: bool = False) -> DropboxRESTClientViaToken:
        """Create a Dropbox client."""
        return DropboxRESTClientViaToken(
            self.token,
            self.refresh_token,
            app_key=self.app_key,
            app_secret=self.app_secret,
            timeout=self.timeout,
            is_team=is_team
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DropboxAppKeySecretConfig:
    """
    Configuration for Dropbox client via refresh token + app key/secret.

    Args:
        app_key: Dropbox app key
        app_secret: Dropbox app secret
        timeout: Optional request timeout in seconds
        base_url: Present for parity; ignored by Dropbox SDK
        ssl: Unused; kept for interface parity
    """
    app_key: str
    app_secret: str
    timeout: Optional[float] = None
    base_url: str = "https://api.dropboxapi.com"   # not used by SDK
    ssl: bool = True

    async def create_client(self, is_team: bool = False) -> DropboxRESTClientWithAppKeySecret:
        """Create a Dropbox client."""
        token = await self._fetch_token()
        return DropboxRESTClientWithAppKeySecret(
            app_key=self.app_key,
            app_secret=self.app_secret,
            token=token,
            timeout=self.timeout,
            is_team=is_team,
        )

    async def _fetch_token(self) -> str:
        """Fetch a token."""
        credentials = base64.b64encode(f"{self.app_key}:{self.app_secret}".encode()).decode()
        request = HTTPRequest(
            method="POST",
            url="https://api.dropboxapi.com/oauth2/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {credentials}"
            },
            body={"grant_type": "client_credentials"},
        )
        http_client = HTTPClient(token="")
        response = await http_client.execute(request)
        return response.json()["access_token"]

    def to_dict(self) -> dict:
        return asdict(self)

class DropboxClient(IClient):
    """
    Builder class for Dropbox clients with multiple construction methods.

    Mirrors your SlackClient shape so it can be swapped in existing wiring.
    """

    def __init__(
        self,
        client: Union[DropboxRESTClientViaToken, DropboxRESTClientWithAppKeySecret],
        ) -> None:
        self.client = client

    def get_client(self) -> Union[DropboxRESTClientViaToken, DropboxRESTClientWithAppKeySecret]:
        """Return the underlying auth-holder client object (call `.create_client()` to get SDK)."""
        return self.client

    @classmethod
    async def build_with_config(
        cls,
        config: Union[DropboxTokenConfig, DropboxAppKeySecretConfig],
        is_team: bool = False,
    ) -> "DropboxClient":
        """Build DropboxClient using one of the config dataclasses."""
        client = await config.create_client(is_team=is_team)
        return cls(client=client)

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
    ) -> "DropboxClient":
        """
        Build DropboxClient using configuration service
        Args:
            logger: Logger instance
            config_service: Configuration service instance
        Returns:
            DropboxClient instance
        """
        try:
            # Get Dropbox configuration from the configuration service
            config = await cls._get_connector_config(logger, config_service, connector_instance_id)

            if not config:
                raise ValueError("Failed to get Dropbox connector configuration")

            # Extract configuration values
            auth_config = config.get("auth", {})
            auth_type = auth_config.get("authType", "APP_KEY_SECRET")  # APP_KEY_SECRET or OAUTH

            # Create appropriate client based on auth type
            if auth_type == "APP_KEY_SECRET":
                app_key = auth_config.get("appKey", "")
                app_secret = auth_config.get("appSecret", "")
                timeout = auth_config.get("timeout", None)
                is_team = auth_config.get("isTeam", False)
                if not app_key or not app_secret:
                    raise ValueError("App key and app secret required for app_key_secret auth type")

                app_config = DropboxAppKeySecretConfig(
                    app_key=app_key,
                    app_secret=app_secret,
                    timeout=timeout
                )
                client = await app_config.create_client(is_team=is_team)

            elif auth_type == "OAUTH":
                credentials_config = auth_config.get("credentials", {})
                is_team = credentials_config.get("isTeam", False)
                access_token = credentials_config.get("accessToken", "")
                if not access_token:
                    raise ValueError("Access token required for oauth auth type")
                client = await DropboxTokenConfig(token=access_token).create_client(is_team=is_team)

            else:
                raise ValueError(f"Unsupported auth type: {auth_type}")

            return cls(client)

        except Exception as e:
            logger.error(f"Failed to build Dropbox client from services: {error_text(e)}")
            raise

    @classmethod
    async def build_from_toolset(
        cls,
        toolset_config: Dict[str, Any],
        logger: logging.Logger,
    ) -> "DropboxClient":
        """
        Build DropboxClient using toolset configuration from etcd.

        NEW ARCHITECTURE: This method uses toolset configs directly instead of
        connector instance configs. Toolset configs are stored per-user at:
        /services/toolsets/{user_id}/{toolset_type}

        Args:
            toolset_config: Toolset configuration dictionary from etcd
            logger: Logger instance

        Returns:
            DropboxClient instance
        """
        try:
            if not toolset_config:
                raise ValueError("Toolset config is required for Dropbox client")

            # Extract auth configuration from toolset config
            auth_config = toolset_config.get("auth", {}) or {}
            auth_type = auth_config.get("type", "APP_KEY_SECRET")

            # Create appropriate client based on auth type
            if auth_type == "APP_KEY_SECRET":
                app_key = auth_config.get("appKey", "")
                app_secret = auth_config.get("appSecret", "")
                timeout = auth_config.get("timeout", None)
                is_team = auth_config.get("isTeam", False)
                if not app_key or not app_secret:
                    raise ValueError("App key and app secret required for app_key_secret auth type")

                app_config = DropboxAppKeySecretConfig(
                    app_key=app_key,
                    app_secret=app_secret,
                    timeout=timeout
                )
                client = await app_config.create_client(is_team=is_team)

            elif auth_type == "OAUTH":
                is_team = auth_config.get("isTeam", False)
                access_token = auth_config.get("accessToken") or auth_config.get("access_token", "")
                if not access_token:
                    raise ValueError("Access token required for OAuth auth type")
                client = await DropboxTokenConfig(token=access_token).create_client(is_team=is_team)

            else:
                raise ValueError(f"Unsupported auth type: {auth_type}")

            logger.info(f"Built Dropbox client from toolset config with auth type: {auth_type}")
            return cls(client)

        except Exception as e:
            logger.error(f"Failed to build Dropbox client from toolset config: {error_text(e)}")
            raise

    @staticmethod
    async def _get_connector_config(logger: logging.Logger, config_service: ConfigurationService, connector_instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch connector config from etcd for Dropbox."""
        try:
            config = await config_service.get_config(f"/services/connectors/{connector_instance_id}/config")
            if not config:
                raise ValueError(f"Failed to get Dropbox connector configuration for instance {connector_instance_id}")
            return config
        except Exception as e:
            logger.error(f"Failed to get Dropbox connector config: {error_text(e)}")
            raise ValueError(f"Failed to get Dropbox connector configuration for instance {connector_instance_id}")
