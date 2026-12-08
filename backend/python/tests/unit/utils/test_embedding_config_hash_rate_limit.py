"""The cache key of an embedding client follows what decides how the client is built: whether a rate limit is configured, not its value."""

from __future__ import annotations

from typing import Any

from app.utils.aimodels import embedding_config_hash


def _entry(rate_limit: dict[str, Any] | None) -> list[dict[str, Any]]:
    configuration: dict[str, Any] = {"model": "m", "endpoint": "http://10.0.0.5:8000/v1", "apiKey": "k"}
    if rate_limit is not None:
        configuration["rateLimit"] = rate_limit
    return [{"provider": "openAICompatible", "isDefault": True, "configuration": configuration}]


def test_gaining_a_limit_changes_the_key_so_a_cached_client_is_built_again() -> None:
    assert embedding_config_hash(_entry(None)) != embedding_config_hash(_entry({"requestsPerMinute": 60}))


def test_changing_the_limit_value_keeps_the_client() -> None:
    assert embedding_config_hash(_entry({"requestsPerMinute": 60})) == embedding_config_hash(_entry({"requestsPerMinute": 120}))


def test_an_unusable_limit_is_no_limit() -> None:
    assert embedding_config_hash(_entry(None)) == embedding_config_hash(_entry({"requestsPerMinute": "many"}))
