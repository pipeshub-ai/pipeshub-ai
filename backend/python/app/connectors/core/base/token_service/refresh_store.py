"""Saving the credentials a refresh produced into the record they belong to."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigurationService,
    update_config_changed,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def stored_refresh_token(record: dict[str, Any]) -> str | None:
    """Where a connector, toolset or MCP record keeps the refresh token: ``credentials.refresh_token``."""
    stored = record.get("credentials")
    return stored.get("refresh_token") if isinstance(stored, dict) else None


def credentials_mutator(
    new_credentials: dict[str, Any],
    used_refresh_token: str | None,
    extra: dict[str, Any] | None = None,
    refresh_token_of: Callable[[dict[str, Any]], str | None] = stored_refresh_token,
) -> Callable[[Any], Any]:
    """The ``update_config`` mutator that applies a refresh's new credentials to the record as stored.

    Applied only while the stored value is a record whose credentials still hold the refresh token this refresh used:
    a record removed meanwhile (a disconnect) is not created again, and a newer sign-in is not overwritten. Otherwise
    ``NO_CHANGE``. The other fields of the record are the stored ones, never an earlier read's."""

    def apply(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict):
            return NO_CHANGE
        if refresh_token_of(current) != used_refresh_token:
            return NO_CHANGE
        return {**current, **(extra or {}), "credentials": new_credentials}

    return apply


def credentials_match(stored: Any, new_credentials: dict[str, Any]) -> bool:  # noqa: ANN401
    return (
        isinstance(stored, dict)
        and stored.get("access_token") == new_credentials.get("access_token")
        and stored.get("refresh_token") == new_credentials.get("refresh_token")
    )


async def store_refreshed_credentials(
    kv: ConfigurationService,
    key: str,
    new_credentials: dict[str, Any],
    used_refresh_token: str | None,
    extra: dict[str, Any] | None = None,
    refresh_token_of: Callable[[dict[str, Any]], str | None] = stored_refresh_token,
) -> str:
    """One guarded write of a refresh's credentials. Answers:

    * ``"stored"``: this call wrote them;
    * ``"already"``: nothing was written because the record already holds them (an earlier write of the same refresh);
    * ``"superseded"``: the record was removed, or holds another refresh token (a newer sign-in): nothing was written,
      and the refresh has not been stored;
    * ``"refused"``: the store did not take the write, so a retry may succeed.
    A store that cannot be reached raises."""
    latest = await kv.get_config(
        key, default=None, use_cache=False, raise_on_error=True
    )
    if isinstance(latest, dict) and credentials_match(
        latest.get("credentials"), new_credentials
    ):
        return "already"  # an earlier write of this refresh (the provider's own) holds them: no second write
    changed = await update_config_changed(
        kv,
        key,
        credentials_mutator(
            new_credentials, used_refresh_token, extra, refresh_token_of
        ),
    )
    if changed:
        return "stored"
    latest = await kv.get_config(
        key, default=None, use_cache=False, raise_on_error=True
    )
    if isinstance(latest, dict) and credentials_match(
        latest.get("credentials"), new_credentials
    ):
        return "already"
    if not isinstance(latest, dict) or refresh_token_of(latest) != used_refresh_token:
        return "superseded"
    return "refused"
