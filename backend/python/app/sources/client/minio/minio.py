import asyncio
import functools
import logging
import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import aiohttp
from aiobotocore.config import AioConfig
from aiobotocore.httpsession import AIOHTTPSession
from aiobotocore.session import AioSession

from app.config.configuration_service import ConfigurationService
from app.connectors.sources.web.address_guard import (
    GuardedResolver,
    UnsafeAddressError,
    _guard_request,
)
from app.sources.client.http.address_guard import (
    AddressNotAllowedError,
    check_url_allowed,
)
from app.sources.client.iclient import IClient
from app.sources.client.s3.s3 import create_aio_session
from app.utils.url_fetcher import private_addresses_blocked


class _GuardedAIOHTTPSession(AIOHTTPSession):
    """aiobotocore's aiohttp session with the address guard's request check. aiohttp connects to
    an IP literal without asking the resolver and follows redirects itself, so every request and
    redirect hop is checked here as well."""

    def __init__(self, *args: object, allow_private: bool, operator_hosts: bool, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._middleware = functools.partial(
            _check_proxied_hop,
            public_only=not operator_hosts,
            guard=functools.partial(_guard_request, allow_private=allow_private, operator_hosts=operator_hosts),
        )

    async def _get_session(self, proxy_url: Optional[str]) -> aiohttp.ClientSession:
        # As AIOHTTPSession._get_session (aiobotocore 3.10), plus the middleware. trust_env stays off.
        if not (session := self._sessions.get(proxy_url)):
            async with self._sessions_lock:
                if not (session := self._sessions.get(proxy_url)):
                    connector = await self._create_connector(proxy_url)
                    self._sessions[proxy_url] = session = await self._exit_stack.enter_async_context(
                        aiohttp.ClientSession(
                            connector=connector,
                            timeout=self._timeout,
                            skip_auto_headers={"CONTENT-TYPE"},
                            auto_decompress=False,
                            middlewares=(self._middleware,),
                        ),
                    )
        return session


async def _check_proxied_hop(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType, *, public_only: bool,
    guard: aiohttp.ClientMiddlewareType,
) -> aiohttp.ClientResponse:
    """A request sent through HTTP(S)_PROXY names its host to the proxy, so the session's resolver
    never sees it: check that host here, by the endpoint's own rule, on every hop, redirects included.

    shortcut: the proxy looks the name up again (not pinned), as ``check_url_allowed`` says.
    """
    if request.proxy is not None:
        try:
            await asyncio.to_thread(check_url_allowed, str(request.url), allow_private=False if public_only else None)
        except AddressNotAllowedError as e:
            raise UnsafeAddressError(str(e)) from e
    return await guard(request, handler)


def resolve_endpoint_url(endpoint_url: str, *, use_ssl: bool = True, field: str = "endpoint URL") -> str:
    """The URL to connect to (or, for the Console, to link to), or a ValueError written for the admin.

    An address typed without ``http://`` or ``https://`` takes its scheme from the
    Use SSL/TLS setting; botocore refuses it otherwise. A scheme the admin typed wins.
    """
    url = (endpoint_url or "").strip().rstrip("/")
    if not url:
        raise ValueError(f"{field[0].upper()}{field[1:]} is required for MinIO")
    # Checked first, and the URL is never repeated in a message: it may hold a password.
    # Without a scheme, "admin:s3cret@host" would otherwise read as the scheme "admin:".
    if "@" in url.split("://", 1)[-1].split("/", 1)[0]:
        raise ValueError(
            f"The MinIO {field} must not contain a user name or password. "
            "Enter the access key and secret key in their own fields."
        )
    if "://" not in url:
        # "javascript:x" names a scheme; "minio.local:9000" names a port.
        typed_scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", url)
        if typed_scheme:
            raise ValueError(
                f"The MinIO {field} must start with http:// or https://, not {typed_scheme.group(0)}."
            )
        url = f"{'https' if use_ssl else 'http'}://{url}"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"The MinIO {field} must start with http:// or https://, not {parsed.scheme}://.")
    try:
        _ = parsed.port
    except ValueError as e:
        raise ValueError(f"The MinIO {field} has an invalid port.") from e
    if not parsed.hostname or any(c.isspace() for c in parsed.netloc):
        raise ValueError(f"The MinIO {field} has no valid host name.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"The MinIO {field} must not contain a query string or fragment.")
    return url


async def check_endpoint_address(endpoint_url: str, *, public_only: bool = False) -> None:
    """Refuse an endpoint this deployment must not call, with the reason, before any client is built.

    The rule every connector's server follows (``check_url_allowed``): never loopback,
    link-local or cloud metadata, private addresses only while PIPESHUB_BLOCK_PRIVATE_ADDRESSES
    is off. ``public_only`` (a personal connector) refuses every non-public address whatever
    the deployment setting. Connections are pinned separately, through ``GuardedResolver``.

    Raises:
        ValueError: the address may not be used; the message is written for the admin.
    """
    try:
        if public_only:
            await asyncio.to_thread(check_url_allowed, endpoint_url, allow_private=False)
        else:
            await asyncio.to_thread(check_url_allowed, endpoint_url)
    except AddressNotAllowedError as e:
        raise ValueError(str(e)) from e


class MinIORESTClientViaAccessKey:
    """MinIO REST client via Access Key and Secret Key using aiobotocore.

    MinIO is S3-compatible, so we use aiobotocore with a custom endpoint_url.

    Args:
        access_key_id: The MinIO access key ID
        secret_access_key: The MinIO secret access key
        endpoint_url: The MinIO server endpoint (e.g., http://localhost:9000)
        bucket_name: The bucket name (optional, can be set per operation)
        use_ssl: Whether to use SSL/TLS (default: True)
        verify_ssl: Whether to verify SSL certificates (default: True)
        region_name: Region name (default: us-east-1, required by boto3 but not used by MinIO)
    """

    def __init__(
        self,
        access_key_id: str,
        secret_access_key: str,
        endpoint_url: str,
        bucket_name: Optional[str] = None,
        use_ssl: bool = True,
        verify_ssl: bool = True,
        region_name: str = "us-east-1",
        *,
        public_only: bool = True,
    ) -> None:
        # Strict by default: a client for a team connector is built with
        # public_only_for_scope(scope) (app.connectors.core.address_policy).
        self.public_only = public_only
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.endpoint_url = endpoint_url
        self.bucket_name = bucket_name
        self.use_ssl = use_ssl
        self.verify_ssl = verify_ssl
        self.region_name = region_name
        self.session = None

    def create_session(self) -> AioSession:
        """Create an aiobotocore session using access key and secret key"""
        self.session = create_aio_session(
            self.access_key_id, self.secret_access_key, self.region_name
        )
        return self.session

    def get_session(self) -> AioSession:
        """Get the aiobotocore session"""
        if self.session is None:
            self.session = self.create_session()
        return self.session

    async def get_s3_client(self) -> object:
        """Get an S3 client context manager from the aiobotocore session with MinIO endpoint.

        Note: SSL usage is determined by the URL scheme (http:// vs https://) in endpoint_url.
        The verify parameter controls SSL certificate verification.
        """
        session = self.get_session()
        # A literal address never reaches the resolver, so the URL is checked here; the resolver
        # checks every name it looks up and the connection goes to that answer.
        await asyncio.to_thread(check_url_allowed, self.endpoint_url, allow_private=False if self.public_only else None)
        return session.create_client(
            's3',
            endpoint_url=self.endpoint_url,
            verify=self.verify_ssl,
            config=self.client_config(),
        )

    def client_config(self) -> AioConfig:
        """The aiobotocore config every S3 client of this connection is built with: the resolver
        checks every name it looks up and the connection goes to that answer, and the session
        checks every request and redirect hop, IP literals included."""
        allow_private = not self.public_only and not private_addresses_blocked()
        # A personal connector ignores HTTP(S)_PROXY: behind a proxy the resolver would see only
        # the proxy, and the proxy would resolve the typed host. An empty dict is "no proxies";
        # None would make botocore read them from the environment.
        proxies = {} if self.public_only else None
        return AioConfig(
            connector_args={
                "resolver": GuardedResolver(allow_private=allow_private, allowed_hosts=not self.public_only)
            },
            proxies=proxies,
            http_session_cls=functools.partial(
                _GuardedAIOHTTPSession, allow_private=allow_private, operator_hosts=not self.public_only
            ),
        )

    def get_bucket_name(self) -> Optional[str]:
        """Get the configured bucket name"""
        return self.bucket_name

    def set_bucket_name(self, bucket_name: str) -> None:
        """Set the bucket name for operations"""
        self.bucket_name = bucket_name

    def get_region_name(self) -> str:
        """Get the configured region name"""
        return self.region_name

    def get_endpoint_url(self) -> str:
        """Get the MinIO endpoint URL"""
        return self.endpoint_url

    def get_credentials(self) -> Dict[str, Any]:
        """Get credentials and connection settings"""
        return {
            'aws_access_key_id': self.access_key_id,
            'aws_secret_access_key': self.secret_access_key,
            'region_name': self.region_name,
            'endpoint_url': self.endpoint_url,
            'use_ssl': self.use_ssl,
            'verify_ssl': self.verify_ssl
        }


@dataclass
class MinIOAccessKeyConfig:
    """Configuration for MinIO REST client via Access Key and Secret Key using aiobotocore

    Args:
        access_key_id: The MinIO access key ID
        secret_access_key: The MinIO secret access key
        endpoint_url: The MinIO server endpoint (e.g., http://localhost:9000)
        bucket_name: The bucket name (optional)
        use_ssl: Whether to use SSL/TLS (default: True)
        verify_ssl: Whether to verify SSL certificates (default: True)
        region_name: Region name (default: us-east-1)
    """
    access_key_id: str
    secret_access_key: str
    endpoint_url: str
    bucket_name: Optional[str] = None
    use_ssl: bool = True
    verify_ssl: bool = True
    region_name: str = "us-east-1"

    def create_client(self, *, public_only: bool = True) -> MinIORESTClientViaAccessKey:
        return MinIORESTClientViaAccessKey(
            self.access_key_id,
            self.secret_access_key,
            self.endpoint_url,
            self.bucket_name,
            self.use_ssl,
            self.verify_ssl,
            self.region_name,
            public_only=public_only,
        )

    def to_dict(self) -> dict:
        """Convert the configuration to a dictionary"""
        return asdict(self)


class MinIOClient(IClient):
    """Builder class for MinIO clients with different construction methods using aiobotocore"""

    def __init__(self, client: MinIORESTClientViaAccessKey) -> None:
        """Initialize with a MinIO client object"""
        self.client = client

    def get_client(self) -> MinIORESTClientViaAccessKey:
        """Return the MinIO client object"""
        return self.client

    async def get_s3_client(self) -> object:
        """Return the aiobotocore S3 client context manager"""
        return await self.client.get_s3_client()

    def get_session(self) -> AioSession:
        """Get the aiobotocore session"""
        return self.client.get_session()

    def client_config(self) -> AioConfig:
        """The aiobotocore config for an S3 client of this connection"""
        return self.client.client_config()

    def get_bucket_name(self) -> Optional[str]:
        """Get the configured bucket name"""
        return self.client.get_bucket_name()

    def set_bucket_name(self, bucket_name: str) -> None:
        """Set the bucket name for operations"""
        self.client.set_bucket_name(bucket_name)

    def get_credentials(self) -> Dict[str, Any]:
        """Get credentials and connection settings"""
        return self.client.get_credentials()

    def get_region_name(self) -> str:
        """Get the configured region name"""
        return self.client.get_region_name()

    def get_endpoint_url(self) -> str:
        """Get the MinIO endpoint URL"""
        return self.client.get_endpoint_url()

    @classmethod
    def build_with_config(cls, config: MinIOAccessKeyConfig, *, public_only: bool = True) -> "MinIOClient":
        """Build MinIOClient with configuration

        Args:
            config: MinIOAccessKeyConfig instance
            public_only: Send requests to public addresses only (strict by default)
        Returns:
            MinIOClient instance
        """
        return cls(config.create_client(public_only=public_only))

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
        *,
        public_only: bool = True,
    ) -> "MinIOClient":
        """Build MinIOClient using configuration service

        Args:
            logger: Logger instance
            config_service: Configuration service instance
            connector_instance_id: Connector instance ID
            public_only: Send requests to public addresses only. Strict by default; a team
                connector passes ``public_only_for_scope(scope)``
                (see ``app.connectors.core.address_policy``)
        Returns:
            MinIOClient instance
        """
        try:
            # Get MinIO configuration from the configuration service
            config = await cls._get_connector_config(logger, config_service, connector_instance_id)

            if not config:
                raise ValueError("Failed to get MinIO connector configuration")

            auth_config = config.get("auth", {})

            # Extract configuration values
            access_key_id = auth_config.get("accessKey", "")
            secret_access_key = auth_config.get("secretKey", "")
            endpoint_url = auth_config.get("endpointUrl", "")
            bucket_name = auth_config.get("bucket")
            use_ssl = auth_config.get("useSsl", True)
            verify_ssl = auth_config.get("verifySsl", True)
            region_name = auth_config.get("region", "us-east-1")

            if not access_key_id or not secret_access_key:
                raise ValueError("Access key ID and secret access key are required for MinIO authentication")

            # Checked here, on the value the client uses: every data source is built by this method.
            endpoint = resolve_endpoint_url(endpoint_url, use_ssl=use_ssl)
            await check_endpoint_address(endpoint, public_only=public_only)
            client = MinIORESTClientViaAccessKey(
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                endpoint_url=endpoint,
                bucket_name=bucket_name,
                use_ssl=use_ssl,
                verify_ssl=verify_ssl,
                region_name=region_name,
                public_only=public_only,
            )

            return cls(client)

        except Exception as e:
            logger.error(f"Failed to build MinIO client from services: {str(e)}")
            raise

    @staticmethod
    async def _get_connector_config(
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Fetch connector config from etcd for MinIO."""
        try:
            config = await config_service.get_config(f"/services/connectors/{connector_instance_id}/config")
            if not config:
                raise ValueError(f"Failed to get MinIO connector configuration for instance {connector_instance_id}")
            return config
        except Exception as e:
            logger.error(f"Failed to get MinIO connector config: {e}")
            raise ValueError(f"Failed to get MinIO connector configuration for instance {connector_instance_id}")
