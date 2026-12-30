"""Autotune settings from the environment."""

from __future__ import annotations

import logging

import pytest

from app.services.vector_db.layout_autotune.settings import (
    ALLOW_LOSSY_ENV,
    DEFAULT_MIN_INTERVAL_S,
    MIN_INTERVAL_ENV,
    MIN_INTERVAL_FLOOR_S,
    MODE_ENV,
    AutotuneSettings,
    Mode,
)
from app.services.vector_db.storage_layout import (
    BINARY_ENCODING_ENV,
    BINARY_QUERY_ENCODING_ENV,
    PRESET_ENV,
    QUANTIZATION_ENV,
    TIER_ENVS,
    TURBO_BITS_ENV,
)

LOG = logging.getLogger("test")


def settings(**env: str) -> AutotuneSettings:
    return AutotuneSettings.from_env(LOG, env)


def test_defaults_act_on_evidence_without_losing_accuracy() -> None:
    s = settings()
    assert s.mode == Mode.AUTO and not s.allow_lossy and not s.operator_owned
    assert s.min_interval_s == DEFAULT_MIN_INTERVAL_S


@pytest.mark.parametrize("raw, mode", [("auto", Mode.AUTO), ("PLAN", Mode.PLAN), (" off ", Mode.OFF)])
def test_mode(raw, mode) -> None:
    assert settings(**{MODE_ENV: raw}).mode == mode


def test_an_unknown_mode_only_plans(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert settings(**{MODE_ENV: "yes"}).mode == Mode.PLAN
    assert "vector_storage.autotune.bad_setting" in caplog.text


def test_lossy_is_opt_in() -> None:
    assert settings(**{ALLOW_LOSSY_ENV: "true"}).allow_lossy


@pytest.mark.parametrize("raw, expected", [("60", MIN_INTERVAL_FLOOR_S), ("7200", 7200.0),
                                           ("soon", DEFAULT_MIN_INTERVAL_S)])
def test_min_interval_has_a_floor_and_a_fallback(raw, expected) -> None:
    assert settings(**{MIN_INTERVAL_ENV: raw}).min_interval_s == expected


@pytest.mark.parametrize("name", [PRESET_ENV, TIER_ENVS["quantized"], TIER_ENVS["hnsw"], TIER_ENVS["payload_indexes"]])
def test_a_placement_setting_makes_the_layout_the_operators(name) -> None:
    assert settings(**{name: "x"}).operator_owned
    assert not settings(**{name: "  "}).operator_owned


@pytest.mark.parametrize("name", [QUANTIZATION_ENV, BINARY_ENCODING_ENV, BINARY_QUERY_ENCODING_ENV, TURBO_BITS_ENV])
def test_a_quantization_setting_keeps_the_quantization_but_not_the_placement(name) -> None:
    """VECTOR_QUANTIZATION=turbo alone left the test site's copy and graph cold, with the autotuner asleep."""
    chosen = settings(**{name: "x"})
    assert chosen.quantization_owned and not chosen.operator_owned
    assert not settings(**{name: "  "}).quantization_owned


@pytest.mark.parametrize("value", ["default", " Default "])
def test_the_default_preset_leaves_the_layout_to_the_autotuner(value) -> None:
    assert not settings(**{PRESET_ENV: value}).operator_owned


@pytest.mark.parametrize("raw, expected", [("6G", True), ("2400m", True), ("", False), ("plenty", False)])
def test_the_budget_needs_qdrant_memory_limit(raw, expected) -> None:
    assert settings(QDRANT_MEMORY_LIMIT=raw).memory_limit_set is expected
    assert settings().memory_limit_set is False
