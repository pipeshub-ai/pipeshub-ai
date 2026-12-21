"""Whether an admin has confirmed a service account agent's tools.

A service account agent's tools run with one stored credential for everyone who uses the agent, so a tool that
lists people, members, groups, sharees, roles or access requests (``people=enumerate``) shows each of them
what the credential's account can see. Such a tool runs on a shared credential only once an org admin has
confirmed the agent: by its confirm action, by saving a change to its tools, or by creating it. Agents saved
before this rule have no confirmation, whoever set them up.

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


async def confirm(
    config_service: ConfigurationService, org_id: str, agent_key: str, user_id: str, *, reason: str,
) -> dict[str, Any]:
    """Record that an admin (``user_id``) confirmed the agent's tools; raises when the store does not keep it.
    ``reason`` (``confirm``, ``tool_edit``, ``create``) goes on the log line only."""
    record = {"confirmedBy": user_id, "confirmedAt": get_epoch_timestamp_in_ms()}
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
    """Drop a deleted agent's confirmation, so a later agent can never inherit it."""
    await config_service.delete_config(confirmation_path(org_id, agent_key))
