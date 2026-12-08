"""Locality at the model funnel: in a Private mode every model type is refused unless it is local, before anything
is built or sent; in cloud nothing changes."""

from __future__ import annotations

import secrets

import pytest

from app.ai_mode import cache_params
from app.ai_mode.funnel import require_local_in_private_mode
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import user_principal
from app.services.model_identity.workload import Workload
from app.utils.llm import LLMUnavailableError, ModelNotAllowedError, require_placement
from tests.support.ai_mode_world import ModeConfig, without_deployment_secret

MODEL_TYPES = ["llm", "slm", "reasoning", "multiModal", "embedding", "imageGeneration", "tts", "stt", "decision"]
CLOUD_PROVIDER = {
    "llm": "anthropic", "slm": "anthropic", "reasoning": "openAI", "multiModal": "gemini", "embedding": "openAI",
    "imageGeneration": "openAI", "tts": "openAI", "stt": "openAI", "decision": "openAI",
}


def _local(model_type: str) -> dict[str, object]:
    return {"provider": "openAICompatible", "locality": "local",
            "configuration": {"endpoint": "http://llm.internal:8080/v1", "model": "m"}}


def _cloud(model_type: str) -> dict[str, object]:
    return {"provider": CLOUD_PROVIDER[model_type], "configuration": {"model": "m", "apiKey": "k"}}


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


@pytest.mark.parametrize("model_type", MODEL_TYPES)
async def test_a_private_mode_refuses_a_cloud_model_of_every_type(model_type: str) -> None:
    config = ModeConfig("cpu")
    cloud = _cloud(model_type)
    with pytest.raises(ModelNotAllowedError, match="Private AI mode"):
        await require_placement(config, str(cloud["provider"]), cloud, model_type=model_type)
    local = _local(model_type)
    await require_placement(config, "openAICompatible", local, model_type=model_type)


@pytest.mark.parametrize("model_type", MODEL_TYPES)
async def test_cloud_mode_refuses_nothing(model_type: str) -> None:
    for config in (ModeConfig("cloud"), ModeConfig(None)):
        cloud = _cloud(model_type)
        await require_placement(config, str(cloud["provider"]), cloud, model_type=model_type)


async def test_a_local_looking_endpoint_without_the_declaration_is_not_local() -> None:
    entry = {"provider": "openAICompatible", "configuration": {"endpoint": "http://llm:8080/v1", "model": "m"}}
    with pytest.raises(ModelNotAllowedError):
        await require_local_in_private_mode(ModeConfig("cpu"), "llm", "openAICompatible", entry)


async def test_a_public_endpoint_declared_local_is_refused() -> None:
    entry = {"provider": "openAICompatible", "locality": "local",
             "configuration": {"endpoint": "https://api.example.com/v1", "model": "m"}}
    with pytest.raises(ModelNotAllowedError):
        await require_local_in_private_mode(ModeConfig("gpu_small"), "llm", "openAICompatible", entry)


async def test_the_built_in_embedder_is_local() -> None:
    await require_placement(ModeConfig("cpu"), "default", {"configuration": {}}, model_type="embedding")


async def test_a_private_mode_without_the_deployment_secret_refuses_even_a_local_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without_deployment_secret(monkeypatch)
    with pytest.raises(ModelNotAllowedError, match="SECRET_KEY"):
        await require_local_in_private_mode(ModeConfig("cpu"), "llm", "openAICompatible", _local("llm"))


async def test_an_unreadable_mode_sends_nothing() -> None:
    """Indexing retries the record; chat answers the outage with nothing sent."""
    config = ModeConfig("cpu")
    config.fail_reads = True
    with pytest.raises(AISettingsUnavailableError):
        await require_local_in_private_mode(config, "llm", "anthropic", _cloud("llm"))
    chat = ModelCallContext(principal=user_principal({"userId": "u", "orgId": "o"}), workload=Workload.CHAT)
    with bind_call_context(chat), pytest.raises(LLMUnavailableError) as caught:
        await require_local_in_private_mode(config, "llm", "anthropic", _cloud("llm"))
    assert caught.value.sent is False
