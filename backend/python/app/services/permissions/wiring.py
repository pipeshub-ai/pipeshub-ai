"""Start-up registration for a service that writes or serves permissions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .cache import ViewerScopeCache
from .mode import AclFilterMode

if TYPE_CHECKING:
    import asyncio
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

    from .scopes import ViewerScopes
    from .serving import ServingPlanner
    from .shadow import ShadowComparator


async def register_viewer_scope_version(
    config_service: ConfigurationService, logger: logging.Logger
) -> ViewerScopeCache | None:
    """When the filter mode is not legacy, create the viewer-scope cache and register it with the invalidation hooks,
    so that permission writes made by this process move the ACL version. Legacy mode does nothing, not even a Redis
    connection. Never raises: without Redis the cache has no client and every lookup bypasses it."""
    if AclFilterMode.from_env() is AclFilterMode.LEGACY:
        return None
    from app.services.cache.invalidation_hooks import init_viewer_scope_version

    try:
        cache = await ViewerScopeCache.create(config_service)
        init_viewer_scope_version(cache)
    except Exception as exc:
        logger.warning("viewer-scope version not registered: %s", type(exc).__name__)
        return None
    return cache


async def register_permission_epochs(config_service: ConfigurationService, logger: logging.Logger) -> None:
    """Register the permission epochs with the invalidation hooks, so that permission writes made by this process move
    them. Whatever the filter mode: the chat API keys saved answer checks on them. Never raises: without a store the
    writes move nothing, and a saved check lasts at most until it expires."""
    from app.services.cache.invalidation_hooks import init_permission_epochs

    from .epochs import create_epoch_counters

    try:
        init_permission_epochs(await create_epoch_counters(config_service))
    except Exception as exc:
        logger.warning("permission epochs not registered: %s", type(exc).__name__)


_generation_follower: dict[str, asyncio.Task | None] = {"task": None}  # held so the task is not collected while it sleeps


async def register_scope_generation(config_service: ConfigurationService, logger: logging.Logger, *, serving_switch: bool = True) -> None:
    """Move the scope generation when the scope fields were switched on after being off (see `generation`), and, for a service with the
    fields on and the generation read, follow later moves for as long as the process runs (`generation.follow_scope_generation`). With the
    fields off and never enabled this reads one config key and writes nothing. A maintenance command passes ``serving_switch=False``
    (`generation.init_scope_generation`) and starts no follower: it never calls `stop_scope_generation_follower`, and a pass keeps the
    generation it began with anyway."""
    from app.core.org_context import spawn_detached

    from .generation import follow_scope_generation, init_scope_generation
    from .mode import scope_fields_enabled
    from .pending import require_filter_terms

    if scope_fields_enabled():
        require_filter_terms()  # raises: a service must not start registering roots that no filter can hide
    generation = await init_scope_generation(config_service, logger, serving_switch=serving_switch)
    if not serving_switch or generation is None or generation < 0:
        return
    previous = _generation_follower["task"]
    if previous is not None and not previous.done():
        previous.cancel()
    _generation_follower["task"] = spawn_detached(follow_scope_generation(config_service, logger), name="scope-generation")


async def stop_scope_generation_follower() -> None:
    """Cancel the follower started by `register_scope_generation`, before the service closes its configuration service: left running, it
    reads a closed store every `GENERATION_REFRESH_SECONDS` and logs each failed read until the event loop ends."""
    import asyncio
    import contextlib

    task, _generation_follower["task"] = _generation_follower["task"], None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class _ScopesAtUse:
    """The viewer-scope service of the shadow comparator and the serving planner, on the cache registered *now*: the comparator may be built before
    `register_viewer_scope_version` runs, and a cache captured at construction would stay absent for the life of the process."""

    def __init__(self, resolver: object) -> None:
        self._resolver = resolver
        self._seen: object = None
        self._service: object | None = None

    async def scopes(self, org_id: str, user_key: str) -> ViewerScopes:
        from app.services.cache.invalidation_hooks import get_viewer_scope_cache

        from .service import ViewerScopeService

        cache = get_viewer_scope_cache()
        if self._service is None or cache is not self._seen:       # a new cache is a new service; the same one keeps its background fills
            self._seen, self._service = cache, ViewerScopeService(self._resolver, cache)  # type: ignore[arg-type]
        return await self._service.scopes(org_id, user_key)  # type: ignore[attr-defined]


def _number(name: str, raw: str, kind: type, low: float, high: float | None = None) -> float:
    try:
        value = kind(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number") from None
    if value != value or value < low or (high is not None and value > high):      # NaN fails the comparisons above
        raise ValueError(f"{name}={raw!r} is out of range")
    return value


def shadow_settings_from_env() -> dict[str, float | int]:
    """The shadow comparator's settings from the environment, each validated: ``ACL_SHADOW_SAMPLE`` 0..1 (default 0.1),
    ``ACL_SHADOW_MAX_INFLIGHT`` >= 1 (4), ``ACL_SHADOW_STEP_TIMEOUT_S`` > 0 (5), ``ACL_SHADOW_MAX_APPS`` >= 1 (500).
    A value that is set and invalid raises ValueError naming the setting: a silent default would hide a typo in the one switch
    that bounds the cost."""
    import os

    def get(name: str, default: str) -> str:
        return (os.environ.get(name) or default).strip()

    sample = _number("ACL_SHADOW_SAMPLE", get("ACL_SHADOW_SAMPLE", "0.1"), float, 0.0, 1.0)
    inflight = _number("ACL_SHADOW_MAX_INFLIGHT", get("ACL_SHADOW_MAX_INFLIGHT", "4"), int, 1)
    timeout = _number("ACL_SHADOW_STEP_TIMEOUT_S", get("ACL_SHADOW_STEP_TIMEOUT_S", "5"), float, 0.0)
    if timeout <= 0:
        raise ValueError(f"ACL_SHADOW_STEP_TIMEOUT_S={timeout!r} is out of range")
    apps = _number("ACL_SHADOW_MAX_APPS", get("ACL_SHADOW_MAX_APPS", "500"), int, 1)
    return {"sample_rate": sample, "max_inflight": int(inflight), "step_timeout_seconds": timeout, "max_apps": int(apps)}


def build_shadow_comparator(graph_provider: IGraphDBProvider) -> ShadowComparator | None:
    """The shadow comparator when ``ACL_FILTER_MODE=shadow``, else None (no object, no task, no query in any other mode). Invalid
    settings raise ValueError at start-up (`shadow_settings_from_env`). It reads viewer scopes through the cache registered at the
    time of each comparison (without one the comparison is skipped as ``scopes_unavailable``)."""
    if AclFilterMode.from_env() is not AclFilterMode.SHADOW:
        return None
    from .adapters import GraphPrincipalView
    from .shadow import ShadowComparator
    from .viewer import ViewerScopeResolver

    settings = shadow_settings_from_env()
    resolver = ViewerScopeResolver(graph_provider.permission_hierarchy_view(), GraphPrincipalView(graph_provider))
    return ShadowComparator(_ScopesAtUse(resolver), graph_provider, **settings)  # type: ignore[arg-type]


def build_serving_planner(graph_provider: IGraphDBProvider) -> ServingPlanner | None:
    """The planner that reads a search with the scope filter for the connectors whose mode resolves to `scopes` (``ACL_FILTER_MODE=scopes``, or a
    connector an admin switched to `scopes` under ``shadow``); None in `legacy` mode (no object, no read): the writers are off there, so no stamp
    could be current. It reads viewer scopes through the cache registered at the time of each search, as the shadow comparator does."""
    mode = AclFilterMode.from_env()
    if mode is AclFilterMode.LEGACY:
        return None
    from .adapters import GraphPrincipalView
    from .currency import StampCurrency
    from .serving import ServingPlanner
    from .viewer import ViewerScopeResolver

    resolver = ViewerScopeResolver(graph_provider.permission_hierarchy_view(), GraphPrincipalView(graph_provider))
    return ServingPlanner(_ScopesAtUse(resolver), StampCurrency(graph_provider), default=mode)  # type: ignore[arg-type]
