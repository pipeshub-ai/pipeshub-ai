"""A run granted two connections of one app, while one connection of an app is what a run loads.

Only runs admitted before the run definition kept to one (``one_toolset_per_app``) hold such a grant. The second
connection's tools would count as lost, a bounded re-check that cannot succeed, so the run ends at once. It is not
moved to the other connection: the person asked without knowing which one would be used.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.harness.tool_identity.settings import instance_tool_ids_enabled
from harness_core.driver.refusal import RunRefused
from harness_core.kernel.durable.capability import TWO_CONNECTIONS
from harness_core.mcp_hub.names import export_description

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def two_connections_refusal(
    agent_toolsets: Sequence[Mapping[str, Any]], repository_instance: str | None = None,
) -> RunRefused | None:
    """The refusal for a run whose granted toolsets hold two connections of one app; None otherwise."""
    if instance_tool_ids_enabled():
        return None
    # Imported here: it brings the tool factories and retrieval, which an idle worker must not load.
    from app.agents.agent_loop.instance_creator import one_toolset_per_app

    toolsets = [dict(t) for t in agent_toolsets]
    kept = one_toolset_per_app(toolsets)
    extra = [t for t in toolsets if t not in kept]
    if not extra:
        return None
    if repository_instance is not None and any(t.get("instanceId") == repository_instance for t in extra):
        # The agent's own GitHub tools are on another connection than the chat's repository: asking again never helps.
        return RunRefused(
            TWO_CONNECTIONS,
            "This chat's repository uses another GitHub connection than this agent's GitHub actions, so nothing was "
            "done. Choose the agent's connection for the repository, or use the assistant or an agent without GitHub "
            "actions.",
        )
    app = str(extra[0].get("displayName") or extra[0].get("name") or "one app").replace("_", " ")
    return RunRefused(
        TWO_CONNECTIONS,
        f"This task was set up with two {export_description(app, limit=64)} connections, which can't be used "
        "together, so nothing was done. Send your message again.",
    )
