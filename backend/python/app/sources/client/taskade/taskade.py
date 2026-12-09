"""Taskade client: a personal access token sent as a Bearer token to the Taskade REST API v1."""

import logging
from dataclasses import dataclass
from typing import Any, Optional

from app.config.configuration_service import ConfigurationService
from app.sources.client.http.http_client import HTTPClient
from app.sources.client.iclient import IClient
from app.sources.client.resilience import ResiliencePolicy

TASKADE_API_BASE_URL = "https://www.taskade.com/api/v1"


class TaskadeRESTClient(HTTPClient):
    """HTTP client for the Taskade REST API v1, authenticated with a personal access token."""

    def __init__(
        self,
        token: str,
        timeout: float = 30.0,
        resilience: Optional[ResiliencePolicy] = None,
    ) -> None:
        super().__init__(token, "Bearer", timeout=timeout, resilience=resilience)
        self.headers["Accept"] = "application/json"

    def get_base_url(self) -> str:
        return TASKADE_API_BASE_URL


@dataclass
class TaskadeTokenConfig:
    """A Taskade personal access token (``tskdp_...``), created in Taskade under Settings > API."""

    token: str
    timeout: float = 30.0

    def create_client(self, resilience: Optional[ResiliencePolicy] = None) -> TaskadeRESTClient:
        return TaskadeRESTClient(self.token, timeout=self.timeout, resilience=resilience)


class TaskadeClient(IClient):
    """Builds the Taskade REST client from a token or from a connector instance's saved config."""

    def __init__(self, client: TaskadeRESTClient) -> None:
        self.client = client

    def get_client(self) -> TaskadeRESTClient:
        return self.client

    @classmethod
    def build_with_config(
        cls, config: TaskadeTokenConfig, resilience: Optional[ResiliencePolicy] = None
    ) -> "TaskadeClient":
        return cls(config.create_client(resilience))

    @classmethod
    async def build_from_services(
        cls,
        logger: logging.Logger,
        config_service: ConfigurationService,
        connector_instance_id: Optional[str] = None,
        resilience: Optional[ResiliencePolicy] = None,
    ) -> "TaskadeClient":
        """Read ``auth.apiToken`` from ``/services/connectors/{connector_instance_id}/config``.

        Raises ``ValueError`` with a reason the user can act on when the token is not set."""
        config: dict[str, Any] = await config_service.get_config(
            f"/services/connectors/{connector_instance_id}/config", raise_on_error=True
        ) or {}
        auth_config = config.get("auth") or {}
        auth_type = auth_config.get("authType") or "API_TOKEN"
        if auth_type != "API_TOKEN":
            raise ValueError(f"Taskade supports only a personal access token, not {auth_type}")
        token = str(auth_config.get("apiToken") or "").strip()
        if not token:
            raise ValueError("The Taskade personal access token is not set")
        return cls.build_with_config(TaskadeTokenConfig(token=token), resilience)
