"""Whether an admin has confirmed a service account agent's tools.

A service account agent's tools run with one stored credential for everyone who uses the agent, so a tool that
lists people, members, groups, sharees, roles or access requests (``people=enumerate``) shows each of them
what the credential's account can see. Such a tool runs on a shared credential only once an org admin has
confirmed the agent, by its confirm action or by saving a change to its tools. Agents saved before this rule
have no confirmation, whoever set them up.

A confirmation covers the tools the agent selected when the admin confirmed it (``tools``: builder tool names
by normalized toolset name), not the agent as a whole. A run's definition can differ from the one confirmed (a
published version older than the saved draft, or a list an editor changed where editors may change it): a
tool it selects that the admin did not see stays held. Removing the agent's credentials drops the mark.

The mark is one config key per agent, ``/services/agent-tool-confirmations/{orgId}/{agentKey}``, so the admin
list of agents waiting reads the org's confirmations in one listing. A read that fails raises: an outage is
never read as confirmed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

CONFIRMATIONS_PREFIX = "/services/agent-tool-confirmations"


class ConfirmationNotSavedError(RuntimeError):
    """The store did not keep a confirmation it was asked to save."""

    log_error_class = "unavailable"


def confirmation_path(org_id: str, agent_key: str) -> str:
    return f"{CONFIRMATIONS_PREFIX}/{org_id}/{agent_key}"


async def read_confirmation(config_service: ConfigurationService, org_id: str, agent_key: str) -> dict[str, Any] | None:
    """The agent's confirmation (``confirmedBy``, ``confirmedAt``), or None. A failed read raises."""
    if not org_id or not agent_key:
        return None
    stored = await config_service.get_config(
        confirmation_path(org_id, agent_key), default=None, use_cache=False, raise_on_error=True,
    )
    return stored if isinstance(stored, dict) and stored.get("confirmedAt") else None


async def is_confirmed(config_service: ConfigurationService, org_id: str, agent_key: str) -> bool:
    return await read_confirmation(config_service, org_id, agent_key) is not None


def selected_tools(toolsets: object) -> dict[str, list[str]]:
    """The tools an agent's toolset entries select, by normalized toolset name, in the form a confirmation
    keeps. An entry that names no tool covers none: the loader never offers a listing tool it did not name."""
    from app.agents.constants.toolset_constants import normalize_app_name

    picked: dict[str, set[str]] = {}
    for entry in toolsets if isinstance(toolsets, list | tuple) else []:
        if not isinstance(entry, dict):
            continue
        name = normalize_app_name(str(entry.get("name") or "").strip())
        if not name:
            continue
        names = picked.setdefault(name, set())
        for tool in entry.get("tools") or []:
            if isinstance(tool, dict) and isinstance(tool_name := tool.get("name"), str) and tool_name:
                names.add(tool_name)
    return {name: sorted(names) for name, names in sorted(picked.items())}


def confirmed_tools(confirmation: dict[str, Any] | None) -> dict[str, frozenset[str]]:
    """The tools a confirmation covers, by normalized toolset name; none for a missing or malformed one."""
    tools = (confirmation or {}).get("tools")
    if not isinstance(tools, dict):
        return {}
    return {
        str(name): frozenset(t for t in names if isinstance(t, str))
        for name, names in tools.items() if isinstance(names, list)
    }


def covers(confirmation: dict[str, Any] | None, toolsets: object) -> bool:
    """Whether ``confirmation`` covers every tool the agent's toolset entries select."""
    if confirmation is None:
        return False
    covered = confirmed_tools(confirmation)
    return all(
        set(names) <= covered.get(name, frozenset()) for name, names in selected_tools(toolsets).items()
    )


async def confirm(
    config_service: ConfigurationService, org_id: str, agent_key: str, user_id: str, *,
    toolsets: object, reason: str,
) -> dict[str, Any]:
    """Record that an admin (``user_id``) confirmed the tools ``toolsets`` select; raises when the store does not
    keep it. ``reason`` (``confirm``, ``tool_edit``) goes on the log line only."""
    record = {
        "confirmedBy": user_id, "confirmedAt": get_epoch_timestamp_in_ms(), "tools": selected_tools(toolsets),
    }
    if not await config_service.set_config(confirmation_path(org_id, agent_key), record, raise_on_error=True):
        raise ConfirmationNotSavedError("agent tool confirmation not saved")
    log_event(logger, "agent.tools_confirmed", agent_key=agent_key, reason=reason)
    return record


async def confirmed_agent_keys(config_service: ConfigurationService, org_id: str) -> set[str]:
    """The keys of the org's confirmed agents, from one listing. A failed listing raises."""
    prefix = f"{CONFIRMATIONS_PREFIX}/{org_id}/"
    keys = await config_service.list_keys_in_directory(prefix)
    found: set[str] = set()
    for key in keys:
        # A store that keeps its keys in a namespace lists them as ``{namespace}/services/...``.
        at = key.find(prefix)
        if at < 0:
            continue
        rest = key[at + len(prefix):]
        if rest and "/" not in rest:
            found.add(rest)
    return found


async def forget(config_service: ConfigurationService, org_id: str, agent_key: str) -> None:
    """Drop an agent's confirmation, so a later agent or credential can never inherit it. Raises when the
    store may still hold it (an absent mark counts as dropped): ``delete_config`` reports a failure as False."""
    from app.config.configuration_service import delete_config_or_raise

    await delete_config_or_raise(config_service, confirmation_path(org_id, agent_key))
