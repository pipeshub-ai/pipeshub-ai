"""Whether an admin has confirmed a service account agent's tools.

A service account agent's tools run with one stored credential for everyone who uses the agent, so a tool that
lists people, members, groups, sharees, roles or access requests (``people=enumerate``) shows each of them
what the credential's account can see. Such a tool runs on a shared credential only once an org admin has
confirmed the agent, by its confirm action or by saving a change to its tools. Agents saved before this rule
have no confirmation, whoever set them up.

A confirmation covers the tools the agent selected when the admin confirmed it (``tools``: builder tool names
by normalized toolset name) on the toolset instances it used then (``instances``), each tool on the instance whose
entry selected it (``instanceTools``, by instance id), not the agent as a whole. A
run's definition can differ from the one confirmed (a published version older than the saved draft, or a list
an editor changed where editors may change it): a tool it selects that the admin did not see stays held, and so
does every tool of a toolset now bound to another instance, since that instance runs with another account.
Removing the agent's credentials drops the mark.

It also covers only the credentials the agent held then: each bound instance's ``credentialVersion``
(``credentials``), a stamp every route that sets an agent's credential writes with it and a token refresh keeps.
The gate compares it with the record the run's client was built from, so a credential set while a confirmation
was being given or retired is never covered by it, whatever order the two writes land in. A credential an org
admin set (``setByAdmin``, written with it) needs no match: the admin chose that account.

The mark is one config key per agent, ``/services/agent-tool-confirmations/{orgId}/{agentKey}``, so the admin
list of agents waiting reads the org's confirmations in one listing. A read that fails raises: an outage is
never read as confirmed.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any, NamedTuple

from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

CONFIRMATIONS_PREFIX = "/services/agent-tool-confirmations"
CREDENTIAL_VERSION = "credentialVersion"


class CredentialAccount(NamedTuple):
    """What a stored credential record says about the account behind it, for the gate."""

    version: str
    set_by_admin: bool


def new_credential_version() -> str:
    return uuid.uuid4().hex


def credential_account(record: object) -> CredentialAccount:
    """A record saved before credentials carried a version reads as ``""``, as a confirmation of it recorded."""
    if not isinstance(record, dict):
        return CredentialAccount("", False)
    return CredentialAccount(str(record.get(CREDENTIAL_VERSION) or ""), record.get("setByAdmin") is True)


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


def selected_instances(toolsets: object) -> dict[str, list[str]]:
    """The toolset instances an agent's toolset entries bind, by normalized toolset name (``""`` for an entry
    bound to none), in the form a confirmation keeps."""
    from app.agents.constants.toolset_constants import normalize_app_name

    bound: dict[str, set[str]] = {}
    for entry in toolsets if isinstance(toolsets, list | tuple) else []:
        if not isinstance(entry, dict):
            continue
        name = normalize_app_name(str(entry.get("name") or "").strip())
        if name:
            bound.setdefault(name, set()).add(str(entry.get("instanceId") or ""))
    return {name: sorted(ids) for name, ids in sorted(bound.items())}


def selected_instance_tools(toolsets: object) -> dict[str, list[str]]:
    """The tools each bound instance's entries select, by instance id, in the form a confirmation keeps: a tool is
    confirmed for the instance whose account runs it. Entries bound to no instance are left out."""
    picked: dict[str, set[str]] = {}
    for entry in toolsets if isinstance(toolsets, list | tuple) else []:
        if not isinstance(entry, dict) or not (instance_id := str(entry.get("instanceId") or "")):
            continue
        names = picked.setdefault(instance_id, set())
        for tool in entry.get("tools") or []:
            if isinstance(tool, dict) and isinstance(tool_name := tool.get("name"), str) and tool_name:
                names.add(tool_name)
    return {instance_id: sorted(names) for instance_id, names in sorted(picked.items())}


def confirmed_instance_tools(confirmation: dict[str, Any] | None) -> dict[str, frozenset[str]]:
    """The tools a confirmation covers on each instance; none for one recorded without them."""
    return _confirmed(confirmation, "instanceTools")


def _confirmed(confirmation: dict[str, Any] | None, field: str) -> dict[str, frozenset[str]]:
    values = (confirmation or {}).get(field)
    if not isinstance(values, dict):
        return {}
    return {
        str(name): frozenset(v for v in names if isinstance(v, str))
        for name, names in values.items() if isinstance(names, list)
    }


def confirmed_tools(confirmation: dict[str, Any] | None, toolsets: object) -> dict[str, frozenset[str]]:
    """The tools a confirmation covers for an agent whose toolset entries are now ``toolsets``, by normalized
    toolset name: none for a missing or malformed one, and none of a toolset whose entries now bind an instance
    the confirmation did not."""
    instances = _confirmed(confirmation, "instances")
    return {
        name: tools for name, tools in _confirmed(confirmation, "tools").items()
        if set(selected_instances(toolsets).get(name, ())) <= instances.get(name, frozenset())
    }


def covers(confirmation: dict[str, Any] | None, toolsets: object) -> bool:
    """Whether ``confirmation`` covers every tool the agent's toolset entries select, on the instances they bind."""
    if confirmation is None:
        return False
    covered = confirmed_tools(confirmation, toolsets)
    paired = confirmed_instance_tools(confirmation)
    return all(
        set(names) <= covered.get(name, frozenset()) for name, names in selected_tools(toolsets).items()
    ) and all(
        set(names) <= paired.get(instance_id, frozenset())
        for instance_id, names in selected_instance_tools(toolsets).items()
    )


def admits_credential(
    confirmation: dict[str, Any] | None, instance_id: str | None, account: CredentialAccount | None,
) -> bool:
    """Whether ``confirmation`` covers the credential a client for ``instance_id`` was built with (``account``):
    one an admin set, or the version it recorded for that instance. No account or instance: not covered."""
    if confirmation is None or account is None or not instance_id:
        return False
    if account.set_by_admin:
        return True
    versions = confirmation.get("credentials")
    return isinstance(versions, dict) and versions.get(instance_id) == account.version


async def credential_versions(
    config_service: ConfigurationService, org_id: str, agent_key: str, toolsets: object,
) -> dict[str, str]:
    """The current credential version of each instance ``toolsets`` bind, for the agent (``""``: none set, or one
    set before credentials carried a version). A failed read raises."""
    from app.harness.credentials.legacy_records import legacy_records

    records = legacy_records(config_service)
    versions: dict[str, str] = {}
    for instance_id in sorted({i for ids in selected_instances(toolsets).values() for i in ids if i}):
        record = await records.load("toolset", org_id, instance_id, agent_key, raise_on_error=True)
        versions[instance_id] = credential_account(record).version
    return versions


async def covers_stored_credentials(
    config_service: ConfigurationService, org_id: str, agent_key: str, confirmation: dict[str, Any] | None,
    toolsets: object,
) -> bool:
    """Whether ``confirmation`` covers the credential the agent now holds on every instance ``toolsets`` bind, as
    the gate would judge it from the stored record (an admin set it, or it is the version recorded). What an admin
    is shown as confirmed must not be what a run then holds. A failed read raises."""
    from app.harness.credentials.legacy_records import legacy_records

    if confirmation is None:
        return False
    records = legacy_records(config_service)
    for instance_id in sorted({i for ids in selected_instances(toolsets).values() for i in ids if i}):
        record = await records.load("toolset", org_id, instance_id, agent_key, raise_on_error=True)
        if not admits_credential(confirmation, instance_id, credential_account(record)):
            return False
    return True


async def confirm(
    config_service: ConfigurationService, org_id: str, agent_key: str, user_id: str, *,
    toolsets: object, reason: str,
) -> dict[str, Any]:
    """Record that an admin (``user_id``) confirmed the tools ``toolsets`` select, with the credentials the agent
    holds on their instances now, replacing any earlier confirmation; raises when the store does not keep it, the
    stored confirmation changed after this one read the credentials (a credential change retired it, another admin
    confirmed), a credential was replaced after its version was read, or a credential cannot be read. ``reason``
    (``confirm``, ``tool_edit``) goes on the log line only."""
    from app.config.configuration_service import NO_CHANGE, update_config_changed

    path = confirmation_path(org_id, agent_key)
    before = await config_service.get_config(path, use_cache=False, raise_on_error=True)
    record = {
        "confirmedBy": user_id, "confirmedAt": get_epoch_timestamp_in_ms(), "tools": selected_tools(toolsets),
        "instances": selected_instances(toolsets),
        "instanceTools": selected_instance_tools(toolsets),
        "credentials": await credential_versions(config_service, org_id, agent_key, toolsets),
    }
    # The key is secret-bearing, so set_config may create it but never replace it: a second confirmation would
    # fail and leave the first one's tools in force. The record replaces only the confirmation that was stored when
    # its credentials were read: written over a newer one, it would undo that change unseen by this admin.
    if not await update_config_changed(
        config_service, path, lambda stored: record if stored == before else NO_CHANGE,
    ):
        raise ConfirmationNotSavedError("agent tool confirmation not saved")
    # A credential replaced after its version was read leaves a record the gate rejects: not a confirmation.
    if not await covers_stored_credentials(config_service, org_id, agent_key, record, toolsets):
        raise ConfirmationNotSavedError("agent credential changed while it was confirmed")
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


_FORGET_ATTEMPTS = 5


async def forget_unless_it_admits(
    config_service: ConfigurationService, org_id: str, agent_key: str, instance_id: str, account: CredentialAccount,
) -> bool:
    """Drop the agent's confirmation unless it covers ``account`` on ``instance_id``, judged on the stored record that
    is deleted: one an admin saves between the read and the delete is kept, and judged again. Answers whether one was
    dropped; raises when the store cannot answer or keeps losing to other writers (``ConfigConflict``)."""
    from app.config.configuration_service import ConfigConflict

    key = confirmation_path(org_id, agent_key)
    for _ in range(_FORGET_ATTEMPTS):
        snapshot = await config_service.read_config_for_update(key)
        stored = snapshot.value
        confirmation = stored if isinstance(stored, dict) and stored.get("confirmedAt") else None
        if confirmation is None or admits_credential(confirmation, instance_id, account):
            return False
        try:
            await config_service.delete_config_if_unchanged(key, snapshot)
        except ConfigConflict:
            continue
        log_event(logger, "agent.tools_confirmation_retired", agent_key=agent_key)
        return True
    raise ConfigConflict(key)


async def forget(config_service: ConfigurationService, org_id: str, agent_key: str) -> None:
    """Drop an agent's confirmation, so a later agent or credential can never inherit it. Raises when the
    store may still hold it (an absent mark counts as dropped): ``delete_config`` reports a failure as False."""
    from app.config.configuration_service import delete_config_or_raise

    await delete_config_or_raise(config_service, confirmation_path(org_id, agent_key))
