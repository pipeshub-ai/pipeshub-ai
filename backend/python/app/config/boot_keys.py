"""Start-up with a ``SECRET_KEY`` that cannot read the stored start-up values: fail closed, and say what to do.

``boot_guard`` wraps a service's FastAPI lifespan. When start-up fails on a value that cannot be read, it logs one ERROR
naming every start-up key (registry ``bootKeys``) this service reads and cannot read, and the recovery command, then
lets the failure stop the service as before. It also establishes the key fence and keeps this process's lease while
the service runs (``app.config.key_fence``).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from app.config.key_fence import ensure_key_fence, keep_lease
from app.config.secret_key_registry_data import REGISTRY
from app.core.org_context import spawn_detached
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.encryption.secret_key_ring import (
    SECRET_KEY_ENV,
    SecretKeyRingError,
    ring_secret,
    secret_key_configured,
    weak_secret_message,
    weak_secret_reason,
)

if TYPE_CHECKING:
    import asyncio
    import logging
    from collections.abc import AsyncIterator, Callable

RECOVER_COMMAND = "python -m app.config.recover_main list"
RUNBOOK = "docs/deployment/lost-secret-key-recovery.md"


def _caused_by_unreadable(error: BaseException | None) -> bool:
    seen = 0
    while error is not None and seen < 20:
        if isinstance(error, SecretUnavailable):
            return True
        error = error.__cause__ or error.__context__
        seen += 1
    return False


async def unreadable_boot_keys(encrypted_store: Any, service: str) -> list[str]:  # noqa: ANN401
    """The start-up keys ``service`` reads that are stored and cannot be read with this key."""
    unreadable = []
    for key, entry in REGISTRY["bootKeys"].items():
        if service not in entry["readBy"]:
            continue
        raw = await encrypted_store.store.get_raw(key)
        if not raw:
            continue
        try:
            encrypted_store.decode_raw(key, bytes(raw))
        except SecretUnavailable:
            unreadable.append(key)
    return unreadable


def boot_message(keys: list[str]) -> str:
    return (
        f"Stored configuration cannot be read with this SECRET_KEY (keys: {', '.join(keys) or 'see the lines above'}). "
        f"Restore the previous SECRET_KEY, or run: {RECOVER_COMMAND} (see {RUNBOOK})"
    )


# Node's copy from etcd marks itself done before any service checks, also when there was nothing to copy.
_COPIED_FROM_ETCD_KEY = "/migrations/etcd_to_redis"


async def refuse_published_key_on_new_store(logger: logging.Logger) -> None:
    """On a first start (nothing stored yet) a published ``SECRET_KEY`` is refused on either security profile, as Node
    refuses it (``refusePublishedKeyOnNewStore``): nothing depends on the key yet, and anybody who reads the templates
    could open what is stored under it. The services start beside each other, so each checks before it writes."""
    if not secret_key_configured() or weak_secret_reason(ring_secret(SECRET_KEY_ENV)) != "placeholder":
        return
    from app.config.providers.encrypted_store import EncryptedKeyValueStore

    # A listing that fails stops the start, as in Node: an unreachable store is never taken for one with data in it.
    if not set(await EncryptedKeyValueStore(logger).store.get_all_keys()) - {_COPIED_FROM_ETCD_KEY}:
        raise SecretKeyRingError(weak_secret_message(SECRET_KEY_ENV, "placeholder"))


def boot_guard(
    service: str, lifespan: Callable[[Any], Any], store: Callable[[Any], Any], logger: logging.Logger,
) -> Callable[[Any], Any]:
    """``lifespan`` with the key fence, the lease and the unreadable-start-up report. ``store(app)`` returns the
    service's encrypted key-value store once the container exists (``None`` before)."""

    @contextlib.asynccontextmanager
    async def guarded(app: Any) -> AsyncIterator[None]:  # noqa: ANN401
        lease: asyncio.Task | None = None
        await refuse_published_key_on_new_store(logger)
        try:
            async with lifespan(app):
                kv = store(app)
                if kv is not None:
                    try:
                        await ensure_key_fence(kv, service, logger)
                    except Exception as e:
                        logger.error("Key fence not checked at start: %s", type(e).__name__)
                    # Long-lived: an empty context, never the start-up's (it would serve every renewal as that org).
                    lease = spawn_detached(keep_lease(kv, service, logger), name="key-lease")
                yield
        except Exception as error:
            kv = None
            with contextlib.suppress(Exception):
                kv = store(app)
            if kv is None:
                with contextlib.suppress(Exception):
                    from app.config.providers.encrypted_store import (
                        EncryptedKeyValueStore,
                    )

                    kv = EncryptedKeyValueStore(logger)  # start-up failed before the container held one
            if _caused_by_unreadable(error):
                keys: list[str] = []
                if kv is not None:
                    with contextlib.suppress(Exception):
                        keys = await unreadable_boot_keys(kv, service)
                logger.error(boot_message(keys))
            raise
        finally:
            if lease is not None:
                lease.cancel()

    return guarded
