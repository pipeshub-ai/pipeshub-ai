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
from app.config.configuration_service import delete_config_or_raise
from app.core.org_context import org_of
from app.utils import error_class

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.token_service.mcp_token_refresh_service import (
        MCPTokenRefreshService,
    )

logger = logging.getLogger(__name__)

_CREDENTIALS_PREFIX = f"{MCP_ROOT}/credentials/"

__all__ = [
    "credential_has_instance",
    "delete_instance_data",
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


async def _delete(config_service: ConfigurationService, key: str, removed: list[str]) -> None:
    try:
        await config_service.delete_config(key)
        removed.append(key)
    except Exception as e:
        logger.warning(f"Could not delete MCP key {key}: {e}")


async def _list(config_service: ConfigurationService, prefix: str) -> list[str]:
    try:
        return list(await config_service.list_keys_in_directory(prefix))
    except Exception as e:
        logger.warning(f"Could not list MCP keys to remove: {e}")
        return []


async def purge_instance_credentials(
    config_service: ConfigurationService, instance: dict[str, Any], *, user_id: str | None = None,
) -> list[str]:
    """Every user's and agent's credentials for the instance, every user's own tool rules for it,
    its shared DCR client and any
    authorization still in flight; with ``CONTROL_PLANE_CREDENTIALS`` on, every binding made on it is
    revoked too (audited as ``user_id``). The admin's static OAuth app config is kept.

    Not best-effort: raises when anything may still be stored (a listing that failed, a delete the
    store refused, a revoke the binder did not confirm), after trying everything, so a new target is
    never saved next to the old one's secrets.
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
    for key in await listed(rules_prefix):
        # /services/mcp/user-tool-rules/{userId}/{instanceId}
        parts = key[len(rules_prefix):].strip("/").split("/") if key.startswith(rules_prefix) else []
        if len(parts) == 2 and parts[1] == instance_id:
            keys.append(key)
    for key in await listed(get_mcp_oauth_states_prefix()):
        try:
            state = await config_service.get_config(key, default=None, raise_on_error=True)
        except Exception:
            # Unreadable (any org's): no callback can use it either, and skipping it could hide ours. A store
            # that is down fails its delete too, so the purge still raises.
            keys.append(key)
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


async def delete_instance_data(config_service: ConfigurationService, instance: dict[str, Any]) -> list[str]:
    """The instance record and everything stored for it."""
    removed: list[str] = []
    await _delete(config_service, mcp_service.instance_record_path(instance), removed)
    try:
        removed += await purge_instance_credentials(config_service, instance)
    except Exception as e:
        logger.warning(f"Could not remove every credential of MCP instance {instance['_id']}: {e}")
    await _delete(config_service, get_mcp_oauth_client_config_path(instance["_id"]), removed)
    await _delete(config_service, get_mcp_logo_path(instance["_id"]), removed)
    return removed


async def remove_owner_credentials(
    config_service: ConfigurationService, org_id: str, owner_id: str,
) -> list[str]:
    """`owner_id`'s credentials (a user's or a service-account agent's) on `org_id`'s servers,
    including the keys nested under them (a legacy per-owner DCR client). One listing of the
    credentials directory, filtered to this org's instances, so another org's data is never
    touched even if an id repeated."""
    org_instances = await mcp_service.load_org_instances(config_service, org_id)
    instance_ids = {i["_id"] for i in org_instances}
    # A shared credential saved before it had its own slot is everyone's, though it is stored at
    # its creator's path: removing a user must not sign the whole org out of that server.
    legacy_shared = {
        i["_id"] for i in org_instances
        if i.get("createdBy") == owner_id and mcp_service.uses_shared_credential(i)
        and not i.get(mcp_service.SHARED_CREDENTIAL_SLOT_MARKER)
    }
    instance_ids |= {
        i["_id"] for i in await mcp_service.load_user_instances(config_service, org_id, owner_id)
    }
    refresh_service = _refresh_service()
    removed: list[str] = []
    for key in await _list(config_service, _CREDENTIALS_PREFIX):
        # /services/mcp/credentials/{instanceId}/{ownerId}[/{sub}]
        parts = key[len(_CREDENTIALS_PREFIX):].strip("/").split("/")
        if len(parts) < 2 or parts[0] not in instance_ids or parts[1] != owner_id:
            continue
        if len(parts) == 2 and parts[0] in legacy_shared:
            continue
        if refresh_service and len(parts) == 2:
            refresh_service.cancel_refresh_task(key)
        await _delete(config_service, key, removed)
    return removed


async def remove_user_mcp_data(config_service: ConfigurationService, org_id: str, user_id: str) -> list[str]:
    """Everything of a deleted user's: their personal servers, their credentials on the org's
    and their own tool rules."""
    removed: list[str] = []
    for instance in await mcp_service.load_user_instances(config_service, org_id, user_id):
        removed += await delete_instance_data(config_service, instance)
    # Personal servers whose record was unreadable still leave keys under the user's prefix.
    for key in await _list(config_service, get_mcp_user_instances_prefix(org_id, user_id)):
        await _delete(config_service, key, removed)
    removed += await remove_owner_credentials(config_service, org_id, user_id)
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
    except Exception as e:
        logger.debug(f"Could not tell whether the server of {credential_path} exists: {e}")
        return None
    return isinstance(personal, dict)


async def remove_org_mcp_data(config_service: ConfigurationService, org_id: str) -> list[str]:
    """Every MCP server of a deleted organization, org-wide and personal, with all their data."""
    removed: list[str] = []
    for instance in await mcp_service.load_org_instances(config_service, org_id):
        removed += await delete_instance_data(config_service, instance)
    for instance in await mcp_service.load_personal_instances_for_admin(config_service, org_id):
        removed += await delete_instance_data(config_service, instance)
    for key in await _list(config_service, get_mcp_org_user_instances_prefix(org_id)):
        await _delete(config_service, key, removed)
    return removed
