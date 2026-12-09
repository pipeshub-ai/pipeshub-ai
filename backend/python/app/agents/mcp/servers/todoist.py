"""Todoist MCP server template — official remote server (Streamable HTTP), OAuth + DCR."""

from app.agents.mcp.mcp_server_decorator import mcp_server
from app.agents.mcp.models import (
    MCPAuthMode,
    MCPCategory,
    MCPServerTemplate,
    MCPTransport,
)


@mcp_server(
    MCPServerTemplate(
        type_id="todoist",
        display_name="Todoist",
        description="Tasks and projects in Todoist.",
        icon="/icons/connectors/todoist.svg",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.OAUTH,
        supported_auth_modes=[MCPAuthMode.OAUTH],
        default_url="https://ai.todoist.net/mcp",
        # Guarded discovery via ai.todoist.net's protected-resource metadata confirmed
        # these endpoints and advertised DCR at https://todoist.com/oauth/register.
        # Sign-in re-discovers metadata; these endpoints are fallbacks (see dcr.py).
        authorization_url="https://todoist.com/oauth/authorize",
        token_url="https://todoist.com/oauth/access_token",
        default_scopes=[],
        supports_dcr=True,
        documentation_url="https://github.com/Doist/todoist-mcp",
        tags=["tasks", "productivity"],
        category=MCPCategory.PROJECTS,
        capabilities=[
            "Find tasks",
            "Create and update tasks",
            "Manage projects",
        ],
    )
)
class TodoistMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
