"""
Startup Service
Initializes token refresh services on application startup
Handles both connector and toolset token refresh services separately
"""

import asyncio
import logging
from typing import Any, Optional

from app.config.configuration_service import ConfigurationService
from app.connectors.core.base.token_service.token_refresher import (
    TokenRefresher,
    deployment_token_refresher,
)
from app.edition_services import (
    MCPTokenRefreshService,
    TokenRefreshService,
    ToolsetTokenRefreshService,
)
from app.harness.credentials.read_through import credentials_switch_on
from app.services.messaging.interface.producer import IMessagingProducer
from harness_core.clock import SystemClock


def _give_graph_provider(service: object, graph_provider: Any) -> None:  # noqa: ANN401
    """Hand the graph provider to a refresh service that takes one; a replacement class with only start/stop is left as is."""
    set_graph_provider = getattr(service, "set_graph_provider", None)
    if set_graph_provider is not None:
        set_graph_provider(graph_provider)


class StartupService:
    """Service for application startup tasks"""

    def __init__(self) -> None:
        self.logger = logging.getLogger(__name__)
        self._token_refresh_service: Optional[TokenRefreshService] = None
        self._toolset_token_refresh_service: Optional[ToolsetTokenRefreshService] = None
        self._mcp_token_refresh_service: Optional[MCPTokenRefreshService] = None
        self._token_refresher: TokenRefresher | None = None
        self._initialize_lock = asyncio.Lock()
        self._initialized = False

    def set_messaging_producer(self, producer: IMessagingProducer) -> None:
        """Attach the messaging producer once it starts (after initialize)."""
        if self._token_refresh_service:
            self._token_refresh_service.set_messaging_producer(producer)

    async def initialize(
        self,
        configuration_service: ConfigurationService,
        graph_provider: Any,
        oauth_config_resolver=None,
    ) -> None:
        """Initialize startup services"""
        async with self._initialize_lock:
            if self._initialized:
                self.logger.info(
                    "⏭️ Startup services already initialized, skipping duplicate initialize call"
                )
                return

            try:
                # Skip waiting for the initial refresh scan so app startup is
                # not blocked on per-connector OAuth provider round-trips.
                token_refresh_service = TokenRefreshService(
                    configuration_service, graph_provider
                )
                if oauth_config_resolver is not None:
                    token_refresh_service._oauth_config_resolver = oauth_config_resolver
                await token_refresh_service.start(wait_for_initial_refresh=False)
                self._token_refresh_service = token_refresh_service
                self.logger.info("✅ Connector token refresh service initialized")

                if credentials_switch_on():
                    # CPD-8: toolset and MCP credentials are bindings; one refresher renews them.
                    self._token_refresher = await deployment_token_refresher(configuration_service, SystemClock())
                    self._token_refresher.start()
                    self.logger.info("Binding token refresher started (CONTROL_PLANE_CREDENTIALS)")
                else:
                    toolset_token_refresh_service = ToolsetTokenRefreshService(
                        configuration_service
                    )
                    _give_graph_provider(toolset_token_refresh_service, graph_provider)
                    if oauth_config_resolver is not None:
                        toolset_token_refresh_service._oauth_config_resolver = (
                            oauth_config_resolver
                        )
                    await toolset_token_refresh_service.start(wait_for_initial_refresh=False)
                    self._toolset_token_refresh_service = toolset_token_refresh_service
                    self.logger.info("✅ Toolset token refresh service initialized")

                    # Initialize MCP server token refresh service (separate from connectors/toolsets)
                    mcp_token_refresh_service = MCPTokenRefreshService(configuration_service)
                    _give_graph_provider(mcp_token_refresh_service, graph_provider)
                    await mcp_token_refresh_service.start(wait_for_initial_refresh=False)
                    self._mcp_token_refresh_service = mcp_token_refresh_service
                    self.logger.info("✅ MCP token refresh service initialized")

                self._initialized = True
                self.logger.info("Startup services initialized successfully")

            except Exception as e:
                if self._token_refresh_service:
                    try:
                        await self._token_refresh_service.stop()
                    except Exception:
                        pass
                    self._token_refresh_service = None

                if self._toolset_token_refresh_service:
                    try:
                        await self._toolset_token_refresh_service.stop()
                    except Exception:
                        pass
                    self._toolset_token_refresh_service = None

                if self._mcp_token_refresh_service:
                    try:
                        await self._mcp_token_refresh_service.stop()
                    except Exception:
                        pass
                    self._mcp_token_refresh_service = None

                if self._token_refresher:
                    await self._token_refresher.stop()
                    self._token_refresher = None

                self._initialized = False
                self.logger.error(f"Error initializing startup services: {e}")
                raise

    async def shutdown(self) -> None:
        """Shutdown startup services"""
        async with self._initialize_lock:
            try:
                if self._token_refresh_service:
                    await self._token_refresh_service.stop()
                    self.logger.info("✅ Connector token refresh service stopped")
                    self._token_refresh_service = None

                if self._toolset_token_refresh_service:
                    await self._toolset_token_refresh_service.stop()
                    self.logger.info("✅ Toolset token refresh service stopped")
                    self._toolset_token_refresh_service = None

                if self._mcp_token_refresh_service:
                    await self._mcp_token_refresh_service.stop()
                    self.logger.info("✅ MCP token refresh service stopped")
                    self._mcp_token_refresh_service = None

                if self._token_refresher:
                    await self._token_refresher.stop()
                    self._token_refresher = None

                self._initialized = False
                self.logger.info("Startup services shutdown successfully")

            except Exception as e:
                self.logger.error(f"Error shutting down startup services: {e}")

    def get_token_refresh_service(self) -> Optional[TokenRefreshService]:
        """Get the connector token refresh service instance (legacy/production)"""
        return self._token_refresh_service

    def get_toolset_token_refresh_service(self) -> Optional[ToolsetTokenRefreshService]:
        """Get the toolset token refresh service instance"""
        return self._toolset_token_refresh_service

    def get_token_refresher(self) -> TokenRefresher | None:
        """The binding token refresher, with CONTROL_PLANE_CREDENTIALS on (CPD-8)"""
        return self._token_refresher

    def get_mcp_token_refresh_service(self) -> Optional[MCPTokenRefreshService]:
        """Get the MCP server token refresh service instance"""
        return self._mcp_token_refresh_service


# Global startup service instance
startup_service = StartupService()
