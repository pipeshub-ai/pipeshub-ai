"""The listed-authenticators marker: the users a connector's source was seen to list.

Kept per connector in the config store, one key per user under the connector's marker directory. A user it holds is
never linked to the account the connector signs in as, nor given its view, even after the source stops listing them.

One key per user, created only if absent, because the Python config store has no compare-and-set: a single list
rewritten by read-modify-write loses the entry of a writer that read it at the same time (the startup pass and a sync).
"""

from logging import Logger
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

LISTED_AUTHENTICATORS_KEY = "/services/connectors/{connector_id}/listedAuthenticators/"


def listed_authenticator_key(connector_id: str, user_key: str) -> str:
    """The config key that records ``user_key`` as listed by ``connector_id``."""
    return f"{LISTED_AUTHENTICATORS_KEY.format(connector_id=connector_id)}{user_key}"


async def read_listed_authenticators(config_service: "ConfigurationService", connector_id: str) -> list[str]:
    """The user keys the marker holds. Raises when it cannot be read: unreadable is not empty."""
    directory = LISTED_AUTHENTICATORS_KEY.format(connector_id=connector_id)
    keys = await config_service.list_keys_in_directory(directory)
    if not isinstance(keys, list):
        raise TypeError(f"expected a list of config keys, got {type(keys).__name__}")
    out: list[str] = []
    for key in keys:
        user_key = key[len(directory):] if isinstance(key, str) and key.startswith(directory) else ""
        if user_key.strip() and "/" not in user_key and user_key not in out:
            out.append(user_key)
    return out


async def add_listed_authenticator(
    config_service: "ConfigurationService", logger: Logger, connector_id: str, user_key: str,
) -> bool:
    """Record one user in the marker. Its own key, created if absent, so it neither needs the marker read nor can
    overwrite another writer's entry. A failed write is tried once more, then a warning. Never raises."""
    if not isinstance(user_key, str) or not user_key.strip() or "/" in user_key:
        logger.warning("Connector %s: a listed authenticator without a usable user key is not recorded", connector_id)
        return False
    error = ""
    for _ in range(2):
        try:
            # False: already recorded, by this writer or another one.
            await config_service.create_config_if_absent(listed_authenticator_key(connector_id, user_key), True)
            return True
        except Exception as e:
            error = type(e).__name__
    logger.warning(
        "Connector %s: could not record the listed authenticator; a later sync that no longer lists them "
        "may link them: %s", connector_id, error,
    )
    return False
