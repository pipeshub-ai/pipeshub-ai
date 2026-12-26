"""A run whose granted toolset its saved settings can never build: refused at once, not waited for.

The tool loader records a toolset whose client build raised ``ClientConfigError`` as ``"misconfigured"``
(``AgentContext.toolset_load_failures``). Its granted tools are then missing, which on its own is
``CapabilityLost``: a bounded re-check that cannot succeed, about ten minutes in which the person sees the run
waiting to start. Any other load failure (a vendor outage, a timeout, a store that did not answer) still takes that
path, since waiting may fix it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.sources.client.config_error import TOOLSET_SETTINGS_PLACE
from harness_core.driver.refusal import RunRefused
from harness_core.kernel.durable.capability import TOOLSET_MISCONFIGURED
from harness_core.mcp_hub.names import export_description
from harness_core.tool_identity import type_key

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.harness.assembly.context import RunContext
    from app.harness.assembly.tool_sources import SourcedTool

MISCONFIGURED = "misconfigured"
DEFAULT_FIX = f"an admin must check its settings in {TOOLSET_SETTINGS_PLACE}"
_LABEL_LIMIT = 64


def misconfigured_toolsets(
    run: RunContext, sourced: Sequence[SourcedTool], failures: Mapping[str, str]
) -> dict[str, set[str]]:
    """The toolsets (registry names) whose settings failed their build, each with the instances of the granted
    tools it left missing. Empty when no granted tool is missing for that reason."""
    misconfigured = {type_key(name): name for name, why in failures.items() if why == MISCONFIGURED}
    if not misconfigured:
        return {}
    present = {t.tool_id for t in sourced if t.grant == t.tool_id}
    lost: dict[str, set[str]] = {}
    for tool_id in run.tool_ids:
        if tool_id in present:
            continue
        source, _, rest = tool_id.partition("@")
        name = misconfigured.get(type_key(source))
        if name is not None:
            lost.setdefault(name, set()).add(rest.split("/", 1)[0])
    return lost


def misconfigured_refusal(
    lost: Mapping[str, set[str]], fixes: Mapping[str, str], agent_toolsets: Sequence[Mapping[str, Any]]
) -> RunRefused:
    """The run's refusal, in words for the person: which toolset, and who must fix what where. Built only from the
    toolsets' names and code-written fixes, never from the error a client raised."""
    sentences = [
        f"{_label(name, instances, agent_toolsets)} isn't set up: {fixes.get(name) or DEFAULT_FIX}."
        for name, instances in sorted(lost.items())
    ]
    return RunRefused(TOOLSET_MISCONFIGURED, " ".join([*sentences, "This task did not start."]))


def _label(name: str, instances: set[str], agent_toolsets: Sequence[Mapping[str, Any]]) -> str:
    """The toolset as the person knows it: its instance's name when the run lost exactly one, else its type."""
    label = name.title()
    if len(instances) == 1:
        (instance,) = instances
        binding = next((t for t in agent_toolsets if t.get("instanceId") == instance), {})
        label = str(binding.get("instanceName") or binding.get("displayName") or label)
    return export_description(label, limit=_LABEL_LIMIT)


__all__ = ["DEFAULT_FIX", "misconfigured_refusal", "misconfigured_toolsets"]
