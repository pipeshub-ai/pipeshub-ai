"""Where the connectors service answers a user or org purge request; the Node janitor (``userPurge``, ``orgPurge``)
reads and deletes it.

Under the janitor's own prefix: install-wide, stored as written, and writable by this service on every key-value store,
outside the org's own settings, which an org purge erases.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import ConfigConflict
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

RESULTS_PREFIX = "/services/janitor/userPurge/results/"
ORG_RESULTS_PREFIX = "/services/janitor/orgPurge/results/"
# Node writes it before it asks for a live pass and removes it once the org is erased.
ORG_REQUESTED_PREFIX = "/services/janitor/orgPurge/requested/"


def user_result_key(org_id: str, user_id: str) -> str:
    return f"{RESULTS_PREFIX}{org_id}/{user_id}"


def org_result_key(org_id: str) -> str:
    return f"{ORG_RESULTS_PREFIX}{org_id}"


def org_requested_key(org_id: str) -> str:
    return f"{ORG_REQUESTED_PREFIX}{org_id}"


async def org_purge_requested(config_service: ConfigurationService, org_id: str) -> bool:
    return await config_service.get_config(org_requested_key(org_id), use_cache=False) is not None


async def _store(config_service: ConfigurationService, key: str, value: dict[str, Any], what: str) -> None:
    """Raises when the store refuses the write: the event is then redelivered instead of Node waiting for nothing."""
    try:
        stored = await config_service.update_config(key, lambda _current: value, keep_in_cache=False)
    except (ConnectionError, ConfigConflict) as e:
        raise RuntimeError(f"{what} was not stored") from e
    if not stored:
        raise RuntimeError(f"{what} was not stored")


async def write_user(config_service: ConfigurationService, org_id: str, user_id: str, result: dict[str, Any]) -> None:
    await _store(config_service, user_result_key(org_id, user_id), {**result, "at": get_epoch_timestamp_in_ms()},
                 "the user purge result")


async def write_org(config_service: ConfigurationService, org_id: str, result: dict[str, Any]) -> None:
    await _store(config_service, org_result_key(org_id), result, f"the purge result of org {org_id}")
