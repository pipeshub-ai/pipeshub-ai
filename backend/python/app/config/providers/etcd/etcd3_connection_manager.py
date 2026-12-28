import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import List, Optional

import etcd3

from app.utils.error_class import error_text
from app.utils.logger import create_logger

logger = create_logger("etcd")

_CONNECT_POLL_S = 0.01
# gRPC gives channels to one address the same connection, with its reconnect back-off (up to 2 minutes). A client made
# because the last one got no answer needs a connection of its own, or it hangs and waits as that one did.
_CHANNEL_OPTIONS = (("grpc.use_local_subchannel_pool", 1),)


@dataclass
class ConnectionConfig:
    """Configuration for ETCD connection."""

    hosts: List[str]
    port: int = 2379
    timeout: float = 5.0
    ca_cert: Optional[str] = None
    cert_key: Optional[str] = None
    cert_cert: Optional[str] = None
    username: str | None = None
    password: str | None = field(default=None, repr=False)

    @property
    def auth_enabled(self) -> bool:
        return bool(self.username and self.password)


@asynccontextmanager
async def held(lock: threading.Lock) -> AsyncIterator[None]:
    """``lock``, for tasks of any event loop: an asyncio.Lock shared by two loops raises in one and never wakes the other.
    Polled, so a cancelled waiter holds nothing and no loop blocks; connecting is rare."""
    while not lock.acquire(blocking=False):  # noqa: ASYNC110 - an asyncio.Event belongs to one loop too
        await asyncio.sleep(_CONNECT_POLL_S)
    try:
        yield
    finally:
        lock.release()


class ConnectionState:
    """Enum-like class for connection states."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"


class Etcd3ConnectionManager:
    """
    Manages ETCD3 client connections with automatic reconnection and health checks.

    Attributes:
        config: Connection configuration
        client: ETCD3 client instance
        state: Current connection state
        retry_policy: Policy for connection retries
    """

    def __init__(self, config: ConnectionConfig) -> None:
        """
        Initialize the connection manager.

        Args:
            config: Connection configuration
        """
        logger.debug("Initializing ETCD3 Connection Manager")
        logger.debug("Connection config:")
        logger.debug("   - Hosts: %s", config.hosts)
        logger.debug("   - Port: %s", config.port)
        logger.debug("   - Timeout: %s", config.timeout)
        logger.debug("   - SSL enabled: %s", bool(config.ca_cert or config.cert_key))
        logger.debug("   - Auth enabled: %s", config.auth_enabled)
        if bool(config.username) != bool(config.password):
            logger.warning(
                "Only one of ETCD_USERNAME and ETCD_PASSWORD is set, so etcd will be "
                "reached without logging in. Set both to use etcd authentication, "
                "or neither to connect without it."
            )

        self.config = config
        self.client: Optional[etcd3.client] = None
        self.state = ConnectionState.DISCONNECTED
        logger.debug("Initial state: %s", self.state)

        self._health_check_task: Optional[asyncio.Task] = None
        # connect() skips a second caller while one is connecting, which would
        # hand that caller no client, or the closed one during a reconnect.
        # A thread lock, not an asyncio one: ConfigurationService's watch thread
        # runs its own event loop on this manager (QA6-F10: every Python service
        # hung at startup on KV_STORE_TYPE=etcd).
        self._connect_lock = threading.Lock()
        self._failed_connects = 0
        logger.debug("Connection manager initialized")

    async def connect(self) -> None:
        """Establish connection to ETCD cluster."""
        logger.debug("Attempting to connect to ETCD")
        logger.debug("Current state: %s", self.state)

        if self.state == ConnectionState.CONNECTING:
            logger.debug("Already attempting to connect, skipping")
            return

        # While etcd is down every store call comes through here: only the first attempt is worth a line.
        level = logging.DEBUG if self.state == ConnectionState.FAILED else logging.INFO
        self.state = ConnectionState.CONNECTING
        logger.log(
            level,
            "Connecting to ETCD cluster at %s:%s",
            self.config.hosts[0],
            self.config.port,
        )

        try:
            logger.debug("Creating client in separate thread")
            self.client = await asyncio.to_thread(self._create_client)
            self.state = ConnectionState.CONNECTED
            logger.info("Successfully connected to ETCD cluster")
            logger.debug("Client details: %s", self.client)

        except Exception as e:
            raise ConnectionError(f"Failed to connect to ETCD: {e}") from e
        finally:
            # Not only on an error: a caller's deadline can cancel the attempt, and left at CONNECTING no later call would connect.
            if self.state == ConnectionState.CONNECTING:
                self.state = ConnectionState.FAILED
                self._failed_connects += 1

    def _create_client(self) -> etcd3.client:
        """Create new ETCD client instance."""
        logger.debug("Creating new ETCD client")
        logger.debug("Client configuration:")
        logger.debug("   - Host: %s", self.config.hosts[0])
        logger.debug("   - Port: %s", self.config.port)
        logger.debug("   - Timeout: %s", self.config.timeout)

        client_kwargs = {
            "host": self.config.hosts[0],
            "port": self.config.port,
            "timeout": self.config.timeout,
            "grpc_options": _CHANNEL_OPTIONS,
        }

        if any([self.config.ca_cert, self.config.cert_key, self.config.cert_cert]):
            client_kwargs.update(
                {
                    "ca_cert": self.config.ca_cert,
                    "cert_key": self.config.cert_key,
                    "cert_cert": self.config.cert_cert,
                }
            )

        if self.config.auth_enabled:
            client_kwargs["user"] = self.config.username
            client_kwargs["password"] = self.config.password

        # Create client synchronously since etcd3 doesn't support async
        client = etcd3.client(**client_kwargs)

        logger.debug("Testing connection with status check")
        status = client.status()
        logger.debug("ETCD cluster status: %s", status)

        logger.debug("ETCD client created successfully")
        return client

    async def reconnect(self) -> None:
        """Attempt to reconnect to ETCD cluster."""
        logger.debug("Initiating reconnection to ETCD")
        logger.debug("Current state: %s", self.state)
        async with held(self._connect_lock):
            await self._reconnect()

    async def _reconnect(self) -> None:
        self.state = ConnectionState.DISCONNECTED
        if self.client:
            try:
                logger.debug("Closing existing client")
                self.client.close()
                logger.debug("Existing client closed")
            except Exception as e:
                logger.warning("Error closing ETCD client: %s", error_text(e))
                logger.debug("Close error details:")
                logger.debug("   - Error type: %s", type(e).__name__)
                logger.debug("   - Error message: %s", error_text(e))

        logger.debug("Initiating new connection")
        await self.connect()
        logger.debug("New connection state: %s", self.state)

    def _usable(self) -> bool:
        """Connected, and etcd3 would send a call. Once the server leaves one call unanswered, etcd3 refuses its node
        for 300 s so that another node is tried. There is no other here, so such a client is replaced instead."""
        return self.state == ConnectionState.CONNECTED and not self.client.endpoint_in_use.is_failed()

    async def get_client(self) -> etcd3.client:
        """
        Get the current ETCD client, connecting if necessary.

        Returns:
            etcd3.client: Connected ETCD client

        Raises:
            ConnectionError: If no connection is available
        """
        logger.debug("Getting ETCD client")
        logger.debug("Current state: %s", self.state)

        if not self._usable():
            failed_before = self._failed_connects
            async with held(self._connect_lock):
                if not self._usable():
                    if self._failed_connects != failed_before:
                        # One answer for every call that waited, not one attempt (up to ``timeout``) after the other.
                        raise ConnectionError("Failed to connect to ETCD: the attempt this call waited for failed")
                    logger.debug("Client not connected, initiating connection")
                    replaced = self.client
                    await self.connect()
                    if replaced is not None:
                        # Its calls in flight end by themselves, each within ``timeout``; its watch stream may never.
                        close = threading.Timer(2 * self.config.timeout, replaced.close)
                        close.daemon = True
                        close.start()

        if not self.client:
            raise ConnectionError("No ETCD client available")

        logger.debug("Returning active ETCD client")
        return self.client

    async def close(self) -> None:
        """Clean up resources and close connection."""
        logger.debug("Closing ETCD connection")
        logger.debug("Current state: %s", self.state)

        if self.client:
            try:
                logger.debug("Closing client connection")
                self.client.close()
                logger.debug("Client connection closed")
            except Exception as e:
                logger.error("Error during client close: %s", error_text(e))
                logger.debug("Close error details:")
                logger.debug("   - Error type: %s", type(e).__name__)
                logger.debug("   - Error message: %s", error_text(e))

        self.client = None
        self.state = ConnectionState.DISCONNECTED
        logger.debug("Final state: %s", self.state)
