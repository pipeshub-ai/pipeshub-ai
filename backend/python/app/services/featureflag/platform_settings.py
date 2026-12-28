"""Live reads of Labs-toggled platform feature flags.

The query service does not wire ``FeatureFlagService`` with an ``EtcdProvider``
(only the connectors container does). Agent-runtime gates must therefore read
``/services/platform/settings`` directly through the request's
``ConfigurationService`` — the same store the Labs UI writes to.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from contextvars import ContextVar
from functools import cache, partial
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Optional

from app import edition
from app.config import custom_source_stores
from app.config.secret_key_registry_data import REGISTRY
from app.services.featureflag.config.config import CONFIG
from app.utils import error_class
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.env_flags import AGENT_HARNESS_WORKER_ENABLED, env_flag
from app.utils.env_utils import high_accuracy_mode
from app.utils.error_class import error_text
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

PLATFORM_SETTINGS_KEY = "/services/platform/settings"

# The release default of each Labs flag this service reads. Labs stores only the flags an admin changed (UX1),
# so a flag with no stored value reads its default here; it must equal Node's registry
# (`PLATFORM_FEATURE_FLAGS`), which tests/unit/services/test_ux1_platform_flag_defaults.py checks.
PLATFORM_FLAG_DEFAULTS: dict[str, bool] = {
    CONFIG.ENABLE_ACTIONS: True,
    CONFIG.ENABLE_SKILLS: True,
    CONFIG.ENABLE_SOFT_DELETE: True,
    CONFIG.ENABLE_USER_CONTEXT: True,
    CONFIG.ENABLE_DEEP_RESEARCH: True,
    CONFIG.ENABLE_KNOWLEDGE_PUBLICATIONS: False,
    CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW: False,
    CONFIG.ENABLE_DASHBOARDS: False,
    CONFIG.ENABLE_AGENT_HARNESS: False,
    CONFIG.ENABLE_SCHEDULED_RUNS: False,
    CONFIG.ENABLE_MCP: True,
    CONFIG.ENABLE_VECTOR_STORE_REBUILD: False,
    CONFIG.ENABLE_BETA_CONNECTORS: False,
    CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION: False,
    CONFIG.KNOWLEDGE_GRAPH_TOOLS: True,
    CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES: True,
    CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY: True,
    CONFIG.ENABLE_KH_SCOPE_LISTING: False,
    CONFIG.ENABLE_KH_EXACT_TOTALS: False,
    CONFIG.ENABLE_API_TOOLSETS: False,
    CONFIG.ENABLE_CLASSIFY_ON_FIRST_USE: False,
    CONFIG.ENABLE_ARTIFACT_WRITE: False,
    CONFIG.ENABLE_SEARCH_RERANK: False,
    CONFIG.ENABLE_CUSTOM_SOURCES: False,
    CONFIG.ENABLE_CODING_SESSIONS: False,
}

# Flags read here that the Labs page does not list (set in the platform settings directly), so Node's registry
# has no default to agree with.
UNLISTED_FLAG_DEFAULTS: dict[str, bool] = {
    CONFIG.ENABLE_KB_PUSH: False,
}


def platform_flag_default(flag_name: str) -> bool:
    """A Labs flag's release default (``PLATFORM_FLAG_DEFAULTS``, then the flags this build adds through
    ``extra_platform_flag_defaults`` in ``app/edition.py``); a flag no table lists is a ``KeyError``: every reader
    takes its default from these tables, never from a literal of its own (UX2)."""
    from app import edition

    name = str(flag_name).upper()
    if name in UNLISTED_FLAG_DEFAULTS:
        return UNLISTED_FLAG_DEFAULTS[name]
    if name in PLATFORM_FLAG_DEFAULTS:
        return PLATFORM_FLAG_DEFAULTS[name]
    return edition.extra_platform_flag_defaults()[name]


OnUnreadable = Literal["safe", "raise"]


@cache
def feature_flag_safe_values() -> dict[str, dict]:
    """The shared registry's ``featureFlags`` plus the flags this build defines (``edition.extra_feature_flag_safe_values``).
    A build flag that repeats a shared one is a build error: one flag has one safe value."""
    extra = edition.extra_feature_flag_safe_values()
    repeated = sorted(set(extra) & set(REGISTRY["featureFlags"]))
    if repeated:
        raise RuntimeError(f"feature flags listed twice (shared registry and edition): {repeated}")
    return {**REGISTRY["featureFlags"], **extra}


def flag_safe_value(flag_name: str) -> bool | Literal["refuse"]:
    """What enforcement uses for ``flag_name`` while the stored settings cannot be read (``feature_flag_safe_values``):
    False for a capability, True for a restriction, ``"refuse"`` when the gated operation must not run either way.
    A flag no table lists is ``"refuse"`` (fail closed); a test keeps every flag listed."""
    entry = feature_flag_safe_values().get(str(flag_name).upper())
    return entry["safe"] if entry is not None else "refuse"


async def read_platform_feature_flag(
    flag_name: str,
    config_service: Any,
    *,
    use_cache: bool = False,
    fail_closed: bool = False,
    on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Return a platform feature flag's boolean value from encrypted settings.

    Reads with ``use_cache=False`` by default so flipping a flag in Labs takes
    effect on the next request instead of after a service restart. A hot path
    may pass ``use_cache=True``: a save in Labs invalidates the cached key in
    every process. On missing settings or an absent flag key, returns the flag's release default
    (``PLATFORM_FLAG_DEFAULTS``).

    A store that cannot be reached is not "never saved": answering the
    release default then would undo an admin's saved choice whenever the default is not the
    flag's registry safe value (Actions, Skills and user context are on by
    default; soft delete's opt-in must not turn into hard deletes). So a flag
    whose safe value differs from ``default``, or a caller passing
    ``fail_closed=True``, reads raising and answers the safe value when the
    store cannot be reached; a flag whose safe value is ``"refuse"`` re-raises
    (503), as it does when the settings cannot be decrypted. Only a flag whose
    default is its safe value answers ``default`` on an outage.

    Settings that are stored but cannot be decrypted (a changed ``SECRET_KEY``)
    never answer ``default``. With ``on_unreadable="safe"`` (enforcement) the
    flag answers its registry safe value, so an admin's opt-out is never undone;
    a flag whose safe value is ``"refuse"`` raises ``SecretUnavailable`` (503).
    With ``on_unreadable="raise"`` (an admin page's gate) it always raises, so
    the page says the settings are unavailable and offers their recovery; a store
    that cannot be reached raises ``ConfigStoreUnavailable`` (503) there too,
    never "the flag is off".
    """
    default = platform_flag_default(flag_name)
    safe = flag_safe_value(flag_name)
    # A page's gate reads raising too: a store that can't be reached must not read as "never saved", the flag's default.
    fail_closed = fail_closed or safe != default or on_unreadable == "raise"
    try:
        if fail_closed:
            settings = await config_service.get_config(
                PLATFORM_SETTINGS_KEY, default={}, use_cache=use_cache, raise_on_error=True,
            )
        else:
            settings = await config_service.get_config(
                PLATFORM_SETTINGS_KEY, default={}, use_cache=use_cache,
            )
        flags = settings.get("featureFlags") if isinstance(settings, dict) else None
        if not isinstance(flags, dict):
            return default
        # Keys are normalized to upper-case, matching `EtcdProvider`.
        normalized = {str(k).upper(): v for k, v in flags.items()}
        if str(flag_name).upper() not in normalized:
            return default
        return bool(normalized[str(flag_name).upper()])
    except SecretUnavailable:
        if on_unreadable == "raise" or safe == "refuse":
            raise
        logger.warning(
            "Platform settings cannot be read; feature flag %s is enforced as its safe value %s", flag_name, safe,
        )
        return safe
    except Exception as e:
        if on_unreadable == "raise" and isinstance(e, ConnectionError):
            from app.config.configuration_service import (
                ConfigStoreUnavailable,  # local: no new top-level line (kv access map pins lines)
            )

            # An admin page's gate: a store that can't be reached is unavailable (503), not "the flag is off". The store's
            # own text can quote what was sent, so it is never logged.
            error_class.mark_error(e.__cause__ if isinstance(e, ConfigStoreUnavailable) and e.__cause__ else e, hide_text=True)
            if isinstance(e, ConfigStoreUnavailable):
                raise
            raise ConfigStoreUnavailable.caused_by(PLATFORM_SETTINGS_KEY, e, read=True) from e
        if fail_closed and safe == "refuse":
            logger.warning(
                "Failed to read %s for feature flag %s; the gated operation is refused: %s",
                PLATFORM_SETTINGS_KEY, flag_name, type(e).__name__,
            )
            raise
        fallback = safe if fail_closed else default
        _log_stand_in({flag_name: fallback}, e)
        return fallback


def _flags_from_settings(settings: object, defaults: Mapping[str, bool]) -> dict[str, bool]:
    """``defaults`` with each flag the settings blob saves answered as saved."""
    flags = settings.get("featureFlags") if isinstance(settings, dict) else None
    if not isinstance(flags, dict):
        return dict(defaults)
    # Keys are normalized to upper-case, matching `EtcdProvider`.
    normalized = {str(k).upper(): v for k, v in flags.items()}
    return {
        name: bool(normalized[str(name).upper()]) if str(name).upper() in normalized else default
        for name, default in defaults.items()
    }


def _log_stand_in(fallback: Mapping[str, object], e: Exception) -> None:
    """One line for a failed settings read: the flags asked for and what stood in for them."""
    fields = {"flags": ",".join(fallback), "fallback": ",".join(f"{k}={v}" for k, v in fallback.items())}
    if error_class.logged_level(e) is not None:
        # The store read already logged it at its level, with the text: this line says what stood in, at WARNING
        # (log_failure would drop it to DEBUG as already logged).
        log_event(logger, "feature_flags.read_failed", level=logging.WARNING, outcome="failure",
                  error_class=error_class.classify_error(e), error_type=type(e).__name__, **fields)
        return
    # The defaults stand in: a store outage is a WARNING, anything else (a bug) an ERROR with its stack.
    error_class.log_failure(logger, "feature_flags.read_failed", e, **fields)


async def read_platform_feature_flags(
    flag_names: Iterable[str],
    config_service: ConfigurationService,
    *,
    use_cache: bool = False,
    fail_closed: bool = False,
    raise_on_error: bool = False,
    closed_on_failure: Collection[str] = (),
) -> dict[str, bool]:
    """Several flags from one read of the settings: ``{flag: value}`` for every
    name, each one its release default (``PLATFORM_FLAG_DEFAULTS``) when absent.
    A read that fails answers each flag as ``read_platform_feature_flag`` does:
    its registry safe value when that differs from its default, when the
    settings cannot be decrypted, with ``fail_closed`` or when it is in
    ``closed_on_failure``; else its default. A flag whose safe value is
    ``"refuse"`` re-raises then, and with ``raise_on_error`` a store that could
    not answer raises instead."""
    defaults = {name: platform_flag_default(name) for name in flag_names}
    safe = {name: flag_safe_value(name) for name in defaults}
    closed = {name for name in defaults if fail_closed or name in closed_on_failure or safe[name] != defaults[name]}
    try:
        if closed or raise_on_error:
            settings = await config_service.get_config(
                PLATFORM_SETTINGS_KEY, default={}, use_cache=use_cache, raise_on_error=True,
            )
        else:
            settings = await config_service.get_config(
                PLATFORM_SETTINGS_KEY, default={}, use_cache=use_cache,
            )
        return _flags_from_settings(settings, defaults)
    except Exception as e:
        if raise_on_error and error_class.retry_later(e):
            raise
        undecryptable = isinstance(e, SecretUnavailable)
        held = set(defaults) if undecryptable else closed
        if any(safe[name] == "refuse" for name in held):
            raise
        fallback = {name: safe[name] if name in held else default for name, default in defaults.items()}
        _log_stand_in(fallback, e)
        return fallback


# A durable run admitted with a pin (CPD-6) runs on the Labs stages its admission saw: a flag flipped while it
# runs applies from the next run. Set for the attempt's task when the run is assembled; ``None``: no pinned run.
_PINNED_STAGES: ContextVar["Mapping[str, bool] | None"] = ContextVar("pinned_labs_stages", default=None)


def bind_pinned_stages(stages: "Mapping[str, bool] | None") -> None:
    """The Labs stages every flag read of this task answers from; ``None`` reads the settings again."""
    _PINNED_STAGES.set(None if stages is None else {str(name).upper(): on for name, on in stages.items()})


def pinned_stage(flag: str) -> bool | None:
    """The flag's value in the stages this task is bound to (``bind_pinned_stages``); ``None`` when unbound or not
    among them, so the caller reads the settings."""
    pinned = _PINNED_STAGES.get()
    return None if pinned is None else pinned.get(str(flag).upper())


async def _platform_flag(
    config_service: Optional["ConfigurationService"],
    flag: str,
    *,
    fail_closed: bool = False,
    on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Shared resolution path for org-level platform feature flags.

    Resolution order (first hit wins):
    0. the stages a pinned run is bound to (``bind_pinned_stages``)
    1. ``config_service`` — live read of the platform settings the Labs UI writes,
       via the shared ``read_platform_feature_flag`` helper, from the config cache:
       a save in Labs invalidates the key in every process, so a flip still takes
       effect on the next request (uncached, a chat read the settings about a dozen times)
    2. ``FeatureFlagService`` — only reachable in services that wire an
       ``EtcdProvider`` (the connectors service); the query service does not, which
       is why the ``config_service`` read above is the primary path
    3. the flag's release default (``PLATFORM_FLAG_DEFAULTS``)
    """
    pinned = pinned_stage(flag)
    if pinned is not None:
        return pinned
    if config_service is not None:
        # An admin page's gate ("raise") asks the store itself: it answers 503 when the store cannot, never from the cache.
        read = partial(read_platform_feature_flag, use_cache=on_unreadable != "raise")
        return await read(
            flag, config_service, fail_closed=fail_closed, on_unreadable=on_unreadable
        )

    try:
        from app.services.featureflag.featureflag import FeatureFlagService

        service = FeatureFlagService.get_service()
    except Exception as e:
        fallback = False if fail_closed else platform_flag_default(flag)
        logger.warning(f"FeatureFlagService unavailable for {flag}, treating it as {fallback}: {error_text(e)}")
        return fallback
    if not service.flags_known() and flag_safe_value(flag) == "refuse":
        # The settings have never been read in this process: refused, as when they cannot be read.
        from app.config.configuration_service import ConfigStoreUnavailable

        raise ConfigStoreUnavailable(PLATFORM_SETTINGS_KEY, read=True)
    return bool(service.is_feature_enabled(flag))


async def is_api_toolsets_enabled(
    config_service: Optional["ConfigurationService"] = None, *, on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Org-level gate for API Toolsets: their routes, UI and agent tools. Source of truth is
    the ``ENABLE_API_TOOLSETS`` platform feature flag. Defaults to DISABLED: agents call
    org-internal APIs only once an admin opts in from Labs. ``on_unreadable="raise"`` is the
    routes' gate: settings that cannot be read or reached are a 503, never "disabled"."""
    return await _platform_flag(
        config_service, CONFIG.ENABLE_API_TOOLSETS, on_unreadable=on_unreadable,
    )


async def is_actions_enabled(
    config_service: Optional["ConfigurationService"] = None, *, on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Deployment-level gate for Actions: agents may only load/use toolset
    (connector) tools when this is true. Source of truth is the
    ``ENABLE_ACTIONS`` platform feature flag. Defaults to ENABLED; admins
    may opt out from Labs, and an outage of the store never undoes that.
    ``on_unreadable="raise"`` is the toolset routes' gate, as for API Toolsets.
    """
    return await _platform_flag(config_service, CONFIG.ENABLE_ACTIONS, on_unreadable=on_unreadable)


async def is_mcp_enabled(
    config_service: "ConfigurationService | None" = None, *, on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Deployment-level gate for MCP: agents may only load/use MCP servers when
    this is true. Source of truth is the ``ENABLE_MCP`` platform feature flag.
    Defaults to ENABLED when the flag was never saved; admins may opt out from
    Labs. A saved value that cannot be read is treated as DISABLED, so an outage
    never re-enables MCP for a workspace that turned it off.
    """
    return await _platform_flag(config_service, CONFIG.ENABLE_MCP, fail_closed=True, on_unreadable=on_unreadable)


async def is_skills_enabled(config_service: Optional["ConfigurationService"] = None) -> bool:
    """Org-level gate for the whole Skills subsystem: UI, REST, agent-runtime
    skill tools, and builtin seeding. Source of truth is the ``ENABLE_SKILLS``
    platform feature flag. Defaults to ENABLED (Beta) — mirrors
    ``is_actions_enabled``.

    This is layered *under* the deployment-level ``PIPESHUB_ENABLE_SKILLS`` env
    kill-switch (see ``skills_wiring.skills_enabled()``); both must be true for
    skills to run. An outage of the store never undoes an admin's opt-out.
    """
    return await _platform_flag(config_service, CONFIG.ENABLE_SKILLS)


async def is_named_entity_extraction_enabled(
    config_service: ConfigurationService | None = None, *, raise_on_error: bool = False
) -> bool:
    """Gate for typed named-entity extraction and the tools that read it: on when
    the deployment sets ``HIGH_ACCURACY_MODE`` or the Labs flag is on. The flag is
    read live and defaults to off; under ``HIGH_ACCURACY_MODE`` it is not read.
    ``raise_on_error``: a settings read that fails raises (a duplicate copy is written with or without the entity marker by this answer,
    and a copy written without it is never given mentions)."""
    if high_accuracy_mode():
        return True
    return await _platform_flag(
        config_service, CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION, on_unreadable="raise" if raise_on_error else "safe"
    )


async def named_entities_owed(config_service: ConfigurationService | None) -> bool:
    """Whether a duplicate copy written now owes named-entity mentions. A settings read that fails answers yes: a marker that was not
    needed is settled SKIPPED, and a copy written without one never gets its mentions."""
    try:
        return await is_named_entity_extraction_enabled(config_service, raise_on_error=True)
    except Exception as exc:
        if not _owed_read_failures_logged:
            _owed_read_failures_logged.add(type(exc).__name__)
            logger.warning("named_entities_owed: the settings read failed (%s); copies are written owing their mentions", type(exc).__name__)
        return True


#: ``named_entities_owed`` logs the first failed read of the process only (its error class is kept here): an outage would otherwise log
#: once per copy.
_owed_read_failures_logged: set[str] = set()


class KnowledgeGraphFlags(NamedTuple):
    """The Labs flags that decide a request's knowledge-graph mode, read once."""

    tools: bool
    people_and_companies: bool
    named_entities: bool
    record_query: bool = False


_KNOWLEDGE_GRAPH_FLAGS: tuple[str, ...] = (
    CONFIG.KNOWLEDGE_GRAPH_TOOLS,
    CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES,
    CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION,
    CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY,
)


# The flags whose value widens what a request may reach. A read that failed never turns one on.
_EXPOSURE_FLAGS: tuple[str, ...] = (
    CONFIG.KNOWLEDGE_GRAPH_TOOLS,
    CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES,
    CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY,
)
_LAST_READ_ORGS = 1024
# Per org, each flag as the last successful read of that org's settings answered it.
_LAST_READ: OrderedDict[str, dict[str, bool]] = OrderedDict()


def reset_last_read_knowledge_graph_flags() -> None:
    _LAST_READ.clear()


def _remember_read(org_id: str | None, flags: Mapping[str, bool]) -> None:
    if org_id is None:
        return
    _LAST_READ.setdefault(org_id, {}).update(flags)
    _LAST_READ.move_to_end(org_id)
    while len(_LAST_READ) > _LAST_READ_ORGS:
        _LAST_READ.popitem(last=False)


def _unreadable(org_id: str | None, unpinned: Iterable[str], reason: str) -> dict[str, bool]:
    """The flags when the settings could not be read: the org's last successful read where there is one, else every
    exposure flag off, so an outage never turns on what an org turned off (or has not been shown to want on)."""
    last = _LAST_READ.get(org_id, {}) if org_id is not None else {}
    flags = {
        flag: last[flag] if flag in last else (False if flag in _EXPOSURE_FLAGS else platform_flag_default(flag))
        for flag in unpinned
    }
    log_event(
        logger, "knowledge_graph_flags.unreadable", level=logging.WARNING, reason=reason,
        from_last_read=org_id is not None and org_id in _LAST_READ, org_id=org_id,
        tools=flags.get(CONFIG.KNOWLEDGE_GRAPH_TOOLS),
        people_and_companies=flags.get(CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES),
        record_query=flags.get(CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY),
    )
    return flags


async def knowledge_graph_flags(
    config_service: ConfigurationService | None = None, *, org_id: str | None = None,
) -> KnowledgeGraphFlags:
    """``KNOWLEDGE_GRAPH_TOOLS``, ``KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES``,
    ``KNOWLEDGE_GRAPH_RECORD_QUERY`` and the named-entity flag as
    ``is_named_entity_extraction_enabled`` answers it: a pinned run's stages
    first, the rest from one live read of the settings.

    A failed read never widens exposure. The org's last successfully read
    values answer it; with none (a first read, or an unknown ``org_id``) tools,
    people and companies and record query are all off. No ``config_service``
    is the same case. Each answer logs ``knowledge_graph_flags.unreadable``."""
    pinned = {flag: pinned_stage(flag) for flag in _KNOWLEDGE_GRAPH_FLAGS}
    unpinned = [flag for flag, value in pinned.items() if value is None]
    flags: dict[str, bool] = {}
    if unpinned:
        if config_service is None:
            flags = _unreadable(org_id, unpinned, "no_config_service")
        else:
            try:
                settings = await config_service.get_config(
                    PLATFORM_SETTINGS_KEY, default={}, use_cache=True, raise_on_error=True,
                )
            except Exception as e:
                error_class.log_failure(
                    logger, "knowledge_graph_flags.read_failed", e, include_error_text=False,
                )
                flags = _unreadable(org_id, unpinned, "read_failed")
            else:
                flags = _flags_from_settings(settings, {flag: platform_flag_default(flag) for flag in unpinned})
                _remember_read(org_id, flags)
    flags.update({flag: value for flag, value in pinned.items() if value is not None})
    return KnowledgeGraphFlags(
        tools=flags[CONFIG.KNOWLEDGE_GRAPH_TOOLS],
        people_and_companies=flags[CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES],
        named_entities=high_accuracy_mode() or flags[CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION],
        record_query=flags[CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY],
    )


async def is_artifact_write_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether indexing writes each content revision's artifact set beside the stored
    record. Read once per indexed record, through the config cache; a save in Labs
    invalidates it everywhere. Defaults to DISABLED."""
    if config_service is None:
        return False
    return await read_platform_feature_flag(
        CONFIG.ENABLE_ARTIFACT_WRITE, config_service, use_cache=True,
    )


async def is_kb_push_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether the knowledge-base push routes exist. Read on every request, through the
    config cache. Defaults to DISABLED (experimental)."""
    if config_service is None:
        return False
    return await read_platform_feature_flag(
        CONFIG.ENABLE_KB_PUSH, config_service, use_cache=True,
    )


async def is_custom_sources_enabled(
    config_service: ConfigurationService | None = None, *, on_unreadable: OnUnreadable = "safe",
) -> bool:
    """Whether custom sources accept pushed content. Defaults to DISABLED, and stays so on a graph store they are not
    offered on, whatever is stored. ``on_unreadable="raise"``: any failure to read raises, so a gate can say "send it
    again" instead of "off"."""
    if config_service is None or not custom_source_stores.offered_here():
        return False
    if on_unreadable == "raise" and config_service is not None:
        # Read raising first: the flag reader answers some failures with "off". What it reads next is the cached copy.
        await config_service.get_config(PLATFORM_SETTINGS_KEY, default={}, use_cache=True, raise_on_error=True)
    return await read_platform_feature_flag(
        CONFIG.ENABLE_CUSTOM_SOURCES, config_service, use_cache=True, on_unreadable=on_unreadable,
    )


async def is_coding_sessions_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether people may upload their coding sessions. Defaults to DISABLED (experimental)."""
    if config_service is None:
        return False
    return await read_platform_feature_flag(
        CONFIG.ENABLE_CODING_SESSIONS, config_service, use_cache=True,
    )


ArtifactReadMode = Literal["legacy", "shadow", "artifact"]
ArtifactLayout = Literal["cow", "in_place"]

#: Longest a cached copy of the settings blob may be used by an artifact read or
#: write. A save invalidates the cached key at once; the bound covers the case
#: where the subscription that delivers invalidations died.
ARTIFACT_SETTINGS_MAX_AGE_SECONDS = 30.0
#: Key in the settings blob: the id of the current shadow/read activation. A run
#: is served only under the generation it was minted in.
ARTIFACT_GENERATION_KEY = "artifactReadGeneration"


class ArtifactSettings(NamedTuple):
    """What one stored write needs from the settings blob, read once.

    ``layout`` is ``cow`` while shadow or read is on (a stored write goes to a new
    document and the mapping switches by compare-and-set), else ``in_place``.
    ``generation`` is the blob's activation id while a flag is on, else None.
    """

    layout: ArtifactLayout
    generation: str | None


class ArtifactReadState(NamedTuple):
    """What one artifact read needs from the settings blob, read once."""

    mode: ArtifactReadMode
    generation: str | None


def _flag_on(flags: object, name: str) -> bool:
    if not isinstance(flags, dict):
        return False
    return any(str(k).upper() == name.upper() and bool(v) for k, v in flags.items())


async def _artifact_blob(config_service: ConfigurationService | None) -> dict:
    """The settings blob, from the config cache at most 30 s old; {} when it cannot be read. Every artifact flag's safe
    value (registry ``featureFlags``) is off, so an unreadable blob is enforced as "both flags off"."""
    if config_service is None:
        return {}
    try:
        blob = await config_service.get_config(
            PLATFORM_SETTINGS_KEY, default={}, use_cache=True,
            max_age_seconds=ARTIFACT_SETTINGS_MAX_AGE_SECONDS,
        )
    except SecretUnavailable:
        logger.warning("Platform settings cannot be read; the artifact flags are enforced as their safe value (off)")
        return {}
    except Exception as exc:
        logger.error("Could not read %s for the artifact settings: %s", PLATFORM_SETTINGS_KEY, type(exc).__name__)
        return {}
    return blob if isinstance(blob, dict) else {}


def _generation(blob: dict) -> str | None:
    value = blob.get(ARTIFACT_GENERATION_KEY)
    return value if isinstance(value, str) and value else None


async def artifact_settings(config_service: ConfigurationService | None = None) -> ArtifactSettings:
    """The stored-write layout and generation, from one read of the settings blob.

    The caller mints its run from this result and passes ``(layout, generation,
    run)`` down; nothing below reads the settings again. With both read flags off
    the layout is ``in_place`` and the generation None, so the run is a ``none``
    run, which is never served. A blob that cannot be read answers the same.
    """
    blob = await _artifact_blob(config_service)
    flags = blob.get("featureFlags")
    if _flag_on(flags, CONFIG.ENABLE_ARTIFACT_READ) or _flag_on(flags, CONFIG.ENABLE_ARTIFACT_READ_SHADOW):
        return ArtifactSettings("cow", _generation(blob))
    return ArtifactSettings("in_place", None)


async def artifact_read_state(config_service: ConfigurationService | None = None) -> ArtifactReadState:
    """The read mode and generation of one artifact read, from one read of the blob."""
    blob = await _artifact_blob(config_service)
    flags = blob.get("featureFlags")
    if _flag_on(flags, CONFIG.ENABLE_ARTIFACT_READ):
        return ArtifactReadState("artifact", _generation(blob))
    if _flag_on(flags, CONFIG.ENABLE_ARTIFACT_READ_SHADOW):
        return ArtifactReadState("shadow", _generation(blob))
    return ArtifactReadState("legacy", None)


async def artifact_read_mode(config_service: ConfigurationService | None = None) -> ArtifactReadMode:
    """How query-side reads use artifact sets: ``artifact`` (``ENABLE_ARTIFACT_READ``:
    serve them, the stored record when one cannot be read), ``shadow``
    (``ENABLE_ARTIFACT_READ_SHADOW``: serve the stored record, compare the artifact
    set with it) or ``legacy``. ``ENABLE_ARTIFACT_READ`` wins when both are on.
    Defaults to ``legacy``."""
    return (await artifact_read_state(config_service)).mode


async def is_classify_on_first_use_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether classification waits until a search first returns the record.
    Read on every indexed record and every search, so from the cache a Labs
    save invalidates. Defaults to disabled: classify right after indexing."""
    if config_service is not None:
        return await read_platform_feature_flag(
            CONFIG.ENABLE_CLASSIFY_ON_FIRST_USE, config_service, use_cache=True
        )
    return await _platform_flag(None, CONFIG.ENABLE_CLASSIFY_ON_FIRST_USE)


async def is_soft_delete_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether a record delete moves the record to the trash instead of removing it.

    Read live on every delete. Defaults to ENABLED (``PLATFORM_FLAG_DEFAULTS``, since #7620): a deleted record goes
    to the trash. An admin who turns it off gets the hard delete.
    """
    return await _platform_flag(config_service, CONFIG.ENABLE_SOFT_DELETE)


async def is_deep_research_enabled(config_service: Optional["ConfigurationService"] = None) -> bool:
    """Whether chats may use deep research and the deep mode (an orchestrator with sub-agents). On by default; an
    admin may turn it off in Labs, and then a turn runs as `react` without deep research."""
    return await _platform_flag(config_service, CONFIG.ENABLE_DEEP_RESEARCH)


async def is_user_context_enabled(config_service: Optional["ConfigurationService"] = None) -> bool:
    """Org-level gate for injecting user/org profile into the default
    assistant and Universal Agent Mode system prompts. Source of truth is
    the ``ENABLE_USER_CONTEXT`` platform feature flag. Defaults to ENABLED
    — this is pre-existing prompt behaviour; admins may opt out from Labs.

    Agent Builder agents do not use this flag. Each stored agent has its
    own ``sendUserContext`` field.
    """
    return await _platform_flag(config_service, CONFIG.ENABLE_USER_CONTEXT)


async def is_knowledge_publications_enabled(
    config_service: "ConfigurationService | None" = None, *, raise_on_error: bool = False,
) -> bool:
    """Org-level gate for knowledge publications (P2.13, D21). Defaults to DISABLED; an unreadable setting
    reads as off, which is today's retrieval: no publication is read or created. With ``raise_on_error`` it raises
    instead, for a caller that must tell "off" from "not known"."""
    flag = CONFIG.ENABLE_KNOWLEDGE_PUBLICATIONS
    if not raise_on_error or config_service is None or pinned_stage(flag) is not None:
        return await _platform_flag(config_service, CONFIG.ENABLE_KNOWLEDGE_PUBLICATIONS)
    settings = await config_service.get_config(PLATFORM_SETTINGS_KEY, default={}, use_cache=False, raise_on_error=True)
    return _flags_from_settings(settings, {flag: platform_flag_default(flag)})[flag]


async def is_knowledge_graph_view_enabled(config_service: "ConfigurationService | None" = None) -> bool:
    """Org-level gate for the knowledge graph page. Defaults to DISABLED, and an unreadable setting reads as off."""
    return await _platform_flag(config_service, CONFIG.ENABLE_KNOWLEDGE_GRAPH_VIEW)


async def is_agent_harness_on(config_service: ConfigurationService | None) -> bool:
    """Whether the agent harness is on for the org (ADR-OPS-08): the server switch ``AGENT_HARNESS_WORKER_ENABLED``
    and the org's Labs ``ENABLE_AGENT_HARNESS``, the same two inputs Node's ``orgHarnessOn`` reads. Everything a person
    or an org sees of the harness keys on it; process start-up keys on the switch alone. Read through the config
    cache (a Labs save invalidates it everywhere); a setting that cannot be read is off, which is what a release
    without the harness does."""
    if not env_flag(AGENT_HARNESS_WORKER_ENABLED) or config_service is None:
        return False
    return await read_platform_feature_flag(
        CONFIG.ENABLE_AGENT_HARNESS, config_service, use_cache=True, fail_closed=True,
    )


async def is_scheduled_runs_on(config_service: ConfigurationService | None) -> bool:
    """Whether the org has scheduling (ADR-SCH-02 D1): its Labs ``ENABLE_SCHEDULED_RUNS`` alone, whichever path its
    chats run on; the agent harness plays no part. A setting that cannot be read is off; Node checks the flag again
    at the create."""
    if config_service is None:
        return False
    return await _platform_flag(config_service, CONFIG.ENABLE_SCHEDULED_RUNS, fail_closed=True)


async def response_language(config_service: ConfigurationService | None = None) -> str | None:
    """The language an admin chose in Labs for the default assistant's answers, or None when none is set.

    Read on every run through the config cache (a save in Labs invalidates it), so an unreadable
    store answers None: the assistant then follows its own prompt, as before the setting existed.
    """
    value = (await _artifact_blob(config_service)).get("responseLanguage")
    return value.strip() or None if isinstance(value, str) else None


async def is_kh_scope_listing_enabled(config_service: Optional["ConfigurationService"]) -> bool:
    """Gate for the knowledge hub's precomputed-scope listing. Source of truth
    is the ``ENABLE_KH_SCOPE_LISTING`` platform feature flag. Defaults to
    DISABLED, matching the Labs default. Read on every listing request, so it
    reads through the config cache; a save in Labs invalidates it everywhere.
    """
    if config_service is None:
        return False
    return await read_platform_feature_flag(CONFIG.ENABLE_KH_SCOPE_LISTING, config_service, use_cache=True)


async def is_kh_exact_totals_enabled(config_service: Optional["ConfigurationService"]) -> bool:
    """Whether All Records counts every item of a long list (``ENABLE_KH_EXACT_TOTALS``) or stops at a cap. Defaults to
    DISABLED. Read on every listing page, through the config cache; a save in Labs invalidates it everywhere."""
    if config_service is None:
        return False
    return await read_platform_feature_flag(CONFIG.ENABLE_KH_EXACT_TOTALS, config_service, use_cache=True)


async def is_search_rerank_enabled(config_service: ConfigurationService | None = None) -> bool:
    """Whether chat and agent searches outside a Private mode rerank with the deployment's
    rerank service (``ENABLE_SEARCH_RERANK``). Read on every such search, through the config
    cache; a save in Labs invalidates it everywhere. Defaults to DISABLED, and settings that
    cannot be read answer disabled too: nothing is sent."""
    if config_service is None:
        return False
    return await read_platform_feature_flag(CONFIG.ENABLE_SEARCH_RERANK, config_service, use_cache=True)


PARSE_NOW_DEFAULT_WAIT_SECONDS = 55
# A read that waits must still answer inside a minute.
PARSE_NOW_MAX_WAIT_SECONDS = 55


async def parse_now_wait_seconds(config_service: ConfigurationService | None = None) -> int:
    """How long a read of a record that is not indexed waits for it to be parsed;
    0 means the feature is off. ``parseNowEnabled: false`` turns it off, and
    ``parseNowWaitSeconds`` sets the wait (zero or less = off, else 1..55). A missing or
    unusable value is the default, 55. Read through the config cache."""
    blob = await _artifact_blob(config_service)
    if blob.get("parseNowEnabled") is False:
        return 0
    raw = blob.get("parseNowWaitSeconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return PARSE_NOW_DEFAULT_WAIT_SECONDS
    if raw <= 0:
        return 0
    return int(max(1, min(PARSE_NOW_MAX_WAIT_SECONDS, raw)))
