"""The scope generation, kept in the shared configuration so that it moves by itself.

State, through `ConfigurationService` (never the store directly), one set for the deployment:

- `/services/scopeFields/enabled`: True while the last service that read the flag had it on, False once one had it off.
- `/services/scopeFields/generation/<n>`: one key per generation, created with `create_config_if_absent`. The current generation is the
  largest `n`. Creating `<n+1>` is the compare-and-set: of any number of processes that try it together exactly one creates it.

At start a service reads the flag (`scope_fields_enabled`):

- **on, and the state says it was not on** (off, or never recorded): try to create the generation after the one recorded at the last
  switch-off (`/services/scopeFields/offAt`, 0 when never switched off), whoever wins; then record enabled=True. The target does not depend
  on what other processes have already created, so processes that start together bump once even when one finishes before another reads. Processes that start later see enabled=True and bump nothing.
- **on, already on**: only read the generation.
- **off**: record enabled=False when it was True; otherwise write nothing, and read nothing else (a deployment that never enabled the
  fields writes no key and reads no graph).

A crash between the two writes leaves enabled=False, so the next start bumps again: an extra bump only makes older stamps stale. If the
state cannot be read the process uses `UNAVAILABLE_GENERATION`, whose stamps are never trusted. The flag is read at start; a service whose flag
changes must be restarted, which is also how the environment changes.

A process that stays up follows the shared generation (`refresh_scope_generation`): every `GENERATION_REFRESH_SECONDS` and at the top of every
sweep round it reads `current_generation` and moves up to it, never down. Without that, a pod that started before a later start moved the generation
keeps the older one until it restarts, which a rolling update never does: it reads every connector passed at the newer generation as not current,
and two indexing replicas at different generations restart each other's full pass for ever. Moving up only makes more stamps stale. A pass keeps
the generation it began with (`ScopeBackfill` records it), so a pass that spans a move is recorded at the older one and is redone.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.services.permissions.mode import scope_fields_enabled
from app.services.permissions.scope_fields import (
    UNAVAILABLE_GENERATION,
    current_scope_generation,
    env_scope_generation,
    raise_resolved_generation,
    resolved_generation,
    set_resolved_generation,
)
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.config.configuration_service import ConfigurationService

ENABLED_KEY = "/services/scopeFields/enabled"
GENERATION_DIR = "/services/scopeFields/generation/"
# The generation that was current when the fields were last switched off. The next switch on creates the one after it, so services that
# switch on together all name the same generation, whichever of them has already created it.
OFF_AT_KEY = "/services/scopeFields/offAt"
#: How often a running service reads the shared generation to follow a move made by a later start.
GENERATION_REFRESH_SECONDS = 60.0

_logger = logging.getLogger(__name__)


def _recorded_generation(value: object) -> int:
    """The generation in a stored switch-off record; 0 for a record that is not one (a malformed value is replaced by the
    next switch-off, not carried: it must not make every start fail)."""
    raw = value.get("generation") if isinstance(value, dict) else None
    try:
        return max(int(raw), 0) if raw is not None and not isinstance(raw, bool) else 0
    except (TypeError, ValueError):
        return 0


async def current_generation(config: ConfigurationService) -> int:
    """The largest recorded generation, 0 when none."""
    found = [int(k.rsplit("/", 1)[-1]) for k in await config.list_keys_in_directory(GENERATION_DIR) if k.rsplit("/", 1)[-1].isdigit()]
    return max(found, default=0)


async def _create(config: ConfigurationService, n: int) -> None:
    await config.create_config_if_absent(f"{GENERATION_DIR}{n}", {"generation": n})


async def init_scope_generation(config: ConfigurationService, logger: logging.Logger, env: Mapping[str, str] | None = None) -> int | None:
    """Bring the shared state in line with this process's flag and make the generation current for it. Never raises."""
    try:
        enabled = scope_fields_enabled()
        was_on = await config.get_config(ENABLED_KEY, use_cache=False, raise_on_error=True) is True
        if not enabled:
            if was_on:
                off_at = {"generation": await current_generation(config)}
                if not await config.update_config(
                    OFF_AT_KEY,
                    # Never lower than a generation another process recorded at its own switch-off.
                    lambda current: {"generation": max(off_at["generation"], _recorded_generation(current))},
                ):
                    raise RuntimeError("the generation at switch-off was not recorded")
                if not await config.update_config(ENABLED_KEY, lambda _current: False):
                    raise RuntimeError("enabled=False was not recorded")
            return None
        generation = await current_generation(config)
        if not was_on:
            off_at = await config.get_config(OFF_AT_KEY, use_cache=False, raise_on_error=True)
            await _create(config, _recorded_generation(off_at) + 1)
            if not await config.update_config(ENABLED_KEY, lambda _current: True):
                raise RuntimeError("enabled=True was not recorded")
        floor = env_scope_generation(env)  # optional: forces a bump past the recorded generation
        if floor > generation:
            await _create(config, floor)
        generation = await current_generation(config)
        set_resolved_generation(generation)
        return generation
    except Exception as exc:
        logger.warning("scope generation unavailable (stamps of this process are never trusted): %s", type(exc).__name__)
        set_resolved_generation(UNAVAILABLE_GENERATION)
        return UNAVAILABLE_GENERATION


async def refresh_scope_generation(config: ConfigurationService, logger: logging.Logger | None = None) -> int:
    """Follow a move of the shared generation made since this process resolved its own: raise it to `current_generation` when that is larger.
    The generation this process now uses. Never lowers it, does nothing in a process with the fields off or one that never resolved a generation
    (`UNAVAILABLE_GENERATION` included: its stamps stay untrusted until it restarts), and keeps the held value when the store cannot be read.
    Never raises."""
    log = logger or _logger
    held = resolved_generation()
    if not scope_fields_enabled() or held is None or held < 0:
        return current_scope_generation()
    try:
        stored = await current_generation(config)
    except Exception as exc:
        log_failure(log, "scope_generation.refresh_failed", exc, include_error_text=False, generation=held)
        return current_scope_generation()      # not `held`: an overlapping refresh may have raised it while this read waited
    if raise_resolved_generation(stored):
        log.info("scope_generation.followed", extra={"previous_generation": held, "generation": stored})
    return current_scope_generation()


async def follow_scope_generation(config: ConfigurationService, logger: logging.Logger, *,
                                  sleep: Callable[[float], Awaitable[object]] = asyncio.sleep) -> None:
    """`refresh_scope_generation` every `GENERATION_REFRESH_SECONDS`, until cancelled."""
    while True:
        await sleep(GENERATION_REFRESH_SECONDS)
        await refresh_scope_generation(config, logger)
