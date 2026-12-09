"""Smartlead's hosted MCP server for cold email outreach."""

from app.agents.mcp.mcp_server_decorator import mcp_server
from app.agents.mcp.models import (
    AuthHint,
    MCPAuthMode,
    MCPCategory,
    MCPServerTemplate,
    MCPTransport,
)


@mcp_server(
    MCPServerTemplate(
        type_id="smartlead",
        display_name="Smartlead",
        description="Manage cold email campaigns, leads, mailboxes, inbox replies, and analytics.",
        # Official 512×512 PNG from the favicon metadata at https://www.smartlead.ai/.
        icon="/icons/connectors/smartlead.png",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.OAUTH,
        supported_auth_modes=[MCPAuthMode.OAUTH, MCPAuthMode.API_TOKEN],
        default_url="https://mcp.smartlead.ai/mcp",
        # Confirmed live via https://mcp.smartlead.ai/.well-known/oauth-authorization-server.
        authorization_url="https://app.smartlead.ai/oauth/authorize",
        token_url="https://server.smartlead.ai/api/mcp-oauth/token",
        default_scopes=[],
        supports_dcr=True,
        documentation_url="https://api.smartlead.ai/mcp/overview",
        auth_hint=AuthHint(
            label="API Key",
            placeholder="Enter your Smartlead API key",
            help_text=(
                "Find your API key in Smartlead under Settings > API Keys. "
                "To sign in without an API key, choose OAuth."
            ),
        ),
        tags=["email", "campaigns", "sales", "outreach", "deliverability"],
        category=MCPCategory.SALES,
        capabilities=[
            "Manage cold email campaigns",
            "Manage leads and mailboxes",
            "Review inbox replies and analytics",
        ],
    )
)
class SmartleadMCPServer:
    """Register the Smartlead catalog template."""
