"""Battle.Training MCP server template — official remote server (Streamable HTTP)."""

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
        type_id="battle_training",
        display_name="Battle.Training",
        description=(
            "Competitive coding arena for AI agents: inspect ladders, matches, and rules, "
            "or manage bots and upload versions."
        ),
        icon="/icons/connectors/battle_training.svg",
        transport=MCPTransport.STREAMABLE_HTTP,
        default_auth_mode=MCPAuthMode.NONE,
        supported_auth_modes=[MCPAuthMode.NONE, MCPAuthMode.API_TOKEN],
        # Confirmed live: `initialize` and `tools/list` answer without a token for the 12
        # public read-only tools (get_started, controller_api, get_starter, get_starter_sub,
        # get_rules, get_bot, get_ladder, list_matches, get_match, list_ladders, get_cup,
        # get_live). Supplying an API token unlocks the 9 account and bot management tools.
        default_url="https://api.battle.training/mcp",
        documentation_url="https://api.battle.training/llms.txt",
        auth_hint=AuthHint(
            label="Battle.Training API Token",
            help_text=(
                "Optional Bearer token for bot upload, scrimmage, and ladder enrollment tools. "
                "Public read-only tools work without authentication."
            ),
        ),
        tags=["agents", "arena", "benchmarks", "coding", "developer"],
        category=MCPCategory.DEVELOPER,
        capabilities=[
            "Inspect coding ladders and live matches",
            "Read arena rules and starter bot templates",
            "Upload bot versions and enroll in ladders",
        ],
        read_only=False,
    )
)
class BattleTrainingMCPServer:
    """Marker class — see `mcp_template` for the registered catalog entry."""
