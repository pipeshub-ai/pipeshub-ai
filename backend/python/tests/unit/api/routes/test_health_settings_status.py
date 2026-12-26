"""A model test that fails on what the admin typed answers 400 with a sentence they can act on; one that fails on
PipesHub's side stays a 5xx. Node relays both verbatim to the AI-models dialog, so no exception text or class name
may reach the body."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.api.routes import health

_SENTINEL = "SENTINEL-internal-detail"


def _request() -> MagicMock:
    request = MagicMock()
    request.app.container.logger.return_value = MagicMock()
    request.app.container.retrieval_service = AsyncMock(return_value=MagicMock())
    return request


def _body(response) -> dict:
    return json.loads(response.body)


def _assert_clean(response) -> None:
    text = response.body.decode()
    assert _SENTINEL not in text
    for name in ("ValueError", "RuntimeError", "LookupError", "HTTPStatusError", "Traceback"):
        assert name not in text


class TestEmbeddingSettings:
    async def test_unsupported_provider_is_a_settings_error(self) -> None:
        config = {"provider": "notAProvider", "isDefault": True, "configuration": {"model": "m", "apiKey": "k"}}

        response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 400
        body = _body(response)
        assert body["details"]["error_code"] == "invalid_settings"
        assert body["message"] == "PipesHub doesn't support this embedding provider. Choose another provider, then try again."
        assert "notAProvider" not in body["message"]
        _assert_clean(response)

    async def test_no_model_built_is_a_settings_error_not_a_swallowed_500(self) -> None:
        config = {"provider": "openAI", "isDefault": True, "configuration": {"model": "m", "apiKey": "k"}}
        with patch.object(health, "get_embedding_model", return_value=None):
            response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 400
        assert _body(response)["message"] == (
            "Check the embedding model's settings: a required field is missing or not valid."
        )
        _assert_clean(response)

    async def test_unreadable_vertex_key_file_is_a_settings_error(self) -> None:
        config = {
            "provider": "vertexAI",
            "isDefault": True,
            "configuration": {
                "model": "text-embedding-005",
                "project": "p",
                "serviceAccountJson": "{" + _SENTINEL,
            },
        }

        response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 400
        assert "isn't a valid service account key" in _body(response)["message"]
        _assert_clean(response)

    async def test_explicit_config_without_a_model_name_is_a_settings_error(self) -> None:
        config = {"provider": "openAI", "isDefault": True, "configuration": {"model": "", "apiKey": "k"}}

        response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 400
        body = _body(response)
        assert body["details"]["error_code"] == "invalid_settings"
        assert body["message"] == "Enter the embedding model's name, then try again."
        _assert_clean(response)

    @pytest.mark.parametrize("key_file", ["null", "[]", '"' + _SENTINEL + '"'])
    async def test_vertex_key_file_that_is_not_an_object_is_a_settings_error(self, key_file: str) -> None:
        config = {
            "provider": "vertexAI",
            "isDefault": True,
            "configuration": {"model": "text-embedding-005", "project": "p", "serviceAccountJson": key_file},
        }

        response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 400
        assert "isn't a valid service account key" in _body(response)["message"]
        _assert_clean(response)
        assert "AttributeError" not in response.body.decode()

    async def test_a_server_fault_while_building_stays_500(self) -> None:
        config = {"provider": "openAI", "isDefault": True, "configuration": {"model": "m", "apiKey": "k"}}
        with patch.object(health, "get_embedding_model", side_effect=RuntimeError(_SENTINEL)):
            response = await health.embedding_health_check(_request(), [config])

        assert response.status_code == 500
        assert _body(response)["message"] == health.EMBEDDING_UNAVAILABLE_MESSAGE
        _assert_clean(response)


_MEDIA_CHECKS = [
    ("perform_image_generation_health_check", "get_image_generation_model"),
    ("perform_tts_health_check", "get_tts_model"),
    ("perform_stt_health_check", "get_stt_model"),
]


@pytest.mark.parametrize(("check", "_builder"), _MEDIA_CHECKS)
async def test_missing_model_name_is_a_settings_error(check: str, _builder: str) -> None:
    config = {"provider": "openAI", "configuration": {"model": " , ", "apiKey": "k"}}

    response = await getattr(health, check)(config, MagicMock())

    assert response.status_code == 400
    assert _body(response)["message"] == "Enter a model name, then try again."


def _openai_client(listed: list[str]) -> MagicMock:
    client = MagicMock()
    client.models.retrieve = AsyncMock(side_effect=RuntimeError("404"))
    client.models.list = AsyncMock(return_value=MagicMock(data=[MagicMock(id=model) for model in listed]))
    client.close = AsyncMock()
    return client


@pytest.mark.parametrize(("check", "builder"), _MEDIA_CHECKS)
async def test_model_missing_from_the_endpoint_is_model_not_found(check: str, builder: str) -> None:
    config = {
        "provider": "openAICompatible",
        "configuration": {"model": "whisper-large", "apiKey": "k", "endpoint": "https://speech.example.com/v1"},
    }
    with patch.object(health, builder, return_value=MagicMock()), patch(
        "openai.AsyncOpenAI", return_value=_openai_client(["other-model"])
    ):
        response = await getattr(health, check)(config, MagicMock())

    assert response.status_code == 400
    body = _body(response)
    assert body["details"]["error_code"] == "model_not_found"
    assert "couldn't find the model \"whisper-large\"" in body["message"]
    _assert_clean(response)


def _http_client(status: int) -> AsyncMock:
    request = httpx.Request("GET", "https://probe.example.com/health")
    client = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.get = AsyncMock(return_value=httpx.Response(status, request=request, text=_SENTINEL))
    return client


_PROBED = [
    (check, builder, provider)
    for check, builder in _MEDIA_CHECKS
    for provider in ("openRouter", "litellmProxy")
]


def _probe_config(provider: str) -> dict:
    return {
        "provider": provider,
        "configuration": {"model": "m", "apiKey": "k", "endpoint": "https://probe.example.com"},
    }


@pytest.mark.parametrize(("check", "builder", "provider"), _PROBED)
@pytest.mark.parametrize(("status", "error_code"), [(422, "provider_refused"), (404, "model_not_found")])
async def test_probe_refusal_is_a_settings_error(
    check: str, builder: str, provider: str, status: int, error_code: str,
) -> None:
    with patch.object(health, builder, return_value=MagicMock()), patch(
        "httpx.AsyncClient", return_value=_http_client(status)
    ):
        response = await getattr(health, check)(_probe_config(provider), MagicMock())

    assert response.status_code == 400
    assert _body(response)["details"]["error_code"] == error_code
    _assert_clean(response)


@pytest.mark.parametrize(("check", "builder", "provider"), _PROBED)
async def test_probe_server_fault_stays_a_5xx(check: str, builder: str, provider: str) -> None:
    with patch.object(health, builder, return_value=MagicMock()), patch(
        "httpx.AsyncClient", return_value=_http_client(503)
    ):
        response = await getattr(health, check)(_probe_config(provider), MagicMock())

    assert response.status_code == 502
    _assert_clean(response)


async def test_route_catch_all_hides_the_exception_class() -> None:
    request = _request()
    with patch.object(health, "_settings_refusal", new_callable=AsyncMock, side_effect=KeyError(_SENTINEL)):
        response = await health.health_check(request, "llm", {"provider": "openAI", "configuration": {}})

    assert response.status_code == 500
    assert _body(response)["message"] == (
        "We couldn't test this model. Try again; if it keeps failing, check the AI service logs."
    )
    assert "KeyError" not in response.body.decode()
    _assert_clean(response)
    logged = request.app.container.logger.return_value.error.call_args
    assert "KeyError" in logged.args
