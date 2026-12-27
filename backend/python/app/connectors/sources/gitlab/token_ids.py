"""The GitLab accounts a connector's token has signed in as, remembered across runs with their addresses.

Before the creator's stand-in moved off it, the creator was linked under the token account's own GitLab id, so a
lookup by such an id may still answer a previous authenticator. An id is trusted for a user only when the user's
address is one GitLab returned for that account: on its member row this run, or from ``GET /user`` while the token
signed in as it, kept here because a later token may be shown no address for it at all.

One key per GitLab id, its value the folded addresses as a list. Writers merge by compare-and-set, so concurrent runs
keep each other's addresses. A value of ``true`` was written before addresses were kept and names none.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TYPE_CHECKING

from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Iterable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService

TOKEN_IDS_KEY = "/services/connectors/{connector_id}/gitlabTokenIds/"
_ATTEMPTS = 5
# Writers racing for one id wait a random part of a doubling pause, so they stop colliding; a writer that still loses
# every attempt is refused, and what waits on its address stays unresolved until the next run.
_PAUSE = 0.05


def fold_addresses(values: Iterable[object]) -> set[str]:
    return {v.strip().lower() for v in values if isinstance(v, str) and v.strip()}


def _addresses_of(value: object) -> set[str]:
    return fold_addresses(value) if isinstance(value, list) else set()


async def remember_token_id(
    config_service: ConfigurationService, logger: Logger, connector_id: str, gitlab_id: str,
    addresses: Iterable[str] = (),
) -> bool:
    """Record a GitLab id the token signs in as, with the addresses GitLab returned for it, merged into what is stored.
    A write lost to another writer is read and merged again; a failure is logged. Never raises. True when stored."""
    if not gitlab_id or "/" in gitlab_id:
        return False
    key = f"{TOKEN_IDS_KEY.format(connector_id=connector_id)}{gitlab_id}"
    wanted = fold_addresses(addresses)
    error: Exception | None = None
    for attempt in range(_ATTEMPTS):
        if attempt:
            await asyncio.sleep(random.uniform(0, _PAUSE * 2 ** attempt))
        try:
            stored = await config_service.get_config(key, use_cache=False, raise_on_error=True)
            merged = _addresses_of(stored) | wanted
            if isinstance(stored, list) and merged == _addresses_of(stored):
                return True
            if await config_service.compare_and_set_config(key, stored, sorted(merged)):
                return True
        except Exception as e:
            error = e
    if error is None:
        log_event(logger, "gitlab.token_ids.remember_failed", level=logging.WARNING, connector_id=connector_id,
                  outcome="contention")
    else:
        log_failure(logger, "gitlab.token_ids.remember_failed", error, level=logging.WARNING,
                    include_error_text=False, connector_id=connector_id)
    return False


async def read_token_ids(config_service: ConfigurationService, connector_id: str) -> dict[str, set[str]]:
    """Every GitLab id remembered for the connector, with its addresses. Raises when they cannot be read: unreadable
    is not none."""
    directory = TOKEN_IDS_KEY.format(connector_id=connector_id)
    keys = await config_service.list_keys_in_directory(directory)
    if not isinstance(keys, list):
        raise TypeError(f"expected a list of config keys, got {type(keys).__name__}")
    out: dict[str, set[str]] = {}
    for key in keys:
        if not isinstance(key, str) or not key.startswith(directory):
            continue
        gitlab_id = key[len(directory):]
        if not gitlab_id.strip() or "/" in gitlab_id:
            continue
        out[gitlab_id] = _addresses_of(await config_service.get_config(key, use_cache=False, raise_on_error=True))
    return out
