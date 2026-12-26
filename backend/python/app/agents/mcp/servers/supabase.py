"""Supabase MCP server template — official remote server (Streamable HTTP), OAuth + DCR."""

from app.agents.mcp.mcp_server_decorator import mcp_server
from app.agents.mcp.models import (
    MCPAuthMode,
    MCPCategory,
    MCPServerTemplate,
    MCPTransport,
)


@mcp_server(
    MCPServerTemplate(
        type_id="supabase",
        display_name="Supabase",
        description="Databases, migrations and Edge Functions in Supabase projects.",
        icon="/icons/connectors/supabase.svg",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.OAUTH,
        supported_auth_modes=[MCPAuthMode.OAUTH],
        default_url="https://mcp.supabase.com/mcp",
        # Confirmed live via https://mcp.supabase.com/.well-known/oauth-protected-resource/mcp
        # -> AS https://api.supabase.com, whose metadata has a `registration_endpoint` (RFC 7591).
        authorization_url="https://api.supabase.com/v1/oauth/authorize",
        token_url="https://api.supabase.com/v1/oauth/token",
        default_scopes=[],
        supports_dcr=True,
        documentation_url="https://supabase.com/docs/guides/getting-started/mcp",
        tags=["database", "postgres", "sql"],
        category=MCPCategory.DATA,
        capabilities=[
            "Run SQL to query a Postgres database",
            "Apply database migrations",
            "Deploy Edge Functions",
        ],
    )
)
class SupabaseMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
