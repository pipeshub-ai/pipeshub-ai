"""A private endpoint with a configured rate limit is a rate-limited provider for every consumer, not only the client factory:
indexing keeps the gateway (the 429 policy), the dimension probe pays like any embedding call, and retrieval does not treat the
client as local."""

from __future__ import annotations

from typing import Any

import pytest

from app.utils.aimodels import is_local_cpu_embedding_provider, rate_limit_of
from tests.support.vectorstore_world import make_vectorstore

PRIVATE = "http://10.0.0.5:4000/v1"


def _configuration(rate_limit: dict[str, Any] | None) -> dict[str, Any]:
    c: dict[str, Any] = {"endpoint": PRIVATE, "model": "m"}
    if rate_limit is not None:
        c["rateLimit"] = rate_limit
    return c


@pytest.mark.parametrize(("limit", "local"), [(None, True), ({"requestsPerMinute": 60}, False)])
def test_the_vector_store_classifies_the_active_client_with_its_configured_limit(limit: dict[str, Any] | None, local: bool) -> None:
    vs = make_vectorstore()
    vs.embedding_provider = "litellmProxy"
    vs.embedding_endpoint = PRIVATE
    vs._embedding_entry = {"provider": "litellmProxy", "configuration": _configuration(limit)}  # the entry the limits are applied to
    assert vs._is_local_cpu_embedding() is local


def test_the_classifier_agrees_for_the_same_configuration_everywhere() -> None:
    limited, free = _configuration({"requestsPerMinute": 60}), _configuration(None)
    assert not is_local_cpu_embedding_provider("litellmProxy", PRIVATE, rate_limit_of(limited))
    assert is_local_cpu_embedding_provider("litellmProxy", PRIVATE, rate_limit_of(free))

