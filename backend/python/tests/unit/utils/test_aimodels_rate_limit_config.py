"""``configuration.rateLimit`` as the indexing and query paths read it.

The admin API stores the provider's per-minute limits for an embedding model as
``{"requestsPerMinute": int, "tokensPerMinute": int}``. ``rate_limit_of`` reads that back: a missing or
empty value is no limit, a malformed one is no limit with one warning, and it never raises.
Editing a limit is not a change of model, so ``embedding_config_hash`` ignores it.
"""

from __future__ import annotations

import math
from typing import Any
from unittest.mock import patch

import pytest

from app.utils import aimodels
from app.utils.aimodels import (
    RATE_LIMIT_MAX,
    RateLimits,
    embedding_config_hash,
    rate_limit_of,
)
from tests.support.log_capture import assert_not_logged_mock

pytestmark = pytest.mark.unit


def _read(rate_limit: object) -> tuple[RateLimits | None, list[Any]]:
    """The reader's answer and the warnings it logged."""
    with patch.object(aimodels.logger, "warning") as warning:
        return rate_limit_of({"model": "m", "rateLimit": rate_limit}), warning.call_args_list


@pytest.mark.parametrize(
    "configuration",
    [None, {}, {"model": "m"}, {"rateLimit": None}, "not a mapping", [], 5],
)
def test_rate_limit_of_no_limit_when_absent(configuration) -> None:
    with patch.object(aimodels.logger, "warning") as warning:
        assert rate_limit_of(configuration) is None
    warning.assert_not_called()


@pytest.mark.parametrize(
    "rate_limit",
    [{}, {"requestsPerMinute": None, "tokensPerMinute": None}, {"requestsPerMinute": None}],
)
def test_rate_limit_of_empty_or_all_null_is_no_limit_without_a_warning(rate_limit) -> None:
    answer, warnings = _read(rate_limit)
    assert answer is None
    assert warnings == []


@pytest.mark.parametrize(
    ("rate_limit", "expected"),
    [
        ({"requestsPerMinute": 3000}, RateLimits(rpm=3000, tpm=None)),
        ({"tokensPerMinute": 1_000_000}, RateLimits(rpm=None, tpm=1_000_000)),
        (
            {"requestsPerMinute": 3000, "tokensPerMinute": 1_000_000},
            RateLimits(rpm=3000, tpm=1_000_000),
        ),
        ({"requestsPerMinute": 1, "tokensPerMinute": RATE_LIMIT_MAX}, RateLimits(rpm=1, tpm=RATE_LIMIT_MAX)),
        ({"requestsPerMinute": 3000, "tokensPerMinute": None}, RateLimits(rpm=3000, tpm=None)),
    ],
)
def test_rate_limit_of_reads_the_two_keys(rate_limit, expected) -> None:
    answer, warnings = _read(rate_limit)
    assert answer == expected
    assert warnings == []


def test_rate_limit_of_accepts_an_integral_float_as_an_int() -> None:
    answer, warnings = _read({"requestsPerMinute": 3000.0, "tokensPerMinute": 1e6})
    assert answer == RateLimits(rpm=3000, tpm=1_000_000)
    assert type(answer.rpm) is int
    assert warnings == []


@pytest.mark.parametrize(
    "bad",
    [
        3000.5,
        True,
        False,
        [3000],
        {"n": 1},
        "3000",
        "",
        0,
        -1,
        RATE_LIMIT_MAX + 1,
        1e10,
        math.nan,
        math.inf,
        -math.inf,
    ],
)
@pytest.mark.parametrize("key", ["requestsPerMinute", "tokensPerMinute"])
def test_rate_limit_of_a_bad_value_is_no_limit_with_one_warning(key, bad) -> None:
    answer, warnings = _read({key: bad, "requestsPerMinute" if key != "requestsPerMinute" else "tokensPerMinute": 100})
    assert answer is None
    assert len(warnings) == 1
    assert key in str(warnings[0])


def test_rate_limit_of_a_warning_names_the_key_never_the_value() -> None:
    with patch.object(aimodels, "logger") as logger:
        answer = rate_limit_of({"model": "m", "rateLimit": {"requestsPerMinute": "SENTINEL-9F3A", "burst-7C1E": "SENTINEL-2B8D"}})
    assert answer is None
    assert "requestsPerMinute" in str(logger.warning.call_args_list)  # the warning says which key
    assert_not_logged_mock(logger, "SENTINEL-9F3A", "SENTINEL-2B8D")  # and carries neither value, in any case


@pytest.mark.parametrize("bad", ["fast", 3000, True, [1, 2]])
def test_rate_limit_of_a_value_that_is_not_an_object_is_no_limit_with_one_warning(bad) -> None:
    answer, warnings = _read(bad)
    assert answer is None
    assert len(warnings) == 1


def test_rate_limit_of_ignores_an_unknown_key_with_one_warning() -> None:
    answer, warnings = _read({"requestsPerMinute": 3000, "burst": 10})
    assert answer == RateLimits(rpm=3000, tpm=None)
    assert len(warnings) == 1
    assert "burst" in str(warnings[0])


@pytest.mark.parametrize("short", [{"rpm": 3000}, {"rpm": 1, "tpm": 2}, {"tokenPerMinute": 5}])
def test_rate_limit_of_the_short_or_misspelt_keys_are_no_limit(short) -> None:
    answer, warnings = _read(short)
    assert answer is None
    assert len(warnings) == 1


def test_rate_limit_of_never_raises_on_hostile_input() -> None:
    class Hostile(dict):
        def get(self, *_args: object, **_kwargs: object) -> object:
            return object()

    for value in (Hostile(), {"requestsPerMinute": object()}, {"requestsPerMinute": 10**100}):
        with patch.object(aimodels.logger, "warning"):
            assert rate_limit_of({"rateLimit": value}) is None


def test_the_limits_are_immutable() -> None:
    limits = RateLimits(rpm=1, tpm=None)
    with pytest.raises(AttributeError):
        limits.rpm = 2  # type: ignore[misc]


@pytest.mark.parametrize(
    "rate_limit",
    [None, {}, {"requestsPerMinute": 3000}, {"requestsPerMinute": 5000, "tokensPerMinute": 9}, "junk"],
)
def test_embedding_config_hash_ignores_the_rate_limit(rate_limit) -> None:
    """A limit edit is not a model change: it must not rebuild the client or empty a cache."""
    base = {"provider": "openAI", "isDefault": True, "configuration": {"model": "m", "apiKey": "k"}}
    with_limit = {**base, "configuration": {**base["configuration"], "rateLimit": rate_limit}}
    assert embedding_config_hash([with_limit]) == embedding_config_hash([base])
