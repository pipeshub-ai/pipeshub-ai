"""A model saved with its API key empty is the admin's to fix, so the health
check answers 400 naming the field, before any provider is called.

The provider SDKs refuse a blank key before sending anything ("Missing
credentials"), and that error used to come back as a 500 "Couldn't connect"
that read as PipesHub's fault. Clearing the key while editing a model sends "".
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes import health

if TYPE_CHECKING:
    from pathlib import Path


def _request() -> MagicMock:
    request = MagicMock()
    request.app.container.logger.return_value = MagicMock()
    return request


def _azure(api_key: object = "real-key", *, drop_key: bool = False) -> dict:
    configuration = {
        "model": "gpt-4o",
        "deploymentName": "gpt-4o",
        "endpoint": "https://contoso.openai.azure.com/",
        "apiKey": api_key,
    }
    if drop_key:
        del configuration["apiKey"]
    return {"provider": "azureOpenAI", "configuration": configuration}


@pytest.mark.parametrize(
    ("api_key", "drop_key"),
    [("", False), ("   ", False), (None, False), (None, True)],
    ids=["empty", "blank", "null", "absent"],
)
async def test_an_empty_api_key_is_a_400_naming_the_field_and_no_provider_is_called(
    api_key: object, drop_key: bool,
) -> None:
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.health_check(_request(), "llm", _azure(api_key, drop_key=drop_key))

    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["message"] == (
        "The API Key for Azure OpenAI is empty. Enter it in Workspace > AI Models, then try again."
    )
    assert body["details"]["error_code"] == "missing_credentials"
    perform.assert_not_awaited()


async def test_a_key_that_is_set_is_checked_as_usual() -> None:
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock, return_value="checked"):
        assert await health.health_check(_request(), "llm", _azure("real-key")) == "checked"


@pytest.mark.parametrize("model_type", ["llm", "embedding"])
async def test_a_provider_that_needs_no_key_is_checked_without_one(model_type: str) -> None:
    performer = "perform_llm_health_check" if model_type == "llm" else "perform_embedding_health_check"
    config = {"provider": "ollama", "configuration": {"model": "llama3", "endpoint": "http://localhost:11434"}}
    with patch.object(health, performer, new_callable=AsyncMock, return_value="checked"):
        assert await health.health_check(_request(), model_type, config) == "checked"


async def test_the_key_a_model_type_requires_is_read_for_that_type() -> None:
    """OpenAI-compatible endpoints need a key for chat but not for speech."""
    config = {"provider": "openAICompatible", "configuration": {"model": "m", "endpoint": "https://api.example/v1"}}
    with patch.object(health, "perform_tts_health_check", new_callable=AsyncMock, return_value="checked"):
        assert await health.health_check(_request(), "tts", config) == "checked"
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.health_check(_request(), "llm", config)
    assert response.status_code == 400
    perform.assert_not_awaited()


async def test_a_missing_service_account_file_is_named_too() -> None:
    config = {"provider": "vertexAI", "configuration": {"model": "gemini-2.0-flash", "serviceAccountJson": ""}}
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.health_check(_request(), "llm", config)

    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "missing_credentials"
    perform.assert_not_awaited()


async def test_the_bulk_routes_refuse_an_empty_key_the_same_way() -> None:
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.llm_health_check(_request(), [_azure("")])
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "missing_credentials"
    perform.assert_not_awaited()

    with patch.object(health, "initialize_embedding_model", new_callable=AsyncMock) as initialize:
        response = await health.embedding_health_check(_request(), [_azure("")])
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "missing_credentials"
    initialize.assert_not_awaited()


# A required setting that is not a secret, such as an OpenAI-compatible endpoint,
# reached the client builder as a bare KeyError ("'endpoint'") and came back 500.
@pytest.mark.parametrize("model_type", ["llm", "embedding", "decision", "tts"])
@pytest.mark.parametrize("endpoint", ["", "  ", None, "absent"])
async def test_a_missing_endpoint_is_a_400_naming_the_field_and_no_model_is_built(
    model_type: str, endpoint: object,
) -> None:
    configuration: dict = {"model": "m", "apiKey": "real-key"}
    if endpoint != "absent":
        configuration["endpoint"] = endpoint
    config = {"provider": "openAICompatible", "configuration": configuration}
    checker = AsyncMock()
    with patch.dict(health._HEALTH_CHECKERS, {model_type: checker}):
        response = await health.health_check(_request(), model_type, config)

    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["message"] == (
        "OpenAI Compatible models need an Endpoint URL. Enter it in Workspace > AI Models, then try again."
    )
    assert body["details"]["error_code"] == "missing_required_field"
    assert body["details"]["field"] == "endpoint"
    checker.assert_not_awaited()


async def test_a_missing_azure_deployment_name_is_named() -> None:
    config = _azure()
    del config["configuration"]["deploymentName"]
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.health_check(_request(), "llm", config)

    assert response.status_code == 400
    assert json.loads(response.body)["message"] == (
        "Azure OpenAI models need a Deployment Name. Enter it in Workspace > AI Models, then try again."
    )
    perform.assert_not_awaited()


async def test_the_bulk_routes_refuse_a_missing_endpoint_the_same_way() -> None:
    config = {"provider": "openAICompatible", "configuration": {"model": "m", "apiKey": "k"}}
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as perform:
        response = await health.llm_health_check(_request(), [config])
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "missing_required_field"
    perform.assert_not_awaited()

    with patch.object(health, "initialize_embedding_model", new_callable=AsyncMock) as initialize:
        response = await health.embedding_health_check(_request(), [config])
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "missing_required_field"
    initialize.assert_not_awaited()


@pytest.fixture
def no_server_region(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A server whose environment and AWS config file name no region."""
    for name in ("AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "absent-config"))


async def test_a_bedrock_region_may_come_from_the_server_environment(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    config = {
        "provider": "bedrock",
        "configuration": {"model": "anthropic.claude-3-haiku", "provider": "anthropic", "region": ""},
    }
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock, return_value="checked"):
        assert await health.health_check(_request(), "llm", config) == "checked"


@pytest.mark.parametrize("model_type", ["llm", "embedding"])
@pytest.mark.parametrize("region", ["", "  ", None, "absent"])
@pytest.mark.parametrize("server_region", [None, "", "  "])
async def test_a_bedrock_model_with_no_region_anywhere_is_refused_before_any_call(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch, model_type: str, region: object, server_region: object,
) -> None:
    if server_region is not None:
        monkeypatch.setenv("AWS_DEFAULT_REGION", server_region)
    configuration = {"model": "amazon.titan-embed-text-v2:0", "awsAccessKeyId": "k", "awsAccessSecretKey": "s"}
    if region != "absent":
        configuration["region"] = region
    config = {"provider": "bedrock", "configuration": configuration}
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as checked:
        response = await health.health_check(_request(), model_type, config)
    checked.assert_not_awaited()
    assert response.status_code == 400
    body = json.loads(response.body)
    assert body["message"].startswith("Bedrock models need a Region.")
    assert body["details"]["error_code"] == "missing_required_field"
    assert body["details"]["field"] == "region"


@pytest.mark.parametrize("provider", ["qa-nope", "", None, "OpenAI", ["openAI"]])
@pytest.mark.parametrize("model_type", ["llm", "embedding", "imageGeneration", "tts", "stt", "decision"])
async def test_a_provider_this_server_does_not_know_is_refused_with_a_400(model_type: str, provider: object) -> None:
    config = {"provider": provider, "configuration": {"model": "m", "apiKey": "k"}}
    checker = AsyncMock()
    with patch.dict(health._HEALTH_CHECKERS, {model_type: checker}):
        response = await health.health_check(_request(), model_type, config)
    checker.assert_not_awaited()
    assert response.status_code == 400
    body = json.loads(response.body)
    assert body["details"]["error_code"] == "invalid_settings"
    assert body["message"].startswith("PipesHub doesn't support this ")
    assert body["details"]["provider"] is None
    if isinstance(provider, str) and provider:
        assert provider not in response.body.decode()


async def test_the_batch_checks_refuse_an_unknown_provider_too() -> None:
    config = {"provider": "qa-nope", "configuration": {"model": "m", "apiKey": "k"}}
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock) as checked:
        response = await health.llm_health_check(_request(), [config])
    checked.assert_not_awaited()
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "invalid_settings"
    with patch.object(health, "initialize_embedding_model", new_callable=AsyncMock) as initialize:
        response = await health.embedding_health_check(_request(), [config])
    initialize.assert_not_awaited()
    assert response.status_code == 400
    assert json.loads(response.body)["details"]["error_code"] == "invalid_settings"


def test_every_provider_a_model_builder_accepts_is_in_the_registry() -> None:
    from app.config.ai_models.providers import ai_model_registry
    from app.utils.aimodels import (
        EmbeddingProvider,
        ImageGenerationProvider,
        LLMProvider,
        STTProvider,
        TTSProvider,
    )

    accepted = {
        member.value
        for enum in (EmbeddingProvider, LLMProvider, ImageGenerationProvider, TTSProvider, STTProvider)
        for member in enum
    }
    assert {p for p in accepted if ai_model_registry.get_provider(p) is None} == set()


@pytest.mark.parametrize("endpoint", ["", "  ", None])
def test_a_blank_fireworks_embedding_endpoint_is_left_to_the_stock_url(endpoint: str | None) -> None:
    config = {"provider": "fireworks", "configuration": {"model": "nomic-ai/nomic-embed-text-v1.5", "apiKey": "k", "endpoint": endpoint}}
    assert health._missing_field_refusal("embedding", config) is None


async def test_a_required_field_with_a_default_is_left_to_the_default() -> None:
    config = {"provider": "litellmProxy", "configuration": {"model": "m", "apiKey": "k"}}
    with patch.object(health, "perform_llm_health_check", new_callable=AsyncMock, return_value="checked"):
        assert await health.health_check(_request(), "llm", config) == "checked"
