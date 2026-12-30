"""Removing MCP data when what it belongs to goes away: a server instance, a user, an agent or
an organization.

Every function is best-effort: a delete that fails is logged and the rest still run, because the
caller has usually already committed the change that made the data stale (the user, agent or org
is gone) and has nothing to roll back. Each returns the keys it removed. The exception is
`purge_instance_credentials`, which raises: its caller is about to save a new target.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.agents.constants.mcp_server_constants import (
    MCP_ROOT,
    get_mcp_instance_credentials_prefix,
    get_mcp_instance_path,
    get_mcp_instances_prefix,
    get_mcp_logo_path,
    get_mcp_oauth_client_config_path,
    get_mcp_oauth_states_prefix,
    get_mcp_org_user_instances_prefix,
    get_mcp_shared_dcr_client_path,
    get_mcp_user_instance_path,
    get_mcp_user_instances_prefix,
    get_mcp_user_tool_rules_prefix,
)
from app.agents.mcp import service as mcp_service
from app.config.configuration_service import NO_CHANGE, delete_config_or_raise
from app.config.secret_keys import attributed_to_org
from app.core.org_context import org_of
from app.utils import error_class
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.token_service.mcp_token_refresh_service import (
        MCPTokenRefreshService,
    )

logger = logging.getLogger(__name__)

_CREDENTIALS_PREFIX = f"{MCP_ROOT}/credentials/"

__all__ = [
    "credential_has_instance",
    "delete_instance_data",
    "delete_unreadable_instances",
    "purge_instance_credentials",
    "remove_org_mcp_data",
    "remove_owner_credentials",
    "remove_user_mcp_data",
]


def _refresh_service() -> "MCPTokenRefreshService | None":
    """The connectors service's token refresher, when this process runs one."""
    try:
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )

        return startup_service.get_mcp_token_refresh_service()
    except Exception:
        return None


async def _delete(config_service: ConfigurationService, key: str, removed: list[str]) -> bool:
    """Whether the store said it deleted `key`: False also for a key that was already absent."""
    try:
        deleted = await config_service.delete_config(key)
        removed.append(key)
        return bool(deleted)
    except Exception as e:
        logger.warning(f"Could not delete MCP key {key}: {error_text(e)}")
        return False


async def _list(config_service: ConfigurationService, prefix: str) -> list[str]:
    try:
        return list(await config_service.list_keys_in_directory(prefix))
    except Exception as e:
        logger.warning(f"Could not list MCP keys to remove: {error_text(e)}")
        return []


async def purge_instance_credentials(
    config_service: ConfigurationService, instance: dict[str, Any], *, user_id: str | None = None,
    new_target: bool = False,
) -> list[str]:
    """Every user's and agent's credentials for the instance, every user's own tool rules for it,
    its shared DCR client and any
    authorization still in flight; with ``CONTROL_PLANE_CREDENTIALS`` on, every binding made on it is
    revoked too (audited as ``user_id``). The admin's static OAuth app config is kept.

    ``new_target``: the server stays and only where it connects changed. Each user's own rules for it then keep
    their Ask and Block, and lose their Allows: those approved the old target's tools, which a new target may
    answer to by the same names.

    Not best-effort: raises when anything may still be stored (a listing that failed, a delete the
    store refused, a revoke the binder did not confirm, an Allow that could not be dropped), after trying
    everything, so a new target is never saved next to the old one's secrets or approvals.
    """
    from app.harness.credentials.legacy_records import legacy_records

    instance_id = instance["_id"]
    refresh_service = _refresh_service()
    if refresh_service:
        refresh_service.cancel_refresh_tasks_for_instance(instance_id)

    failures: list[Exception] = []

    async def listed(prefix: str) -> list[str]:
        try:
            return list(await config_service.list_keys_in_directory(prefix))
        except Exception as e:
            # Still delete what was found, then raise: a server delete has already dropped the record, so
            # nothing could reach these keys later.
            failures.append(e)
            return []

    keys = await listed(get_mcp_instance_credentials_prefix(instance_id))
    keys.append(get_mcp_shared_dcr_client_path(instance_id))
    rules_prefix = get_mcp_user_tool_rules_prefix()
    rule_keys: list[str] = []
    for key in await listed(rules_prefix):
        # /services/mcp/user-tool-rules/{userId}/{instanceId}
        parts = key[len(rules_prefix):].strip("/").split("/") if key.startswith(rules_prefix) else []
        if len(parts) == 2 and parts[1] == instance_id:
            rule_keys.append(key)
    if new_target:
        try:
            await error_class.attempt_each(rule_keys, lambda key: _drop_allows(config_service, key), "MCP tool rules")
        except Exception as e:
            failures.append(e)
    else:
        keys += rule_keys
    for key in await listed(get_mcp_oauth_states_prefix()):
        try:
            state = await config_service.get_config(key, default=None, raise_on_error=True)
        except SecretUnavailable:
            # Encrypted under another SECRET_KEY: the callback cannot read it either, so no sign-in can finish with it;
            # left alone, it expires on its own (SIGN_IN_STATE_TTL_SECONDS).
            continue
        except Exception as e:
            # Unreadable: whose sign-in it is cannot be told, so it is left alone (it expires on its own,
            # SIGN_IN_STATE_TTL_SECONDS), and the purge raises so the change is tried again rather than saved
            # next to a sign-in that may still be this server's.
            failures.append(e)
            continue
        if isinstance(state, dict) and state.get("instanceId") == instance_id:
            keys.append(key)
    try:
        await error_class.attempt_each(keys, lambda key: delete_config_or_raise(config_service, key), "MCP credentials")
    except Exception as e:
        failures.append(e)
    # Last, and even when a delete failed: with the sign-in states gone no new sign-in for the old target can start,
    # and one that was saved before this point is revoked here.
    try:
        await legacy_records(config_service).revoke_instance(org_of(instance) or "", instance_id, user_id=user_id)
    except Exception as e:
        failures.append(e)
    if failures:
        raise error_class.first_to_raise(failures)
    return keys


class _NotRules(Exception):
    """A stored rules record without a rules map: it reads as no rules."""


def _without_allows(current: Any) -> Any:  # noqa: ANN401
    if current is None:
        return NO_CHANGE
    tools = current.get("tools") if isinstance(current, dict) else None
    if not isinstance(tools, dict):
        raise _NotRules
    kept = {name: rule for name, rule in tools.items() if rule != "allow"}
    if len(kept) == len(tools):
        return NO_CHANGE
    narrowed = {**current, "tools": kept}
    if isinstance(current.get("revision"), int):
        # A form saves only over the revision it loaded (`tool_approvals._replace_rules`): one loaded before this
        # change reloads first instead of saving the dropped Allows back.
        narrowed["revision"] = current["revision"] + 1
    return narrowed


async def _drop_allows(config_service: ConfigurationService, key: str) -> None:
    """A person's own rules after their server's target changed: Ask and Block stay, Allows go. A record that can't
    be read as rules goes whole, as before targets kept rules: it could hold an Allow, and it reads as none."""
    try:
        await config_service.update_config(key, _without_allows, keep_in_cache=False)
    except (_NotRules, SecretUnavailable):
        await delete_config_or_raise(config_service, key)


async def delete_unreadable_instances(
    config_service: ConfigurationService,
    org_id: str,
    agents_using: Callable[[str], Awaitable[list[dict[str, str]]]],
) -> list[dict[str, Any]]:
    """Explicit recovery after a lost SECRET_KEY: `org_id`'s MCP server records (org-wide and every user's personal
    ones) that could not be read and are now deleted, with what is stored for them, each as
    ``{"instanceId", "referencingAgents": [{"id", "name"}]}``.

    Each record goes through `delete_unreadable_config`: only under this request's replace-unreadable grant, by one
    compare-and-delete against its unreadable bytes (409 on a concurrent change), audited. The ordinary delete's "in use
    by agents" refusal does not apply (those agents cannot use an unreadable record either); instead `agents_using`
    names the org's agents that reference it, before it is deleted, for the answer and the audit event. If that lookup
    fails the record is kept. A readable record is left alone. A listing failure raises, so the admin is never told
    nothing was unreadable when it was not checked.
    """
    keys = [
        *await config_service.list_keys_in_directory(get_mcp_instances_prefix()),
        *await config_service.list_keys_in_directory(get_mcp_org_user_instances_prefix(org_id)),
    ]
    deleted: list[dict[str, Any]] = []
    for key in keys:
        entry = await _delete_unreadable_instance(config_service, key, agents_using, org_id)
        if entry is not None:
            deleted.append(entry)
    return deleted


async def _delete_unreadable_instance(
    config_service: ConfigurationService,
    key: str,
    agents_using: Callable[[str], Awaitable[list[dict[str, str]]]],
    org_id: str,
) -> dict[str, Any] | None:
    instance_id = key.rstrip("/").rsplit("/", 1)[-1]
    agents: list[dict[str, str]] = []

    async def impact() -> dict[str, Any]:
        agents.extend(await agents_using(instance_id))
        return {"instance_id": instance_id, "referencing_agents": agents}

    if not await config_service.delete_unreadable_config(key, impact=impact):
        return None
    # Before the purge, which raises when a credential may be left: the layer's rules still go then.
    await _forget_extra_rules(config_service, instance_id)
    await purge_instance_credentials(config_service, {"_id": instance_id, "orgId": org_id})
    await _delete(config_service, get_mcp_oauth_client_config_path(instance_id), [])
    return {"instanceId": instance_id, "referencingAgents": agents}


async def delete_instance_data(config_service: ConfigurationService, instance: dict[str, Any]) -> list[str]:
    """The instance record and everything stored for it."""
    return await _delete_instance_keys(config_service, mcp_service.instance_record_path(instance), instance)


async def _delete_instance_keys(config_service: ConfigurationService, record_key: str, instance: dict[str, Any]) -> list[str]:
    """An instance's record (which need not be readable: a delete reads nothing) and everything stored for it.
    `instance` is the record, or for one that cannot be read its id and org."""
    instance_id = instance["_id"]
    removed: list[str] = []
    deleted = await _delete(config_service, record_key, removed)
    # Before the purge, which a stopped request can cut short, while a retried delete finds no record to start from.
    # A delete the store didn't confirm (the record already gone, or kept) is checked by reading the record.
    await _forget_extra_rules(config_service, instance_id, record_key=None if deleted else record_key)
    try:
        removed += await purge_instance_credentials(config_service, instance)
    except Exception as e:
        logger.warning(f"Could not remove every credential of MCP instance {instance_id}: {error_text(e)}")
    await _delete(config_service, get_mcp_oauth_client_config_path(instance_id), removed)
    await _delete(config_service, get_mcp_logo_path(instance_id), removed)
    return removed


async def _gone(config_service: ConfigurationService, key: str) -> bool:
    """Whether `key` is absent now; a read that fails (an unreadable record included) is not proof of that."""
    try:
        return await config_service.get_config(key, use_cache=False, keep_in_cache=False, raise_on_error=True) is None
    except Exception as e:
        logger.warning(f"Could not tell whether MCP key {key} is gone: {error_text(e)}")
        return False


async def _forget_extra_rules(
    config_service: ConfigurationService, instance_id: str, *, record_key: str | None = None,
) -> None:
    """`record_key`: forget only once a read finds that record gone; a server whose delete failed keeps its rules."""
    # Imported here: tool_approvals pulls in the agent loop, which this module's importers don't need.
    from app.agents.agent_loop.tool_approvals import mcp_tool_rule_layer

    extra = mcp_tool_rule_layer()
    if extra is not None and (record_key is None or await _gone(config_service, record_key)):
        try:
            await extra.forget(config_service, instance_id)
        except Exception as e:
            error_class.log_failure(
                logger, "mcp.instance_tool_rules_not_removed", e, level=logging.WARNING, mcp_server_id=instance_id,
            )


async def _remove_left_personal_records(
    config_service: ConfigurationService, prefix: str, removed: list[str], org_id: str,
) -> None:
    """Personal records still under `prefix` (a deleted user's or org's own path) after the readable ones went: the
    unreadable ones. They are deleted with their credentials, since their path names their owner."""
    for key in await _list(config_service, prefix):
        if key not in removed:
            removed += await _delete_instance_keys(config_service, key, {"_id": key.rstrip("/").rsplit("/", 1)[-1], "orgId": org_id})


async def remove_owner_credentials(
    config_service: ConfigurationService, org_id: str, owner_id: str,
) -> list[str]:
    """`owner_id`'s credentials (a user's or a service-account agent's) on `org_id`'s servers,
    including the keys nested under them (a legacy per-owner DCR client). One listing of the
    credentials directory, filtered to this org's instances, so another org's data is never
    touched even if an id repeated."""
    # An unreadable org-wide record is skipped (its key does not name its org); the owner's personal ones are under
    # their own path, so every key there counts.
    instance_ids = {
        i["_id"] for i in await mcp_service.load_org_instances(config_service, org_id, skip_unreadable=True)
    }
    instance_ids |= {
        key.rstrip("/").rsplit("/", 1)[-1]
        for key in await _list(config_service, get_mcp_user_instances_prefix(org_id, owner_id))
    }
    refresh_service = _refresh_service()
    removed: list[str] = []
    for key in await _list(config_service, _CREDENTIALS_PREFIX):
        # /services/mcp/credentials/{instanceId}/{ownerId}[/{sub}]
        parts = key[len(_CREDENTIALS_PREFIX):].strip("/").split("/")
        if len(parts) < 2 or parts[0] not in instance_ids or parts[1] != owner_id:
            continue
        if refresh_service and len(parts) == 2:
            refresh_service.cancel_refresh_task(key)
        await _delete(config_service, key, removed)
    return removed


async def remove_user_mcp_data(config_service: ConfigurationService, org_id: str, user_id: str) -> list[str]:
    """Everything of a deleted user's: their personal servers, their credentials on the org's
    and their own tool rules."""
    removed: list[str] = []
    # The user's credentials first: it lists their personal servers, which go next.
    removed += await remove_owner_credentials(config_service, org_id, user_id)
    for instance in await mcp_service.load_user_instances(config_service, org_id, user_id, skip_unreadable=True):
        removed += await delete_instance_data(config_service, instance)
    await _remove_left_personal_records(config_service, get_mcp_user_instances_prefix(org_id, user_id), removed, org_id)
    if user_id and "/" not in user_id:
        rules_prefix = get_mcp_user_tool_rules_prefix(user_id)
        for key in await _list(config_service, rules_prefix):
            if key.startswith(rules_prefix):
                await _delete(config_service, key, removed)
    return removed


async def credential_has_instance(config_service: ConfigurationService, credential_path: str) -> bool | None:
    """Whether the server a credential at `/services/mcp/credentials/{instanceId}/{ownerId}`
    belongs to still exists: True, False, or None when that can't be told (a store error, or a
    record too old to name its org). Only a definite False may lead to deleting anything."""
    parts = credential_path[len(_CREDENTIALS_PREFIX):].strip("/").split("/") if credential_path.startswith(_CREDENTIALS_PREFIX) else []
    if len(parts) != 2:
        return None
    instance_id, owner_id = parts
    try:
        if isinstance(await config_service.get_config(get_mcp_instance_path(instance_id), raise_on_error=True), dict):
            return True
        record = await config_service.get_config(credential_path, raise_on_error=True)
        org_id = record.get("orgId") if isinstance(record, dict) else None
        if not org_id:
            return None
        personal = await config_service.get_config(
            get_mcp_user_instance_path(org_id, owner_id, instance_id), raise_on_error=True,
        )
    except SecretUnavailable:
        raise
    except Exception as e:
        logger.debug(f"Could not tell whether the server of {credential_path} exists: {error_text(e)}")
        return None
    return isinstance(personal, dict)


async def remove_org_mcp_data(config_service: ConfigurationService, org_id: str, *, sole_org: bool = False) -> list[str]:
    """Every MCP server of a deleted organization, org-wide and personal, with all their data. `sole_org`: the
    install has no other organisation, so every unscoped org-wide record is this one's (see `attributed_to_org`)."""
    removed: list[str] = []
    for instance in await mcp_service.load_org_instances(config_service, org_id, skip_unreadable=True):
        removed += await delete_instance_data(config_service, instance)
    # What is still listed is unreadable or another org's: it goes only when its key attributes it to this org.
    for key in await _list(config_service, get_mcp_instances_prefix()):
        if attributed_to_org(key, org_id, sole_org=sole_org):
            removed += await _delete_instance_keys(config_service, key, {"_id": key.rstrip("/").rsplit("/", 1)[-1], "orgId": org_id})
        else:
            logger.warning(f"Kept the MCP server record at {key}: its key does not name the deleted organization")
    for instance in await mcp_service.load_personal_instances_for_admin(config_service, org_id, skip_unreadable=True):
        removed += await delete_instance_data(config_service, instance)
    await _remove_left_personal_records(config_service, get_mcp_org_user_instances_prefix(org_id), removed, org_id)
    return removed
