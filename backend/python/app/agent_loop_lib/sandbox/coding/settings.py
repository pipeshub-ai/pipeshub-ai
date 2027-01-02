"""Sandbox settings: a single place to parse env-based configuration for
the coding sandbox — replaces the duplicated env reads scattered across
``sandbox_bridge.py`` and ``app/sandbox/manager.py``.

Phase 1 (``EnvSandboxSettingsLoader``): reads from process environment,
same vars the legacy stack used (``SANDBOX_MODE``, ``SANDBOX_DOCKER_IMAGE``,
``SANDBOX_EGRESS_NETWORK``, ``SANDBOX_PIP_INDEX_URL``, ``SANDBOX_NPM_REGISTRY``,
``SANDBOX_ALLOW_NETWORK``, ``E2B_API_KEY``, plus ``SANDBOX_EGRESS_ALLOW_CIDRS``).
The capacity variables (``SANDBOX_MAX_TOTAL``, ``SANDBOX_MAX_PER_ORG``,
``SANDBOX_MIN_TOTAL``, ``SANDBOX_MEMORY_SHARE``, ``SANDBOX_CPU_FACTOR``,
``SANDBOX_HOST_*``) are parsed by ``sandbox/capacity.py``; unset means the
ceiling is sized from the machine. The live limit's (``SANDBOX_LIVE_*``,
``SANDBOX_HOST_MEM_*``, ``SANDBOX_HOST_CPU_*``, ``SANDBOX_MEMORY_OVERCOMMIT``)
are parsed by ``sandbox/live_settings.py``.

Phase 4 (``ConfigServiceSandboxSettingsLoader``): per-org settings through
``ConfigurationService`` — interface defined here, body raises
``NotImplementedError`` until wired.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from app.agent_loop_lib.sandbox.capacity import CapacitySettings
from app.agent_loop_lib.sandbox.coding.base import SandboxContext
from app.agent_loop_lib.sandbox.coding.egress_firewall import parse_cidrs
from app.utils.env_flags import SANDBOX_ALLOW_NETWORK, env_flag

__all__ = [
    "SandboxSettings",
    "SandboxUnavailableError",
    "SharedSandboxConfig",
    "SandboxSettingsLoader",
    "EnvSandboxSettingsLoader",
    "ConfigServiceSandboxSettingsLoader",
    "resolve_sandbox_mode",
    "max_run_timeout_from_env",
]

logger = logging.getLogger(__name__)

# `load()` runs on every agent build, so this warns once per process — a
# per-request line would bury the logs and get filtered out, which is the
# same as not warning at all.
_warned_about_host_isolation = False

_ENV_SANDBOX_MODE = "SANDBOX_MODE"
_ENV_ALLOW_LOCAL = "SANDBOX_ALLOW_LOCAL"
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}

# `SANDBOX_MODE` value -> backend name. The only accepted spellings; anything
# else is a misconfiguration rather than a hint to guess from.
_SANDBOX_MODES = {"LOCAL": "local", "DOCKER": "docker", "E2B": "e2b", "BROKER": "broker", "BOXD": "boxd"}
_SUPPORTED_MODES_TEXT = ", ".join(sorted(_SANDBOX_MODES.values()))


class SandboxUnavailableError(ValueError):
    """No code-execution backend can be built from the current configuration.

    Raised when `SANDBOX_MODE` is unset or not a supported value. Subclasses
    `ValueError` so callers that already treated a bad mode as a config error
    keep working; the point of the dedicated type is that tool loaders can
    catch it and drop the sandbox tools instead of failing the whole chat.
    """


def resolve_sandbox_mode() -> str:
    """`SANDBOX_MODE` -> backend name (`local`, `docker`, `e2b`, `broker`, `boxd`), failing closed.

    Unset or blank means no backend: the previous fallback to `local` ran
    model-generated code as a subprocess of this service whenever an
    operator forgot the variable, which is the least isolated option chosen
    by omission. An unknown value is rejected for the same reason, since
    `SANDBOX_MODE=docekr` would otherwise silently downgrade to host
    execution while the operator believes it is containerised. `local`
    additionally needs `SANDBOX_ALLOW_LOCAL=true`: it runs code with this
    service's UID, network and filesystem, and on Linux the bwrap wrapper
    is absent from every image, so one copied `.env` line must not be
    enough to turn it on in a shared deployment.

    Blank reads as unset rather than invalid, matching how shell and
    Compose `${VAR:-default}` treat an empty value.
    """
    configured = os.environ.get(_ENV_SANDBOX_MODE)
    mode_raw = (configured or "").strip().upper()

    if not mode_raw:
        raise SandboxUnavailableError(
            f"{_ENV_SANDBOX_MODE} is not set, so code execution is disabled. "
            f"Set it to one of: {_SUPPORTED_MODES_TEXT}. 'broker', 'docker', 'e2b' "
            f"and 'boxd' isolate generated code; 'local' runs it as a subprocess of this "
            f"service and must be chosen explicitly."
        )

    backend = _SANDBOX_MODES.get(mode_raw)
    if backend is None:
        logger.error(
            "%s=%r is not a supported coding sandbox; code execution is disabled "
            "until it is set to one of: %s",
            _ENV_SANDBOX_MODE, configured, _SUPPORTED_MODES_TEXT,
        )
        raise SandboxUnavailableError(
            f"{_ENV_SANDBOX_MODE}={configured!r} is not a supported coding "
            f"sandbox, so code execution is disabled. Use one of: "
            f"{_SUPPORTED_MODES_TEXT}."
        )

    if backend == "local":
        if not _local_mode_allowed():
            raise SandboxUnavailableError(
                f"{_ENV_SANDBOX_MODE}=local runs generated code as a subprocess "
                f"of this service with no container isolation, so it is refused "
                f"unless {_ENV_ALLOW_LOCAL}=true is also set. Set that only on a "
                f"single-user development machine; otherwise use broker, docker, e2b or boxd."
            )
        _warn_about_host_isolation()
    return backend


def _local_mode_allowed() -> bool:
    # Opt-in, so only an explicit truthy value counts; a typo stays refused.
    raw = os.environ.get(_ENV_ALLOW_LOCAL, "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def _warn_about_host_isolation() -> None:
    global _warned_about_host_isolation
    if _warned_about_host_isolation:
        return
    _warned_about_host_isolation = True
    from app.agent_loop_lib.sandbox.confinement import (
        confinement_available,
        report_unconfined_local_mode,
    )

    logger.warning(
        "%s=local with %s=true: model-generated code runs as a subprocess of "
        "this service (isolation=host, kernel confinement %s). Development "
        "only; use %s=broker, docker, e2b or boxd for container isolation.",
        _ENV_SANDBOX_MODE, _ENV_ALLOW_LOCAL,
        "available" if confinement_available() else "UNAVAILABLE (no bwrap/sandbox-exec)",
        _ENV_SANDBOX_MODE,
    )
    report_unconfined_local_mode()


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


_warned_float_values: set[tuple[str, str]] = set()


def _env_float(key: str, default: float) -> float:
    """A duration in seconds. Not a number, not finite or below 0 is the
    default, with one warning: ``nan`` would make a slot wait never end and
    spin, and a negative timeout would fail every call."""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    if (key, raw) not in _warned_float_values:
        _warned_float_values.add((key, raw))
        logger.warning("Ignoring %s=%r: use a number of seconds, 0 or more; using %g", key, raw, default)
    return default


ENV_MAX_RUN_TIMEOUT_S = "SANDBOX_MAX_RUN_TIMEOUT_S"
DEFAULT_MAX_RUN_TIMEOUT_S = 300.0
_MIN_MAX_RUN_TIMEOUT_S = 10.0
_MAX_MAX_RUN_TIMEOUT_S = 3600.0
# Raw values already warned about; `load()` runs on every agent build.
_warned_run_timeout_values: set[str] = set()


def max_run_timeout_from_env(env: Any = None) -> float:
    """`SANDBOX_MAX_RUN_TIMEOUT_S`: the most seconds one code run may take.

    Always finite: the Docker proxy removes sandbox containers older than
    this cap plus a margin, so a cap that could be switched off would let it
    remove runs still in progress. Missing → 300. Not a number or `<= 0` →
    300, and values outside 10..3600 are moved to the nearest bound; both
    warn once per process. The Docker proxy parses the same variable the
    same way (it cannot import this module).
    """
    env = os.environ if env is None else env
    raw = env.get(ENV_MAX_RUN_TIMEOUT_S)
    if raw is None or not raw.strip():
        return DEFAULT_MAX_RUN_TIMEOUT_S
    try:
        value = float(raw.strip())
    except ValueError:
        value = math.nan
    if math.isnan(value) or value <= 0:
        used = DEFAULT_MAX_RUN_TIMEOUT_S
    else:
        used = min(max(value, _MIN_MAX_RUN_TIMEOUT_S), _MAX_MAX_RUN_TIMEOUT_S)
    if used != value and raw not in _warned_run_timeout_values:
        _warned_run_timeout_values.add(raw)
        logger.warning(
            "%s=%r is outside %g..%g; using %g", ENV_MAX_RUN_TIMEOUT_S, raw,
            _MIN_MAX_RUN_TIMEOUT_S, _MAX_MAX_RUN_TIMEOUT_S, used,
        )
    return used


class GovernorSettings(BaseModel):
    """The explicit caps from ``SANDBOX_MAX_TOTAL`` and ``SANDBOX_MAX_PER_ORG``,
    as ``sandbox/capacity.py`` parses them, for logs. ``None`` means not set:
    the total is then sized from the machine. A per-org cap of ``0`` means
    none. The governor reads the environment itself."""

    max_total_sandboxes: int | None = None
    max_per_org: int | None = None


class SandboxSettings(BaseModel):
    """Unified, validated configuration for the coding sandbox subsystem.

    ``backend_options`` carries per-backend config dicts validated by each
    factory's ``config_model`` at registration time.  The typed
    ``local``/``e2b``/``docker`` fields in ``CodingSandboxConfig`` are
    merged as defaults (backward compat); explicit ``backend_options``
    entries win."""

    backend: str = "local"
    backend_options: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Off unless an operator opts in: with it on, generated code (which a
    # prompt-injected document can steer) gets an outbound connection.
    allow_network: bool = False
    max_concurrent_per_request: int = 5
    max_lifetime_s: float = 1800.0
    provision_timeout_s: float = 60.0
    # How long a code run waits for a free governor slot before it fails.
    slot_wait_s: float = 120.0
    # The most seconds one code run may take; a larger requested timeout is
    # lowered to this (see `max_run_timeout_from_env`).
    max_run_timeout_s: float = DEFAULT_MAX_RUN_TIMEOUT_S
    governor: GovernorSettings = Field(default_factory=GovernorSettings)


class SharedSandboxConfig(BaseModel):
    """Settings that apply to every backend, handed to each factory as
    ``shared``.

    A typed model rather than a duck-typed object: factories read these
    with `getattr`, so a renamed or misspelled field would otherwise
    degrade to `None` — silently dropping the package allowlist, which
    fails open.
    """

    package_allowlist: list[str] | None = None
    package_denylist: list[str] = Field(default_factory=list)
    allow_network_on_install: bool = True
    # Ceiling for provider-side TTLs (see `E2BCodingSandboxFactory._effective_ttl_s`).
    max_lifetime_s: float | None = None


@runtime_checkable
class SandboxSettingsLoader(Protocol):
    """Async settings loader — implementations read from env, config
    service, or test fixtures."""

    async def load(self, ctx: SandboxContext) -> SandboxSettings: ...


class EnvSandboxSettingsLoader:
    """Phase 1: reads ``SANDBOX_MODE``, ``SANDBOX_DOCKER_IMAGE``, etc. from
    the process environment.  ``ctx`` is accepted for interface compliance
    but ignored (env vars are process-global, not per-org)."""

    # Same env vars sandbox_bridge.py reads today
    _ENV_SANDBOX_MODE = "SANDBOX_MODE"
    _ENV_DOCKER_IMAGE = "SANDBOX_DOCKER_IMAGE"
    _ENV_EGRESS_NETWORK = "SANDBOX_EGRESS_NETWORK"
    _ENV_PIP_INDEX_URL = "SANDBOX_PIP_INDEX_URL"
    _ENV_NPM_REGISTRY = "SANDBOX_NPM_REGISTRY"
    _ENV_EGRESS_ALLOW_CIDRS = "SANDBOX_EGRESS_ALLOW_CIDRS"
    _ENV_E2B_API_KEY = "E2B_API_KEY"
    _ENV_MAX_TOTAL = "SANDBOX_MAX_TOTAL"
    _ENV_MAX_PER_ORG = "SANDBOX_MAX_PER_ORG"
    _ENV_MAX_CONCURRENT = "SANDBOX_MAX_CONCURRENT_PER_REQUEST"
    _ENV_MAX_LIFETIME_S = "SANDBOX_MAX_LIFETIME_S"
    _ENV_PROVISION_TIMEOUT_S = "SANDBOX_PROVISION_TIMEOUT_S"
    _ENV_SLOT_WAIT_S = "SANDBOX_SLOT_WAIT_S"

    _DEFAULT_DOCKER_IMAGE = "pipeshub/sandbox:latest"
    _DEFAULT_EGRESS_NETWORK = "pipeshub_sandbox_egress"
    _DEFAULT_PIP_INDEX_URL = "https://pypi.org/simple"
    _DEFAULT_NPM_REGISTRY = "https://registry.npmjs.org"

    async def load(self, ctx: SandboxContext) -> SandboxSettings:
        backend = self._resolve_backend()

        backend_options: dict[str, dict[str, Any]] = {}

        if backend in ("docker", "broker"):
            backend_options[backend] = {
                "image": os.environ.get(self._ENV_DOCKER_IMAGE) or self._DEFAULT_DOCKER_IMAGE,
                "egress_network": os.environ.get(self._ENV_EGRESS_NETWORK) or self._DEFAULT_EGRESS_NETWORK,
                "pip_index_url": os.environ.get(self._ENV_PIP_INDEX_URL) or self._DEFAULT_PIP_INDEX_URL,
                "npm_registry": os.environ.get(self._ENV_NPM_REGISTRY) or self._DEFAULT_NPM_REGISTRY,
                "egress_allow_cidrs": list(parse_cidrs(os.environ.get(self._ENV_EGRESS_ALLOW_CIDRS))),
            }
        allow_network = env_flag(SANDBOX_ALLOW_NETWORK)
        if backend == "e2b":
            # E2B spells the code's egress `allow_internet_access`. The API key
            # deliberately never enters `SandboxSettings`: this model is logged
            # and dumped freely, and `backend_options` is `dict[str, Any]` with
            # no `SecretStr` to hide behind — `E2BCodingSandboxFactory` reads
            # `E2B_API_KEY` itself.
            backend_options["e2b"] = {"allow_internet_access": allow_network}

        caps = CapacitySettings.from_env()
        return SandboxSettings(
            backend=backend,
            backend_options=backend_options,
            allow_network=allow_network,
            max_concurrent_per_request=_env_int(self._ENV_MAX_CONCURRENT, 5),
            max_lifetime_s=_env_float(self._ENV_MAX_LIFETIME_S, 1800.0),
            provision_timeout_s=_env_float(self._ENV_PROVISION_TIMEOUT_S, 60.0),
            slot_wait_s=_env_float(self._ENV_SLOT_WAIT_S, 120.0),
            max_run_timeout_s=max_run_timeout_from_env(),
            governor=GovernorSettings(
                max_total_sandboxes=caps.max_total, max_per_org=caps.max_per_org,
            ),
        )


    def _resolve_backend(self) -> str:
        return resolve_sandbox_mode()


class ConfigServiceSandboxSettingsLoader:
    """Phase 4 stub: per-org settings through ``ConfigurationService``.

    Not wired until Phase 4 — instantiating and calling ``load()`` raises
    ``NotImplementedError`` with a clear message rather than silently
    returning defaults, so misconfiguration is caught early."""

    async def load(self, ctx: SandboxContext) -> SandboxSettings:
        raise NotImplementedError(
            "ConfigServiceSandboxSettingsLoader is a Phase 4 stub — "
            "use EnvSandboxSettingsLoader for Phase 1."
        )
