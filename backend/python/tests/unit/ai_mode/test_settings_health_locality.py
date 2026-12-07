"""A model an admin saves is health-checked before it is stored. Under a Private floor the check lets a model marked
local through and refuses one that is not, in words about the setting being saved (not about a file)."""

from __future__ import annotations

import secrets

import pytest

from app.ai_mode import cache_params, runtime
from tests.support.ai_mode_world import ModeConfig

LOCAL_LLM = {"provider": "openAICompatible", "locality": "local",
             "configuration": {"model": "gemma", "endpoint": "http://10.0.0.5:8080/v1", "apiKey": "k"}}


@pytest.fixture(autouse=True)
def _cpu_floor(monkeypatch: pytest.MonkeyPatch) -> ModeConfig:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    monkeypatch.setenv("PIPESHUB_PRIVATE_AI_MODES", "true")
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    cache_params.reset_for_tests()
    config = ModeConfig(None, ai_models={"llm": []})
    runtime.remember_config_service(config)
    return config


async def test_a_model_marked_local_passes_the_private_mode_check(_cpu_floor: ModeConfig) -> None:
    from app.api.routes import health

    assert await health._private_mode_refusal("llm", dict(LOCAL_LLM)) is None


async def test_a_model_not_marked_local_is_refused_in_settings_words(_cpu_floor: ModeConfig) -> None:
    import json

    from app.api.routes import health

    unmarked = {k: v for k, v in LOCAL_LLM.items() if k != "locality"}
    response = await health._private_mode_refusal("llm", unmarked)
    assert response is not None and response.status_code == 400
    body = json.loads(response.body)
    assert body["code"] == "AI_MODE_MODEL_NOT_LOCAL"
    assert "wasn't processed" not in body["error"] and "reindex" not in body["error"]
    assert body["error"].startswith("This model can't be used here")
    assert "local" in body["error"]
