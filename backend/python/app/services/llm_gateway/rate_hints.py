"""The rate limits a model provider states in its response headers, read as untrusted input.

OpenAI's names (``x-ratelimit-limit-requests``, also sent by Azure OpenAI, Groq and most compatible gateways) and
Anthropic's (``anthropic-ratelimit-requests-limit``) are read. Limits are per minute unless the reset time says
otherwise: some providers state a daily request limit under the same name, and read as a per-minute one it would be
far too high (a daily limit hardly used yet still looks like one, until its reset is over a minute and a half away;
the window's cap and spacing bound what that costs). Anything malformed, negative or out of range is ignored, never guessed.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

_MAX_LIMIT = 10**9
_DAY_S = 86_400.0
_MINUTE_S = 60.0
# A reset further away than this cannot belong to a one-minute window.
_MINUTE_RESET_MAX_S = 90.0
_UNIT_S = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86_400.0}
_DURATION = re.compile(r"(?:\d{1,9}(?:\.\d{1,9})?(?:ms|[smhd])){1,5}")
_DURATION_PART = re.compile(r"(\d{1,9}(?:\.\d{1,9})?)(ms|[smhd])")

# (limit, remaining, reset) header names per dimension.
_REQUESTS = (
    ("x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests"),
    ("anthropic-ratelimit-requests-limit", "anthropic-ratelimit-requests-remaining", "anthropic-ratelimit-requests-reset"),
)
_TOKENS = (
    ("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens"),
    ("anthropic-ratelimit-tokens-limit", "anthropic-ratelimit-tokens-remaining", "anthropic-ratelimit-tokens-reset"),
    (
        "anthropic-ratelimit-input-tokens-limit", "anthropic-ratelimit-input-tokens-remaining",
        "anthropic-ratelimit-input-tokens-reset",
    ),
)
# Only how much is left of it is used: calls are sized by their input, which an output limit says nothing about.
_OUTPUT_TOKENS = (
    (
        "anthropic-ratelimit-output-tokens-limit", "anthropic-ratelimit-output-tokens-remaining",
        "anthropic-ratelimit-output-tokens-reset",
    ),
)


@dataclass(frozen=True)
class RateHints:
    """What one response said. ``None`` is "not stated". ``left`` is the smallest share (0 to 1) of a limit that remains,
    and ``left_reset_s`` how long until that limit is whole again."""

    requests_per_minute: float | None = None
    tokens_per_minute: float | None = None
    left: float | None = None
    left_reset_s: float | None = None


def _number(raw: str | None) -> float | None:
    if raw is None or len(raw) > 32:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _reset_seconds(raw: str | None, now: datetime) -> float | None:
    """``1s``, ``6m0s``, ``120ms``, plain seconds or an RFC 3339 time, as seconds from now."""
    if raw is None or len(raw) > 64:
        return None
    text = raw.strip()
    seconds: float | None = None
    if _DURATION.fullmatch(text):
        seconds = sum(float(n) * _UNIT_S[unit] for n, unit in _DURATION_PART.findall(text))
    elif (plain := _number(text)) is not None:
        seconds = plain
    else:
        try:
            at = datetime.fromisoformat(text)
        except ValueError:
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        seconds = max(0.0, (at - now).total_seconds())
    # An epoch timestamp or a nonsense value is not a wait.
    return seconds if seconds <= _DAY_S else None


def _dimension(
    get: Callable[[str], str | None], names: tuple[str, str, str], now: datetime
) -> tuple[float, float | None, float | None] | None:
    """(limit per minute, share left, reset seconds) of one limit, or None when it is not stated."""
    limit = _number(get(names[0]))
    if limit is None or not 1 <= limit <= _MAX_LIMIT:
        return None
    remaining = _number(get(names[1]))
    reset = _reset_seconds(get(names[2]), now)
    window = _MINUTE_S
    if reset is not None and reset > _MINUTE_RESET_MAX_S:
        # A limit that refills evenly states the time until it is full, so the window is that time scaled up by the share
        # used; one with a fixed window is at least as long as its reset.
        used = limit - min(remaining, limit) if remaining is not None else 0.0
        window = min(_DAY_S, max(reset, reset * limit / used if used >= 1 else _DAY_S))
    left = min(1.0, remaining / limit) if remaining is not None else None
    return limit * _MINUTE_S / window, left, reset


def parse_rate_hints(get: Callable[[str], str | None], *, now: datetime | None = None) -> RateHints | None:
    """The limits in a response's headers, or None when it states none. ``get`` looks a header up by lower-case name."""
    at = now or datetime.now(timezone.utc)
    lowest: tuple[float, float | None] | None = None
    rates: list[float | None] = []
    for family in (_REQUESTS, _TOKENS, _OUTPUT_TOKENS):
        stated = [d for names in family if (d := _dimension(get, names, at)) is not None]
        rates.append(min(d[0] for d in stated) if stated else None)
        for _, left, reset in stated:
            if left is not None and (lowest is None or left < lowest[0]):
                lowest = (left, reset)
    if rates[0] is None and rates[1] is None and lowest is None:
        return None
    return RateHints(rates[0], rates[1], lowest[0] if lowest else None, lowest[1] if lowest else None)
