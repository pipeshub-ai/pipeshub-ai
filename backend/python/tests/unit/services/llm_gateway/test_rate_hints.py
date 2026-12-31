"""Reading a provider's stated rate limits from response headers."""

from datetime import datetime, timezone

import pytest

from app.services.llm_gateway.rate_hints import parse_rate_hints

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _parse(headers: dict[str, str]):  # noqa: ANN202
    return parse_rate_hints(headers.get, now=NOW)


def test_openai_headers() -> None:
    hints = _parse({
        "x-ratelimit-limit-requests": "600", "x-ratelimit-remaining-requests": "540", "x-ratelimit-reset-requests": "6s",
        "x-ratelimit-limit-tokens": "100000", "x-ratelimit-remaining-tokens": "20000", "x-ratelimit-reset-tokens": "48s",
    })
    assert hints is not None
    assert (hints.requests_per_minute, hints.tokens_per_minute) == (600, 100_000)
    assert (hints.left, hints.left_reset_s) == (0.2, 48)


def test_anthropic_headers_take_the_smaller_token_limit() -> None:
    hints = _parse({
        "anthropic-ratelimit-requests-limit": "50", "anthropic-ratelimit-requests-remaining": "49",
        "anthropic-ratelimit-requests-reset": "2026-01-01T00:00:02Z",
        "anthropic-ratelimit-tokens-limit": "90000", "anthropic-ratelimit-input-tokens-limit": "30000",
    })
    assert hints is not None
    assert (hints.requests_per_minute, hints.tokens_per_minute, hints.left_reset_s) == (50, 30_000, 2)


@pytest.mark.parametrize(("remaining", "reset"), [("14370", "2m59.56s"), ("14000", "20h")])
def test_a_daily_limit_is_not_read_as_a_minute_limit(remaining: str, reset: str) -> None:
    hints = _parse({
        "x-ratelimit-limit-requests": "14400", "x-ratelimit-remaining-requests": remaining,
        "x-ratelimit-reset-requests": reset,
    })
    assert hints is not None and hints.requests_per_minute is not None
    assert hints.requests_per_minute == pytest.approx(10, rel=0.05)


@pytest.mark.parametrize("value", ["", "abc", "-1", "0", "nan", "inf", "1e30", "9" * 200])
def test_a_malformed_limit_is_not_stated(value: str) -> None:
    assert _parse({"x-ratelimit-limit-requests": value, "x-ratelimit-remaining-requests": "1"}) is None


@pytest.mark.parametrize("reset", ["soon", "1767225600", "9" * 80, "1s1s1s1s1s1s1s"])
def test_a_malformed_reset_is_ignored(reset: str) -> None:
    hints = _parse({
        "x-ratelimit-limit-requests": "60", "x-ratelimit-remaining-requests": "30", "x-ratelimit-reset-requests": reset,
    })
    assert hints is not None and (hints.requests_per_minute, hints.left, hints.left_reset_s) == (60, 0.5, None)


def test_anthropic_output_tokens_only_say_how_much_is_left() -> None:
    output = {
        "anthropic-ratelimit-output-tokens-limit": "8000", "anthropic-ratelimit-output-tokens-remaining": "400",
        "anthropic-ratelimit-output-tokens-reset": "2026-01-01T00:00:30Z",
    }
    hints = _parse({
        **output, "anthropic-ratelimit-input-tokens-limit": "30000", "anthropic-ratelimit-input-tokens-remaining": "29000",
    })
    assert hints is not None
    assert (hints.tokens_per_minute, hints.left, hints.left_reset_s) == (30_000, 0.05, 30)
    alone = _parse(output)
    assert alone is not None and (alone.requests_per_minute, alone.tokens_per_minute, alone.left) == (None, None, 0.05)


def test_no_headers() -> None:
    assert _parse({"content-type": "application/json"}) is None
