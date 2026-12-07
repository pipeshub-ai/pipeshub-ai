"""Atlassian Rovo MCP server template — official remote server (SSE), OAuth 3LO."""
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
        type_id="atlassian_rovo",
        display_name="Atlassian Rovo",
        description="Jira, Confluence, Bitbucket, and more via the Atlassian Rovo MCP Server.",
        icon="/icons/connectors/atlassian.svg",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.OAUTH,
        supported_auth_modes=[MCPAuthMode.OAUTH],
        # /v1/mcp is retired on 2027-03-01. /v2/mcp names auth.atlassian.com (RFC 9728) with DCR
        # and lists its scopes; sign-in discovers both live (see dcr.py), so these are only hints.
        default_url="https://mcp.atlassian.com/v2/mcp",
        authorization_url="https://auth.atlassian.com/authorize",
        token_url="https://auth.atlassian.com/oauth/token",
        default_scopes=[],
        supports_dcr=True,
        documentation_url="https://support.atlassian.com/atlassian-rovo-mcp-server/",
        auth_hint=AuthHint(
            label="Atlassian OAuth",
            help_text="Sign in with your Atlassian account.",
        ),
        tags=["issues", "docs", "project-management"],
        category=MCPCategory.PROJECTS,
        capabilities=[
            "Create and update Jira issues",
            "Search Confluence pages",
            "Track sprint work",
            "Read Bitbucket repositories",
        ],
    )
)
class AtlassianRovoMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
