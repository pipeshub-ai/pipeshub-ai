"""The suite's ``SECRET_KEY``, and a fixture for a test that compares something derived from it with a recording.

``tests/conftest.py`` only sets the key when the environment holds none, so on a machine with its own key every value
derived from it (a prompt's ``<cache-scope id=…/>`` line) differs from the recorded one.
"""

from __future__ import annotations

import pytest

TEST_SECRET_KEY = "78aa78e734a5383b62cd145ce0e7037fa5496d3b899200385dd1cc44b2f70421"


@pytest.fixture
def deployment_key_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai_mode import cache_params
    from app.utils.encryption.secret_key_ring import PLATFORM_KEY_ENVS

    for name in PLATFORM_KEY_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SECRET_KEY", TEST_SECRET_KEY)
    # The process keeps the first key it derived: read past that cache, and leave it as it was for the next test.
    monkeypatch.setattr(cache_params, "_salt_key", cache_params._salt_key.__wrapped__)
