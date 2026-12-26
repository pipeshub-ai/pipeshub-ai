"""READ_ONLY_SOURCES hides and refuses the Box and SharePoint tools that write to the source."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agents.agent_loop.mcp_access import MCPAccessResolver
from app.agents.mcp.registry import MCPRegistry
from app.agents.read_only_sources import (
    READ_ONLY_SOURCES_ENV,
    SOURCE_WRITE_MCP_TEMPLATES,
    SOURCE_WRITE_TOOLSETS,
    read_only_sources,
)
from app.agents.registry.toolset_registry import (
    STANDARD_TOOLSET_MODULES,
    ToolsetRegistry,
)

APP = Path(__file__).resolve().parents[3] / "app"
# Box (team and Box Personal alike) and SharePoint: a tool named for one of them can write there.
READ_ONLY_SYSTEM = re.compile(r"^(box|box_personal|sharepoint)(_|$)")


def test_every_box_or_sharepoint_tool_is_hidden() -> None:
    """A new toolset or MCP server for Box, Box Personal or SharePoint must join the lists READ_ONLY_SOURCES hides."""
    toolsets = {
        path.parent.name for path in APP.glob("agents/actions/**/*.py")
        if READ_ONLY_SYSTEM.match(path.parent.name) and path.stem == path.parent.name
    }
    servers = {path.stem for path in (APP / "agents/mcp/servers").glob("*.py") if READ_ONLY_SYSTEM.match(path.stem)}
    assert toolsets == {"box", "sharepoint"} and toolsets <= SOURCE_WRITE_TOOLSETS.keys()
    assert servers == {"box"} and servers <= SOURCE_WRITE_MCP_TEMPLATES


@pytest.mark.parametrize(("value", "on"), [
    (None, False), ("", False), ("false", False), ("0", False), ("off", False), ("No", False),
    ("true", True), ("1", True), ("yes", True), ("TRUE", True), ("ture", True),
])
def test_only_a_clear_off_leaves_write_tools_in(value: str | None, on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if value is None:
        monkeypatch.delenv(READ_ONLY_SOURCES_ENV, raising=False)
    else:
        monkeypatch.setenv(READ_ONLY_SOURCES_ENV, value)
    assert read_only_sources() is on


def _sharepoint_toolset() -> type:
    from app.agents.actions.microsoft.sharepoint.sharepoint import SharePoint

    return SharePoint


@pytest.mark.parametrize(("value", "registered"), [("true", False), ("false", True)])
def test_the_sharepoint_toolset_is_not_registered(value: str, registered: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(READ_ONLY_SOURCES_ENV, value)
    registry = ToolsetRegistry()
    monkeypatch.setattr(registry, "_toolsets", {})

    assert registry.register_toolset(_sharepoint_toolset()) is registered
    assert (registry.get_toolset_metadata("sharepoint") is not None) is registered


def test_the_write_toolset_modules_are_not_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(READ_ONLY_SOURCES_ENV, "true")
    registry = ToolsetRegistry()
    seen: list[list[str]] = []
    monkeypatch.setattr(registry, "discover_toolsets", lambda modules: seen.append(list(modules)))

    registry.auto_discover_toolsets()

    (modules,) = seen
    assert set(SOURCE_WRITE_TOOLSETS.values()).isdisjoint(modules)
    assert set(STANDARD_TOOLSET_MODULES) - set(SOURCE_WRITE_TOOLSETS.values()) <= set(modules)


@pytest.mark.parametrize(("value", "offered"), [("true", False), ("false", True)])
def test_the_box_mcp_template_is_not_offered(value: str, offered: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(READ_ONLY_SOURCES_ENV, value)
    registry = MCPRegistry()
    registry.auto_discover_templates()

    assert (registry.get_template("box") is not None) is offered
    assert registry.get_template("github") is not None


def _context(type_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        mcp_servers=[{"instanceId": "inst-1", "name": "srv"}],
        mcp_server_configs={"inst-1": {"instance": {"typeId": type_id}, "auth": {}}},
        user_id="user-1",
        org_id="org-1",
        config_service=None,
    )


@pytest.mark.parametrize(("value", "type_id", "used"), [
    ("true", "box", False), ("true", "Box", False), ("false", "box", True), ("true", "github", True),
])
async def test_a_box_server_made_before_the_setting_is_not_used(
    value: str, type_id: str, used: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(READ_ONLY_SOURCES_ENV, value)
    # The chat extension's own per-run rule allows the server, so only READ_ONLY_SOURCES decides here.
    monkeypatch.setattr("app.agents.agent_loop.mcp_access.get_chat_extension",
                        lambda: SimpleNamespace(mcp_server_allowed=lambda _context, _instance: True))
    resolved = await MCPAccessResolver.resolve(_context(type_id))
    assert bool(resolved) is used


DEPLOYMENT = Path(__file__).resolve().parents[5] / "deployment"


@pytest.mark.parametrize("name", [READ_ONLY_SOURCES_ENV, "SHAREPOINT_PERMISSION_RESCAN_HOURS"])
def test_the_settings_reach_the_container(name: str) -> None:
    """A setting the deployment drops would leave the write tools offered while the operator thinks them off."""
    assert f"- {name}=${{{name}:-}}" in (DEPLOYMENT / "docker-compose/docker-compose.yml").read_text()
    assert f"\n{name}=" in (DEPLOYMENT / "docker-compose/env.template").read_text()
    assert f"- name: {name}" in (DEPLOYMENT / "helm/pipeshub-ai/templates/_helpers.tpl").read_text()


@pytest.mark.parametrize(("name", "value"), [(READ_ONLY_SOURCES_ENV, "readOnlySources"),
                                             ("SHAREPOINT_PERMISSION_RESCAN_HOURS", "sharepointPermissionRescanHours")])
def test_helm_leaves_an_unset_setting_to_extra_env_from(name: str, value: str) -> None:
    """A container env entry wins over the same key from envFrom, so an unset value must render no entry at all."""
    helpers = (DEPLOYMENT / "helm/pipeshub-ai/templates/_helpers.tpl").read_text()
    entry = helpers.index(f"- name: {name}")
    assert helpers[:entry].rstrip().endswith(f'{{{{- if ne (toString .Values.config.{value}) "" }}}}')
    assert f'  {value}: ""' in (DEPLOYMENT / "helm/pipeshub-ai/values.yaml").read_text()


def _standalone_compose_files() -> list[Path]:
    """Every Compose file that runs the app on its own: it lists the app's settings itself (an overlay does not)."""
    return sorted(
        path for path in DEPLOYMENT.rglob("docker-compose*.y*ml")
        if "- ALLOWED_ORIGINS=" in path.read_text() or "- TELEMETRY_COLLECTION_FLAG=" in path.read_text()
    )


def test_every_standalone_compose_file_is_found() -> None:
    assert len(_standalone_compose_files()) >= 9


@pytest.mark.parametrize("path", _standalone_compose_files(), ids=lambda p: str(p.relative_to(DEPLOYMENT)))
def test_every_standalone_compose_file_passes_the_settings(path: Path) -> None:
    """An install from any of them must be able to turn the switch on from its .env."""
    text = path.read_text()
    for name in (READ_ONLY_SOURCES_ENV, "SHAREPOINT_PERMISSION_RESCAN_HOURS"):
        assert f"- {name}=${{{name}:-}}" in text, name
