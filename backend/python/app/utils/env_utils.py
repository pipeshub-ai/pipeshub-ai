"""Environment-variable readers shared across every layer.

`app/agents/agent_loop/env_utils.py` already owned `env_bool`, but it sits in
the adapter layer -- reaching down into it from `app/utils/` would invert the
dependency direction (shared utilities must not import the agent loop). The
implementations live here; that module re-exports `env_bool` so its existing
callers are unaffected.

Both readers treat a malformed value as absent rather than raising: these run
while building a model for a live request, and refusing to answer because an
env var has a typo in it is worse than falling back to the shipped default.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping  # noqa: TC003
from typing import overload

from app.utils.logging_fields import log_once


def hf_hub_offline(environ: Mapping[str, str] = os.environ) -> bool:
    """True iff `huggingface_hub` would run in offline mode.

    Mirrors its own parsing: `HF_HUB_OFFLINE`, falling back to
    `TRANSFORMERS_OFFLINE` when the former is unset or empty, upper-cased and
    compared to `1/ON/YES/TRUE` with no `strip()`.
    """
    value = environ.get("HF_HUB_OFFLINE") or environ.get("TRANSFORMERS_OFFLINE") or ""
    return value.upper() in {"1", "ON", "YES", "TRUE"}


def env_bool(name: str, default: bool) -> bool:  # noqa: FBT001
    """True iff the env var `name` is `"true"` (case-insensitive).

    Absent -> `default`. Any non-`"true"` non-empty value -> False. This is
    the dominant pattern in the codebase:

        os.getenv("PIPESHUB_*", "true").strip().lower() == "true"
    """
    return os.getenv(name, str(default)).strip().lower() == "true"


_OFF_VALUES = frozenset({"false", "0", "no", "off"})


def enabled_unless_off(name: str) -> bool:
    """A feature that is on by default and that a deployment can turn off.

    Unset or blank is on (Compose passes `${NAME:-}` through as ""); "false",
    "0", "no" or "off" turns it off. It does not follow `HIGH_ACCURACY_MODE`:
    the mode is for features that cost more per question, and these are on
    for everyone.
    """
    return os.getenv(name, "").strip().lower() not in _OFF_VALUES


HIGH_ACCURACY_MODE_ENV_VAR = "HIGH_ACCURACY_MODE"


def high_accuracy_mode() -> bool:
    """``HIGH_ACCURACY_MODE=true``: features that may cost more compute,
    tokens or latency per question for better answers. Off by default; each
    feature reads it through `accuracy_feature_enabled`."""
    return env_bool(HIGH_ACCURACY_MODE_ENV_VAR, False)


def accuracy_feature_enabled(name: str) -> bool:
    """Whether the high-accuracy feature switched by env var `name` is on.

    Unset or blank follows `HIGH_ACCURACY_MODE`, so one setting turns on every
    such feature; set, it decides for that feature alone (`"true"` on, any
    other value off), so one feature can be measured or turned off by itself.
    Blank counts as unset because Compose passes `${NAME:-}` through as "".
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return high_accuracy_mode()
    return raw.strip().lower() == "true"


@overload
def env_int(name: str, default: int, *, lo: int | None = None, hi: int | None = None) -> int: ...
@overload
def env_int(name: str, default: None = None, *, lo: int | None = None, hi: int | None = None) -> int | None: ...
def env_int(
    name: str,
    default: int | None = None,
    *,
    lo: int | None = None,
    hi: int | None = None,
) -> int | None:
    """Integer value of the env var `name`, clamped to `[lo, hi]`.

    Absent, blank, or non-numeric -> `default` (which may be `None`, letting
    a caller distinguish "operator said nothing" from "operator said 0").
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def env_positive_int(name: str, default: int, *, once: bool = False) -> int:
    """Value of the env var `name` when it is an integer >= 1, else `default`.

    For caps, where clamping a typo'd 0 to some floor would silently reject
    nearly all traffic. A set but unusable value is logged; blank counts as unset.
    `once`: log it once per process, for a setting read on every request.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = 0
    if value < 1:
        if not once or log_once(f"{__name__}.env_positive_int.{name}"):
            logging.getLogger(__name__).warning(
                "%s=%r is not a positive integer; using the default %d", name, raw, default,
            )
        return default
    return value


def uvicorn_worker_healthcheck_timeout() -> int:
    """Seconds a uvicorn worker may go without answering its supervisor before
    it is killed and replaced (`UVICORN_WORKER_HEALTHCHECK_TIMEOUT_SECONDS`).

    uvicorn's own default is 5. A worker that is still loading models at
    startup, or is busy with a large document, does not answer that fast, so
    with more than one worker the supervisor killed healthy workers in a loop
    and each restart re-ran startup recovery.
    """
    return env_int("UVICORN_WORKER_HEALTHCHECK_TIMEOUT_SECONDS", 60, lo=5) or 60


def bind_host(default: str = "0.0.0.0") -> str:
    """Address a service listens on: ``PIPESHUB_BIND_HOST``, else ``default``: every interface (right inside a container,
    whose network is its own), or loopback for a service only its own container calls. A process started outside a
    container sets loopback here."""
    return (os.getenv("PIPESHUB_BIND_HOST") or "").strip() or default


def bind_port(default: int, service_var: str | None = None) -> int:
    """Port a service listens on: ``PIPESHUB_BIND_PORT`` (one per process, so a supervisor can pick it), else the service's own
    port variable, else ``default``. A blank or malformed value counts as unset, so it never stops the service."""
    for name in ("PIPESHUB_BIND_PORT", service_var):
        port = env_int(name) if name else None
        if port is not None and 0 < port < 65536:
            return port
    return default


__all__ = ["bind_host", "bind_port", "env_bool", "env_int", "env_positive_int", "uvicorn_worker_healthcheck_timeout"]
