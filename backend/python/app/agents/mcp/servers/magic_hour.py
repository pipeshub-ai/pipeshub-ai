"""Magic Hour MCP server template — official remote server (Streamable HTTP), API key."""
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
        type_id="magic_hour",
        display_name="Magic Hour",
        description="Create and edit images, video and speech. Creating media uses Magic Hour credits.",
        # The official mark, as shipped in https://github.com/magichourhq/n8n-nodes-magichour.
        icon="/icons/connectors/magic-hour.svg",
        transport=MCPTransport.STREAMABLE_HTTP,
        # The server also signs people in with OAuth, but only for callback addresses Magic
        # Hour has approved, so a self-hosted PipesHub uses an API key.
        default_auth_mode=MCPAuthMode.API_TOKEN,
        supported_auth_modes=[MCPAuthMode.API_TOKEN],
        # `profile=core` offers the everyday tools instead of the full set. Confirmed live
        # 2026-12-23: tools/list returns 18 tools, the longest name 31 characters.
        default_url="https://mcp.magichour.ai/?profile=core",
        documentation_url="https://docs.magichour.ai/integration/model-context-protocol",
        auth_hint=AuthHint(
            label="Magic Hour API key",
            placeholder="Enter your Magic Hour API key",
            help_text="Create an API key at https://magichour.ai/developer",
        ),
        tags=["image", "video", "audio", "media", "marketing"],
        category=MCPCategory.DESIGN,
        capabilities=[
            "Generate and edit images",
            "Create videos from text or images",
            "Translate and lip sync videos",
            "Generate voiceovers",
        ],
    )
)
class MagicHourMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
