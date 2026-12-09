#!/usr/bin/env python3
"""Offline contract: agent config/examples expose PipesHub's read-only MCP tools.

Fails if a tool is dropped from allowlists, AGENTS.md routing, or OAuth scopes,
or if a write tool is allowlisted. No live PipesHub required.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CORE_TOOLS = [
    "pipeshub_search",
    "pipeshub_get_record_content",
    "pipeshub_sources",
    "pipeshub_directory",
    "pipeshub_download_record",
    "pipeshub_indexing_status",
    "pipeshub_show_citations",
    "pipeshub_chat",
    "pipeshub_agents",
]
CODE_TOOLS = [
    "pipeshub_code_repos",
    "pipeshub_code_symbols",
    "pipeshub_code_neighbours",
    "pipeshub_code_read",
    "pipeshub_code_path",
    "pipeshub_code_search",
    "pipeshub_code_semantic_search",
    "pipeshub_code_outline",
    "pipeshub_code_impact",
    "pipeshub_code_impact_of_diff",
    "pipeshub_code_history",
    "pipeshub_code_entry_points",
]
# The read-only allowlist: the core tools, then the code-graph tools.
EXPECTED_TOOLS = CORE_TOOLS + CODE_TOOLS
WRITE_TOOLS = [
    "pipeshub_create_collection",
    "pipeshub_upload",
    "pipeshub_add_web_source",
]
# What setup/run preflight requires: what a token's default scopes always get.
REQUIRED_TOOLS = ["pipeshub_search", "pipeshub_get_record_content"]

EXPECTED_OAUTH_SCOPES = [
    "semantic:write",
    "connector:read",
    "kb:read",
    "user:read",
    "usergroup:read",
    "team:read",
    "agent:read",
    "code:read",
]


def _fail(msg: str) -> None:
    raise SystemExit(f"FAIL  {msg}")


def _pass(msg: str) -> None:
    print(f"PASS  {msg}")


def _tools_under_key(text: str, key: str = "tools") -> list[str]:
    """Extract ordered pipeshub_* names from the first `key:` YAML list block."""
    match = re.search(
        rf"(?ms)^(?P<indent>\s*){re.escape(key)}:\s*\n(?P<body>(?:^(?P=indent)\s+.*\n?)*)",
        text,
    )
    if not match:
        return []
    body = match.group("body")
    return re.findall(r"(?m)^\s*-\s+(pipeshub_[a-z0-9_]+)\s*$", body)


def _assignment_values(text: str, name: str) -> list[str]:
    """Parse space-separated values from NAME=\"${NAME:-a b c}\" defaults."""
    match = re.search(
        rf'(?m)^{re.escape(name)}="\$\{{{re.escape(name)}:-([^}}]*)\}}"',
        text,
    )
    if not match:
        match = re.search(rf"(?m)^{re.escape(name)}='([^']*)'", text)
    if not match:
        match = re.search(rf'(?m)^{re.escape(name)}="([^"]*)"', text)
    if not match:
        return []
    return [part for part in match.group(1).split() if part]


def check_config_example() -> None:
    path = ROOT / "agent" / "config.yaml.example"
    text = path.read_text(encoding="utf-8")
    # Inline MCP block uses tools.pipeshub.tools list; take the nested tools list
    # under the pipeshub server entry (second tools: key in the file).
    blocks = list(
        re.finditer(
            r"(?ms)^(?P<indent>\s*)tools:\s*\n(?P<body>(?:^(?P=indent)\s+.*\n?)*)",
            text,
        )
    )
    tools: list[str] = []
    for block in blocks:
        found = re.findall(r"(?m)^\s*-\s+(pipeshub_[a-z0-9_]+)\s*$", block.group("body"))
        if found:
            tools = found
            break
    if tools != EXPECTED_TOOLS:
        _fail(f"config.yaml.example tools={tools!r} expected {EXPECTED_TOOLS!r}")
    if any(f"- {tool}" in text for tool in WRITE_TOOLS):
        _fail("config.yaml.example allowlists a write tool")
    if "__PIPESHUB_MCP_URL__" not in text:
        _fail("config.yaml.example missing MCP URL placeholder")
    if "${PIPESHUB_MCP_TOKEN}" not in text:
        _fail("config.yaml.example missing PIPESHUB_MCP_TOKEN placeholder")
    if "transport: http" not in text:
        _fail("config.yaml.example missing transport: http")
    _pass("config.yaml.example allowlists the read-only MCP tools")


def check_directory_mcp_example() -> None:
    path = ROOT / "agent" / "tools" / "mcp" / "pipeshub.yaml.example"
    text = path.read_text(encoding="utf-8")
    tools = _tools_under_key(text, "tools")
    if tools != EXPECTED_TOOLS:
        _fail(f"pipeshub.yaml.example tools={tools!r} expected {EXPECTED_TOOLS!r}")
    _pass("pipeshub.yaml.example allowlists the read-only MCP tools")


def check_agents_md() -> None:
    text = (ROOT / "agent" / "AGENTS.md").read_text(encoding="utf-8")
    for tool in CORE_TOOLS:
        namespaced = f"pipeshub__{tool}"
        if namespaced not in text:
            _fail(f"AGENTS.md missing namespaced tool {namespaced}")
    if "pipeshub__pipeshub_code_" not in text:
        _fail("AGENTS.md missing the pipeshub__pipeshub_code_* tools")
    if "## Default: search, then read" not in text:
        _fail("AGENTS.md must default to search, then read (as PipesHub does)")
    _pass("AGENTS.md documents every namespaced MCP tool (search, then read)")


def check_lib_scopes_and_required_tools() -> None:
    text = (ROOT / "scripts" / "lib.sh").read_text(encoding="utf-8")
    scopes = _assignment_values(text, "OAUTH_SCOPES")
    tools = _assignment_values(text, "REQUIRED_TOOLS")
    if scopes != EXPECTED_OAUTH_SCOPES:
        # Allow default-expansion form; compare as sets only if order differs? Prefer exact.
        _fail(f"lib.sh OAUTH_SCOPES={scopes!r} expected {EXPECTED_OAUTH_SCOPES!r}")
    if tools != REQUIRED_TOOLS:
        _fail(f"lib.sh REQUIRED_TOOLS={tools!r} expected {REQUIRED_TOOLS!r}")
    _pass("lib.sh OAuth scopes and REQUIRED_TOOLS match the read-only tools")


def check_mcp_check_defaults() -> None:
    text = (ROOT / "scripts" / "mcp-check.py").read_text(encoding="utf-8")
    match = re.search(r"REQUIRED_TOOLS\s*=\s*\((.*?)\)", text, re.S)
    if not match:
        _fail("mcp-check.py missing REQUIRED_TOOLS tuple")
    tools = re.findall(r'"(pipeshub_[a-z0-9_]+)"', match.group(1))
    if tools != REQUIRED_TOOLS:
        _fail(f"mcp-check.py REQUIRED_TOOLS={tools!r} expected {REQUIRED_TOOLS!r}")
    require_tool = re.search(r'(?s)add_argument\(\s*"--require-tool".*?\)', text)
    if not require_tool or "nargs" not in require_tool.group(0):
        _fail("mcp-check.py must accept multiple --require-tool values (nargs)")
    if "nextCursor" not in text or 'params["cursor"]' not in text:
        _fail("mcp-check.py must follow tools/list nextCursor pagination")
    if "MCP-Protocol-Version" not in text:
        _fail("mcp-check.py must send MCP-Protocol-Version on follow-up requests")
    _pass("mcp-check.py requires search and reading a record")


def check_readme() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    # README tool table should list each namespaced tool explicitly.
    for tool in CORE_TOOLS:
        if f"pipeshub__{tool}" not in text:
            _fail(f"README.md missing namespaced tool pipeshub__{tool}")
    if "pipeshub__pipeshub_code_" not in text:
        _fail("README.md missing the pipeshub__pipeshub_code_* tools")
    _pass("README mentions every allowlisted MCP tool")


def main() -> int:
    check_config_example()
    check_directory_mcp_example()
    check_agents_md()
    check_lib_scopes_and_required_tools()
    check_mcp_check_defaults()
    check_readme()
    print()
    print("MCP contract checks passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
