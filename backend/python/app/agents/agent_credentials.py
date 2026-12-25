"""Removing a deleted service-account agent's own sign-ins: toolsets, MCP servers and API toolsets."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.agents import toolset_store
from app.utils import error_class

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

_logger = logging.getLogger(__name__)


async def revoke_agent_credentials(
    config_service: ConfigurationService, org_id: str, agent_id: str, logger: logging.Logger | None = None,
    *, event: str = "agent.credentials.revoke_failed",
) -> dict[str, int | None]:
    """Every sign-in the agent owns, each kind independently. A count per kind, or None for a kind
    whose removal failed (one ``event`` line each); safe to run again."""
    log = logger or _logger
    out: dict[str, int | None] = {"toolsetCredentials": None, "mcpCredentials": None, "apiToolsetCredentials": None}
    try:
        out["toolsetCredentials"] = await toolset_store.delete_owner_credentials(
            config_service, agent_id, raise_on_error=True,
        )
    except Exception as e:
        error_class.log_failure(log, event, e, op="remove_toolset_credentials", include_error_text=False)
    try:
        from app.agents.mcp import lifecycle as mcp_lifecycle

        out["mcpCredentials"] = len(await mcp_lifecycle.remove_owner_credentials(config_service, org_id, agent_id))
    except Exception as e:
        error_class.log_failure(log, event, e, op="remove_mcp_credentials", include_error_text=False)
    try:
        from app.agents.openapi.store import ApiToolsetStore

        out["apiToolsetCredentials"] = await ApiToolsetStore(config_service).remove_owner(org_id, agent_id)
    except Exception as e:
        error_class.log_failure(log, event, e, op="remove_api_toolset_credentials", include_error_text=False)
    try:
        from app.agents import agent_tool_confirmation

        await agent_tool_confirmation.forget(config_service, org_id, agent_id)
    except Exception as e:
        error_class.log_failure(log, event, e, op="remove_tool_confirmation", include_error_text=False)
    return out
