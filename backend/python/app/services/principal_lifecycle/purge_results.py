"""Where the connectors service answers a user purge request; the Node janitor (``userPurge``) reads and deletes it."""

from __future__ import annotations

from typing import Any

from app.utils.time_conversion import get_epoch_timestamp_in_ms

# Under the janitor prefix: stored unencrypted and writable by this service on every key-value store.
RESULTS_PREFIX = "/services/janitor/userPurge/results/"


def user_result_key(org_id: str, user_id: str) -> str:
    return f"{RESULTS_PREFIX}{org_id}/{user_id}"


async def write_user(config_service: Any, org_id: str, user_id: str, result: dict[str, Any]) -> None:  # noqa: ANN401
    """Raises when the result could not be stored: the event is then redelivered."""
    value = {**result, "at": get_epoch_timestamp_in_ms()}
    if not await config_service.set_config(user_result_key(org_id, user_id), value, keep_in_cache=False):
        raise RuntimeError("the user purge result could not be stored")
