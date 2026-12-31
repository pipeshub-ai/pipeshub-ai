"""A stand-in for the ``mcp_tool_rule_layer`` slot: rules over each person's own for an MCP server's tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app import edition_config

if TYPE_CHECKING:
    import pytest


class FakeLayer:
    """`held` is per instance id, `{tool: rule}`, and can change between requests; an exception is raised on read."""

    def __init__(self, held: dict[str, dict[str, str]] | Exception | None = None) -> None:
        self.held: dict[str, dict[str, str]] | Exception = {} if held is None else held
        self.read: list[str] = []
        self.forgotten: list[str] = []
        self.forget_fails = False

    async def rules(self, config_service: Any, instance_id: str) -> Any:  # noqa: ANN401
        from app.agents.agent_loop.tool_approvals import ToolRules

        self.read.append(instance_id)
        if isinstance(self.held, Exception):
            raise self.held
        return ToolRules.model_validate({"tools": self.held.get(instance_id, {})})

    async def forget(self, config_service: Any, instance_id: str) -> None:  # noqa: ANN401
        self.forgotten.append(instance_id)
        if self.forget_fails:
            raise ConnectionError("the store is down")


def install(monkeypatch: pytest.MonkeyPatch, layer: FakeLayer | None) -> FakeLayer | None:
    """Sets the slot, `None` included: a build may ship a layer, so a test of "no layer" says so."""
    monkeypatch.setattr(edition_config, "mcp_tool_rule_layer", layer, raising=False)
    return layer
