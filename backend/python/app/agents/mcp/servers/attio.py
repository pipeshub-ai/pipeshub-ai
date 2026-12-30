"""Attio MCP server template — official remote server (Streamable HTTP), OAuth + DCR."""
from app.agents.mcp.mcp_server_decorator import mcp_server
from app.agents.mcp.models import (
    MCPAuthMode,
    MCPCategory,
    MCPServerTemplate,
    MCPTransport,
)


@mcp_server(
    MCPServerTemplate(
        type_id="attio",
        display_name="Attio",
        description="People, companies, deals, notes, tasks, and meetings in your Attio CRM workspace.",
        icon="/icons/connectors/attio.png",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.OAUTH,
        supported_auth_modes=[MCPAuthMode.OAUTH],
        default_url="https://mcp.attio.com/mcp",
        # Read live 2026-12-29: an unauthenticated POST returns 401 naming
        # https://mcp.attio.com/.well-known/oauth-protected-resource -> AS https://app.attio.com,
        # whose metadata has a `registration_endpoint` (https://app.attio.com/oauth/register),
        # S256 PKCE only, and token auth none/client_secret_post. A registration shaped like
        # PipesHub's (client_secret_post, localhost callback redirect URI) was accepted.
        authorization_url="https://app.attio.com/oidc/authorize",
        token_url="https://app.attio.com/oidc/token",
        # The resource metadata lists `openid offline_access mcp`; ask for what the server names.
        default_scopes=[],
        supports_dcr=True,
        documentation_url="https://docs.attio.com/mcp/overview",
        tags=["crm", "sales", "contacts"],
        category=MCPCategory.SALES,
        capabilities=[
            "Look up people and companies",
            "Create and update CRM records",
            "Log notes and follow-up tasks",
            "Search meetings and call recordings",
        ],
    )
)
class AttioMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
