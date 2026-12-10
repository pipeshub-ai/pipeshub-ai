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
    assert body["details"] == {"error_code": "AI_MODE_MODEL_NOT_LOCAL"}, "where Node reads the code it relays"
    # What Node's healthCheckModel reads; "not healthy" would read as an embedding change refused for stored vectors.
    assert body["status"] != "not healthy"
    message = body["message"]
    assert "wasn't processed" not in message and "reindex" not in message
    assert message.startswith("This model can't be used here")
    assert "local" in message


async def test_an_unreadable_mode_is_relayed_as_an_outage_not_a_refused_setting(
    _cpu_floor: ModeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Node relays a 503 as an outage only when its ``detail`` is a string (``unavailableBeforeCheck``). With no floor
    and no earlier read, a failed read decides nothing."""
    import json

    from app.api.routes import health

    monkeypatch.delenv("PIPESHUB_AI_MODE")
    unreadable = ModeConfig("cpu")
    unreadable.fail_reads = True
    runtime.remember_config_service(unreadable)
    unmarked = {k: v for k, v in LOCAL_LLM.items() if k != "locality"}
    response = await health._private_mode_refusal("llm", unmarked)
    assert response is not None and response.status_code == 503
    body = json.loads(response.body)
    assert isinstance(body["detail"], str) and body["detail"].startswith("This workspace's AI mode could not be read")


async def test_a_failed_check_of_a_local_model_never_calls_a_public_address(
    _cpu_floor: ModeConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a local model cannot be reached, the check does not try the public internet to explain why."""
    import httpx

    from app.api.routes import health

    called: list[str] = []

    async def outbound(*_: object, **__: object) -> bool:
        called.append("outbound")
        return True

    monkeypatch.setattr(health, "_probe_outbound_connectivity", outbound)
    for endpoint in ("http://llm.internal:8080/v1", "http://100.64.1.5:8080/v1", "http://gpu.lan:8080/v1",
                     "http://box.home.arpa:8080/v1"):
        entry = {"provider": "openAICompatible", "locality": "local",
                 "configuration": {"endpoint": endpoint, "model": "m"}}
        await health._model_setup_failed_response("LLM", entry, "m", httpx.ConnectError("all connection attempts failed"))
    assert called == [], f"{len(called)} call(s) to a public address from a check of a local model"


def test_the_health_check_reads_locality_with_the_shared_classifier() -> None:
    """Every endpoint the shared classifier calls local, for every chat provider that sends to its endpoint, needs no
    outbound check; every endpoint it calls not local does."""
    import json
    from pathlib import Path

    from app.ai_mode.provider_targets import _table
    from app.api.routes import health

    rows = json.loads((Path(__file__).resolve().parents[5] / "contracts" / "ai-mode" / "locality-cases.json")
                      .read_text())["cases"]
    providers = [p for p, field in _table()["targets"]["chat"].items() if field == "endpoint"]
    wrong = [
        (provider, row["input"])
        for provider in providers
        for row in rows
        if row["input"]  # no endpoint: the provider's own default, judged by provider
        and health._llm_health_check_needs_outbound(provider, {"endpoint": row["input"]}) == row["local"]
    ]
    assert not wrong, f"{len(wrong)} disagreements, first {wrong[:5]}"
    assert not hasattr(health, "_endpoint_is_local"), "the health check keeps a second locality classifier"
