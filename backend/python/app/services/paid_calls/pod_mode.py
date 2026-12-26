"""``parsing.podMode``: where a parsing pod's paid calls run.

``remoteLegacy`` (the default): the parsing process makes its own paid calls, as it always has. ``remotePaidCore``: a
record's calls go to the trusted core's endpoint, and the in-process paid-call entry points raise unless the record
fell back to the legacy path (``tripwire``). Anything else fails at start: an unknown mode never degrades silently.
"""

from __future__ import annotations

import enum
import os

POD_MODE_ENV = "PARSING_POD_MODE"


class PodMode(enum.StrEnum):
    REMOTE_LEGACY = "remoteLegacy"
    REMOTE_PAID_CORE = "remotePaidCore"


class InvalidPodMode(ValueError):
    pass


def parse_pod_mode(raw: str | None) -> PodMode:
    value = (raw or "").strip()
    if not value:
        return PodMode.REMOTE_LEGACY
    try:
        return PodMode(value)
    except ValueError:
        allowed = ", ".join(m.value for m in PodMode)
        raise InvalidPodMode(f"{POD_MODE_ENV}={value!r} is not one of: {allowed}") from None


def pod_mode() -> PodMode:
    return parse_pod_mode(os.environ.get(POD_MODE_ENV))
