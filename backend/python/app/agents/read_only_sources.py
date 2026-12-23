"""READ_ONLY_SOURCES: a deployment whose sources PipesHub must never write to.

The connectors that index Box (the team connector and Box Personal) and SharePoint only read: every client they build
refuses a write (app/sources/client/http/read_only.py). The agent toolsets and MCP catalog servers for the same systems
can create, change, move and delete there, so with this setting on they are not offered, and a server already made
from one is not used by a run. A new tool for one of these systems joins the lists below
(tests/unit/agents/test_read_only_sources.py::test_every_box_or_sharepoint_tool_is_hidden).
"""

from __future__ import annotations

import os

from app.agents.constants.mcp_server_constants import normalize_mcp_type

READ_ONLY_SOURCES_ENV = "READ_ONLY_SOURCES"

# Toolset names as the toolset registry normalises them, and the modules that define them.
SOURCE_WRITE_TOOLSETS = {
    "box": "app.agents.actions.box.box",
    "sharepoint": "app.agents.actions.microsoft.sharepoint.sharepoint",
}
SOURCE_WRITE_MCP_TEMPLATES = frozenset({"box"})

_OFF = frozenset({"", "false", "0", "no", "off"})


def read_only_sources() -> bool:
    """On for any value but a clear off: a mistyped value must not let a write tool back in."""
    return (os.getenv(READ_ONLY_SOURCES_ENV) or "").strip().lower() not in _OFF


def toolset_blocked(normalized_name: str) -> bool:
    return read_only_sources() and normalized_name in SOURCE_WRITE_TOOLSETS


def toolset_module_blocked(module_path: str) -> bool:
    return read_only_sources() and module_path in SOURCE_WRITE_TOOLSETS.values()


def mcp_template_blocked(type_id: str | None) -> bool:
    return read_only_sources() and bool(type_id) and normalize_mcp_type(str(type_id)) in SOURCE_WRITE_MCP_TEMPLATES
