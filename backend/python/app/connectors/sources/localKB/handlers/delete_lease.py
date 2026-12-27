"""A hint that the delete of a knowledge base or a connector is running.

For a KB, the owner's delete and the storage-release finisher both run the same idempotent
cascade, so correctness never depends on this key. The finisher reads it only to
avoid starting a second copy of work that is already under way; a lost or stale
lease costs at most one extra pass or one TTL of delay.

A connector's delete event puts the connector back when it fails, so there the key also keeps the event and the
finisher apart (``hold_delete_lease``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from app.core.org_context import spawn_in_request
from app.utils.encryption.encryption_service import SecretUnavailable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from logging import Logger

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

LEASE_TTL_SECONDS = 120
# How the storage-release finisher signs its lease on a connector: a delete event waits its turn behind it.
FINISHER_OWNER = "delete-finisher:"
RENEW_SECONDS = 30.0


def lease_key(kb_id: str) -> str:
    return f"/services/connectors/{kb_id}/deleteLease"


async def lease_is_held(config_service: ConfigurationService, kb_id: str) -> bool:
    """Whether a delete of this KB renewed its lease within the TTL. A failed read
    answers True: the finisher then waits a tick instead of racing a live delete."""
    try:
        return await config_service.get_config(lease_key(kb_id), use_cache=False, raise_on_error=True) is not None
    except SecretUnavailable:
        raise
    except Exception as e:
        logger.warning("Delete lease not read; counted as held | connector=%s error=%s", kb_id, type(e).__name__)
        return True


async def finisher_holds(config_service: ConfigurationService, kb_id: str) -> bool:
    """Whether the storage-release finisher holds the lease. Raises when the store cannot answer."""
    holder = await config_service.get_config(lease_key(kb_id), use_cache=False, raise_on_error=True)
    return isinstance(holder, dict) and str(holder.get("owner") or "").startswith(FINISHER_OWNER)


async def _held_by_finisher(config_service: ConfigurationService, kb_id: str, logger: Logger) -> bool:
    try:
        return await finisher_holds(config_service, kb_id)
    except Exception as e:
        logger.warning("Holder of the delete lease not read; counted as the finisher | connector=%s error=%s", kb_id, type(e).__name__)
        return True


async def _another_holds(config_service: ConfigurationService, kb_id: str, owner: str) -> bool:
    """Whether the lease is another's now: this one was not renewed in time. Raises when the store cannot answer."""
    holder = await config_service.get_config(lease_key(kb_id), use_cache=False, raise_on_error=True)
    return isinstance(holder, dict) and holder.get("owner") != owner


@contextlib.asynccontextmanager
async def hold_delete_lease(
    config_service: ConfigurationService | None,
    kb_id: str,
    owner: str,
    logger: Logger,
    *,
    renew_seconds: float = RENEW_SECONDS,
    exclusive: bool = False,
) -> AsyncIterator[bool]:
    """Take (or overwrite) the lease and renew it while the body runs. Never raises.

    Yields whether the caller may go on. A finisher's lease is never overwritten, and with ``exclusive`` (the finisher
    itself) no lease is: a connector's delete event puts the connector back when it fails, so it and the finisher must
    not both be at work. A lease that is held by who cannot be read counts as the finisher's. Any other delete's lease is
    overwritten: a delete event that died leaves its own behind, and its redeliveries end before that expires. A store
    that does not take the lease stops only an ``exclusive`` caller; a delete event asks again (``finisher_holds``)
    before it puts the connector back. Only a lease this call took is renewed and removed, and only while it is still this
    call's: read, then written, so two holders can still cross within that moment; the graph delete itself is idempotent."""
    value = {"owner": owner, "startedAt": int(time.time() * 1000)}
    task: asyncio.Task | None = None
    taken = False
    if config_service is not None:
        try:
            if not await config_service.create_config_if_absent(lease_key(kb_id), value, ttl_seconds=LEASE_TTL_SECONDS):
                if exclusive or await _held_by_finisher(config_service, kb_id, logger):
                    yield False
                    return
                await config_service.set_config(lease_key(kb_id), value, ttl_seconds=LEASE_TTL_SECONDS)
            taken = True
        except Exception:
            logger.warning("Could not take the delete lease of KB %s", kb_id, exc_info=True)
            if exclusive:
                yield False
                return

        async def renew() -> None:
            while True:
                await asyncio.sleep(renew_seconds)
                try:
                    if await _another_holds(config_service, kb_id, owner):
                        logger.warning("Delete lease lost to another delete; no longer renewed | connector=%s", kb_id)
                        return
                    await config_service.set_config(lease_key(kb_id), value, ttl_seconds=LEASE_TTL_SECONDS)
                except Exception:
                    logger.warning("Could not renew the delete lease of KB %s", kb_id, exc_info=True)

        if taken:
            task = spawn_in_request(renew(), name=f"kb-delete-lease-{kb_id}")
    try:
        yield True
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if config_service is not None and taken:
            # Unreadable, it is left to expire.
            with contextlib.suppress(Exception):
                if not await _another_holds(config_service, kb_id, owner):
                    await config_service.delete_config(lease_key(kb_id))
