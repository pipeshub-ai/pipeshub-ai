"""Reads and writes API Toolset records in the config store. No business rules here.

Secrets are encrypted at rest by the store itself, like every other credential path.
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Optional

from pydantic import ValidationError

from app.agents.constants.api_toolset_constants import (
    SIGN_IN_STATE_TTL_SECONDS,
    get_credentials_path,
    get_credentials_prefix,
    get_instance_path,
    get_instances_prefix,
    get_oauth_client_path,
    get_oauth_state_claim_path,
    get_oauth_state_path,
    get_refresh_lock_path,
)
from app.agents.credential_target import purge_if_refused, stamp_if_unstamped
from app.agents.openapi.models import (
    ApiToolsetCredentials,
    ApiToolsetInstance,
    OAuthClient,
)
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    delete_config_or_raise,
    update_config_changed,
)
from app.config.secret_keys import attributed_to_org
from app.utils import error_class
from app.utils.cluster_refresh_lock import cluster_refresh_lock
from app.utils.concurrency import gather_with_concurrency
from app.utils.encryption.encryption_service import SecretUnavailable

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from app.agents.mcp.models import OAuthTokens
    from app.config.configuration_service import ConfigurationService
    from app.utils.cluster_refresh_lock import HeldLock

logger = logging.getLogger(__name__)

_READ_CONCURRENCY = 16


def _as_record(stored: Any) -> Any:  # noqa: ANN401
    """A stored instance as ``model_dump`` writes it, so a record saved before a field existed compares equal to its own read."""
    try:
        return ApiToolsetInstance.model_validate(stored).model_dump(by_alias=True, mode="json") if isinstance(stored, dict) else stored
    except ValidationError:
        return stored


class ApiToolsetStore:
    def __init__(self, config_service: ConfigurationService) -> None:
        self._config = config_service

    # -- instances ---------------------------------------------------------

    async def list_instances(self, org_id: str, *, skip_unreadable: bool = False) -> list[ApiToolsetInstance]:
        """``skip_unreadable``: a record that cannot be read is left out (logged) instead of failing the listing, for a
        removal of what is readable. Its key does not name its org, so it is never deleted on a guess."""
        async def read(key: str) -> Optional[ApiToolsetInstance]:
            try:
                return await self._read_instance(key)
            except SecretUnavailable:
                if not skip_unreadable:
                    raise
                logger.warning("Skipping the unreadable API toolset record at %s", key)
                return None

        keys = await self._config.list_keys_in_directory(get_instances_prefix())
        records = await gather_with_concurrency(_READ_CONCURRENCY, *[read(key) for key in keys])
        return sorted((r for r in records if r is not None and r.org_id == org_id), key=lambda r: r.name.lower())

    async def get_instance(self, org_id: str, instance_id: str) -> Optional[ApiToolsetInstance]:
        record = await self._read_instance(get_instance_path(instance_id))
        # Keys carry no org, so the record's own orgId decides who may see it.
        return record if record is not None and record.org_id == org_id else None

    async def save_instance(self, instance: ApiToolsetInstance, *, replaces: Optional[ApiToolsetInstance] = None) -> None:
        """Save an instance. ``replaces`` is the record an edit was read as: the edit is refused with ``ConfigConflict`` (409,
        nothing written) when the stored record changed since."""
        value = instance.model_dump(by_alias=True, mode="json")
        before = replaces.model_dump(by_alias=True, mode="json") if replaces is not None else None

        def save(current: Any) -> Any:  # noqa: ANN401
            if before is not None and _as_record(current) != before:
                raise ConfigConflict(get_instance_path(instance.id))
            return value

        if not await self._config.update_config(get_instance_path(instance.id), save):
            raise RuntimeError("The toolset could not be saved")

    async def check_unchanged(self, instance: ApiToolsetInstance) -> None:
        """``ConfigConflict`` (409) when the stored record is no longer ``instance`` (what an edit was read as)."""
        stored = await self._config.get_config(get_instance_path(instance.id), default=None, use_cache=False)
        if _as_record(stored) != instance.model_dump(by_alias=True, mode="json"):
            raise ConfigConflict(get_instance_path(instance.id))

    async def delete_instance(self, instance_id: str) -> None:
        """The instance, every credential for it and its OAuth app; raises when any may still be stored. The record
        goes last, so the delete can be sent again (a record whose delete reply was lost may already be gone)."""
        await self.delete_instance_credentials(instance_id)
        await delete_config_or_raise(self._config, get_oauth_client_path(instance_id))
        await delete_config_or_raise(self._config, get_instance_path(instance_id))

    async def _read_instance(self, key: str) -> Optional[ApiToolsetInstance]:
        data = await self._config.get_config(key, default=None, use_cache=False)
        if not isinstance(data, dict):
            return None
        try:
            return ApiToolsetInstance.model_validate(data)
        except ValidationError:
            logger.warning("Skipping unreadable API toolset record at %s", key)
            return None

    # -- credentials -------------------------------------------------------

    async def get_credentials(self, instance_id: str, owner_id: str) -> Optional[ApiToolsetCredentials]:
        data = await self._config.get_config(get_credentials_path(instance_id, owner_id), default=None, use_cache=False)
        return ApiToolsetCredentials.model_validate(data) if isinstance(data, dict) else None

    async def stamp_credentials_target(self, instance_id: str, owner_id: str, fingerprint: str) -> None:
        await stamp_if_unstamped(self._config, get_credentials_path(instance_id, owner_id), fingerprint)

    async def purge_credentials_if_refused(self, instance_id: str, owner_id: str, fingerprint: str) -> None:
        await purge_if_refused(self._config, get_credentials_path(instance_id, owner_id), fingerprint)

    async def save_credentials(
        self, instance_id: str, owner_id: str, credentials: ApiToolsetCredentials, *, replaces: Optional[OAuthTokens] = None,
    ) -> bool:
        """Save the credentials; False when ``replaces`` (the tokens a refresh started from) is given and the stored ones
        are no longer those: a credential removed meanwhile is not restored and a newer sign-in is not overwritten."""
        path = get_credentials_path(instance_id, owner_id)
        if replaces is None and credentials.target_fingerprint is None:
            # New credentials: for the target the toolset has now. A refresh keeps the stored ones' stamp (below).
            instance = await self._read_instance(get_instance_path(instance_id))
            if instance is not None:
                from app.agents.openapi.service import (
                    current_target_fingerprint,  # service imports this module
                )

                credentials = credentials.model_copy(update={
                    "target_fingerprint": await current_target_fingerprint(self, instance),
                    "connected_at": int(time.time() * 1000),
                })
        value = credentials.model_dump(by_alias=True, mode="json", exclude_none=True)

        def save(current: Any) -> Any:  # noqa: ANN401
            if replaces is not None:
                stored = ApiToolsetCredentials.model_validate(current).oauth if isinstance(current, dict) else None
                if stored is None or (stored.access_token, stored.refresh_token) != (replaces.access_token, replaces.refresh_token):
                    return NO_CHANGE
                return {**value, **{k: current[k] for k in ("targetFingerprint", "connectedAt") if current.get(k) is not None}}
            return value

        if not await update_config_changed(self._config, path, save):
            if replaces is None:
                raise RuntimeError("The credentials could not be saved")
            return False
        return True

    def refresh_lock(self, instance_id: str, owner_id: str) -> AbstractAsyncContextManager[HeldLock]:
        """Held while one process renews the credential's OAuth token, so no two spend one refresh token."""
        return cluster_refresh_lock(self._config, get_refresh_lock_path(instance_id, owner_id))

    async def delete_credentials(self, instance_id: str, owner_id: str) -> None:
        """Raises when the credential may still be stored. Under the refresh lock, so a renewal that read it cannot store
        it back after the delete."""
        async with self.refresh_lock(instance_id, owner_id):
            await delete_config_or_raise(self._config, get_credentials_path(instance_id, owner_id))

    async def remove_org(self, org_id: str, *, sole_org: bool = False) -> int:
        """Every toolset of a deleted org, with its credentials, the rest too when one fails. Returns how many toolsets
        went. ``sole_org``: the install has no other org, so every unscoped record is this one's (see ``attributed_to_org``)."""
        ids = [instance.id for instance in await self.list_instances(org_id, skip_unreadable=True)]
        # What else is listed is unreadable or another org's: it goes only when its key attributes it to this org.
        for key in await self._config.list_keys_in_directory(get_instances_prefix()):
            instance_id = key.rstrip("/").rsplit("/", 1)[-1]
            if instance_id in ids:
                continue
            if attributed_to_org(key, org_id, sole_org=sole_org):
                ids.append(instance_id)
            else:
                logger.warning("Kept the API toolset record at %s: its key does not name the deleted organization", key)
        await error_class.attempt_each(ids, self.delete_instance, "toolsets")
        return len(ids)

    async def remove_owner(self, org_id: str, owner_id: str) -> int:
        """A deleted user's credentials for every toolset of their org, the rest too when one fails. Returns how many
        went."""
        instances = await self.list_instances(org_id, skip_unreadable=True)
        await error_class.attempt_each(
            [instance.id for instance in instances],
            lambda instance_id: self.delete_credentials(instance_id, owner_id),
            "toolsets",
        )
        return len(instances)

    async def delete_instance_credentials(self, instance_id: str) -> None:
        """Every user's and the shared credential for one instance, the rest too when one fails; raises when any may
        still be stored."""
        keys = await self._config.list_keys_in_directory(get_credentials_prefix(instance_id))
        await error_class.attempt_each(
            keys, lambda key: self.delete_credentials(instance_id, key.rsplit("/", 1)[-1]), "credentials",
        )

    # -- OAuth app and sign-in state ----------------------------------------

    async def get_oauth_client(self, instance_id: str) -> Optional[OAuthClient]:
        data = await self._config.get_config(get_oauth_client_path(instance_id), default=None, use_cache=False)
        return OAuthClient.model_validate(data) if isinstance(data, dict) else None

    async def save_oauth_client(self, instance_id: str, client: OAuthClient) -> None:
        if not await self._config.update_config(get_oauth_client_path(instance_id), lambda _current: client.model_dump(by_alias=True)):
            raise RuntimeError("The OAuth app could not be saved")

    async def save_sign_in_state(self, state: str, record: dict[str, Any]) -> None:
        await self._config.set_config(get_oauth_state_path(state), record, ttl_seconds=SIGN_IN_STATE_TTL_SECONDS)

    async def get_sign_in_state(self, state: str) -> Optional[dict[str, Any]]:
        record = await self._config.get_config(get_oauth_state_path(state), default=None, use_cache=False)
        return record if isinstance(record, dict) else None

    async def claim_sign_in_state(self, state: str) -> bool:
        """True for the first caller only, so a sign-in completes once."""
        if not await self._config.create_config_if_absent(
            get_oauth_state_claim_path(state), {"claimed": True}, ttl_seconds=SIGN_IN_STATE_TTL_SECONDS,
        ):
            return False
        await self._config.delete_config(get_oauth_state_path(state))
        return True
