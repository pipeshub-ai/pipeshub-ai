"""The agent toolset list answers each tool with its tags, and the agent builder reads that answer.

The builder leaves a tool that lists people (``people=enumerate``) out of a whole-toolset drop on a service account
agent, reading the class from the tags each tool row of ``GET /toolsets/agents/{agentKey}`` carries. This test
builds that answer with the real Slack toolset through the registry and the route, and checks it against
``agent-toolsets-list-response.json``, the fixture the frontend test feeds to ``ToolsetsApi.getAgentToolsets`` and
``mapToSidebar``. Regenerate the fixture with ``UPDATE_GOLDEN=1``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.agents.actions.slack.slack import Slack
from app.agents.registry.toolset_registry import ToolsetRegistry
from app.api.routes import toolsets
from tests.support.config_service import FakeConfigurationService
from tests.support.toolset_registry import toolset_registry_restored

ORG = "org-1"
AGENT = "agent-1"
INSTANCE = "inst-slack"
FIXTURE = (
    Path(__file__).resolve().parents[6]
    / "frontend/app/(main)/agents/agent-builder/__tests__/fixtures/agent-toolsets-list-response.json"
)
# The rows the fixture keeps: one tool that lists people and one that does not.
FIXTURE_TOOLS = ("send_message", "get_users_list")


async def _agent_list_response() -> dict[str, Any]:
    config = FakeConfigurationService({
        "/services/toolset-instances": [{
            "_id": INSTANCE, "orgId": ORG, "toolsetType": "slack", "authType": "API_TOKEN",
            "instanceName": "Slack", "createdBy": "u-admin", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
        }],
        f"/services/toolsets/{INSTANCE}/{AGENT}": {"isAuthenticated": True, "auth": {"apiToken": "x"}},
    })
    request = MagicMock()
    request.state = MagicMock(spec=[])
    request.state.user = {"userId": "u-1", "orgId": ORG}
    with toolset_registry_restored():
        ToolsetRegistry._instance = None  # pyright: ignore[reportPrivateUsage]
        registry = ToolsetRegistry()
        assert registry.register_toolset(Slack)
        request.app.state.toolset_registry = registry
        with patch.object(
            toolsets, "_resolve_agent_with_permission",
            new=AsyncMock(return_value={"_key": AGENT, "can_edit": False, "isServiceAccount": True}),
        ):
            return await toolsets.get_agent_toolsets(
                AGENT, request, search=None, page=1, limit=20, include_registry=False, toolset_type=None,
                config_service=config,
            )


def _fixture_of(response: dict[str, Any]) -> dict[str, Any]:
    """The answer with the toolset's tool rows cut to ``FIXTURE_TOOLS`` (and its count with them, so a tool added
    to Slack does not change the fixture); every other field as the route gave it."""
    (slack,) = response["toolsets"]
    rows = {row["name"]: row for row in slack["tools"]}
    cut = [rows[name] for name in FIXTURE_TOOLS]
    return {**response, "toolsets": [{**slack, "tools": cut, "toolCount": len(cut)}]}


async def test_every_tool_row_of_the_agent_list_carries_its_tags() -> None:
    response = await _agent_list_response()

    (slack,) = response["toolsets"]
    assert slack["tools"], "the Slack toolset lists its tools"
    assert all(isinstance(row.get("tags"), list) for row in slack["tools"])
    rows = {row["name"]: row for row in slack["tools"]}
    assert {"key": "people", "value": "enumerate"} in rows["get_users_list"]["tags"]
    assert not [t for t in rows["send_message"]["tags"] if t["key"] == "people"]


async def test_the_frontend_fixture_is_the_agent_list_response() -> None:
    expected = _fixture_of(await _agent_list_response())
    if os.environ.get("UPDATE_GOLDEN"):
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n")

    assert json.loads(FIXTURE.read_text()) == expected, (
        "the agent toolset list answer changed: regenerate the frontend fixture with UPDATE_GOLDEN=1"
    )
