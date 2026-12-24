"""An OpenAI-compatible endpoint without /v1 answers a bare 404, which read as "model not found"."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from app.api.routes import health

_BASE = "https://llm.example.com"
_REQUEST = httpx.Request("POST", f"{_BASE}/chat/completions")


def _status_error(cls: type[openai.APIStatusError], status: int, body: dict) -> openai.APIStatusError:
    return cls(f"Error code: {status} - {body}", response=httpx.Response(status, request=_REQUEST), body=body)


_ROUTE_MISSING = _status_error(openai.NotFoundError, 404, {"detail": "Not Found"})
_MODEL_MISSING = _status_error(
    openai.NotFoundError, 404, {"object": "error", "message": "The model `gemma4` does not exist."},
)
_KEY_REJECTED = _status_error(openai.AuthenticationError, 401, {"error": {"message": "Invalid API key"}})


def _config(endpoint: str = _BASE, provider: str = "openAICompatible") -> dict:
    return {"provider": provider, "configuration": {"model": "gemma4", "endpoint": endpoint, "apiKey": "k"}}


def _request() -> MagicMock:
    request = MagicMock()
    request.app.container.logger.return_value = MagicMock()
    return request


class _Server:
    """A model server: what it raises for a base URL, by whether the URL ends in /v1."""

    def __init__(self, *, without_v1: Exception, with_v1: Exception | None = None) -> None:
        self.without_v1, self.with_v1 = without_v1, with_v1
        self.endpoints: list[str] = []

    async def check_one(self, llm_config: dict, model_name: str, _logger: Any) -> dict:  # noqa: ANN401
        endpoint = llm_config["configuration"]["endpoint"]
        self.endpoints.append(endpoint)
        error = self.with_v1 if endpoint.endswith("/v1") else self.without_v1
        if error is not None:
            raise error
        return {"tool_calling": True, "streaming": True, "sample": "hi", "model": model_name}


async def _route(server: _Server, config: dict, *, correct: bool) -> tuple[int, dict]:
    body = {**config, **({"correctEndpoint": True} if correct else {})}
    with patch.object(health, "_check_one_llm", side_effect=server.check_one), \
         patch.object(health, "_settings_refusal", new_callable=AsyncMock, return_value=None), \
         patch.object(health, "_probe_local_endpoint", new_callable=AsyncMock):
        response = await health.health_check(_request(), "llm", body)
    return response.status_code, json.loads(response.body)


async def test_a_save_that_keeps_the_corrected_endpoint_passes_with_v1_added() -> None:
    server = _Server(without_v1=_ROUTE_MISSING)

    status, body = await _route(server, _config(), correct=True)

    assert status == 200
    assert body["endpoint"] == f"{_BASE}/v1"
    assert server.endpoints == [_BASE, f"{_BASE}/v1"]


async def test_a_check_that_saves_nothing_names_the_missing_v1_instead_of_passing() -> None:
    status, body = await _route(_Server(without_v1=_ROUTE_MISSING), _config(f"{_BASE}/"), correct=False)

    assert status == 400
    assert body["details"]["error_code"] == "endpoint_missing_v1"
    assert f"{_BASE}/chat/completions answered \"Not Found\"" in body["message"]
    assert f"Change it to {_BASE}/v1" in body["message"]
    assert "endpoint" not in body and health._V1_ENDPOINT not in body["details"]


async def test_a_404_with_v1_too_names_both_urls_and_the_model() -> None:
    server = _Server(without_v1=_ROUTE_MISSING, with_v1=_ROUTE_MISSING)

    status, body = await _route(server, _config(), correct=True)

    assert status == 400
    assert body["details"]["error_code"] == "model_not_found"
    assert f"{_BASE}/chat/completions" in body["message"] and f"{_BASE}/v1/chat/completions" in body["message"]
    assert '"gemma4"' in body["message"]
    assert health._V1_ENDPOINT not in body["details"]


async def test_the_v1_answer_is_shown_when_that_route_exists() -> None:
    status, body = await _route(_Server(without_v1=_ROUTE_MISSING, with_v1=_KEY_REJECTED), _config(), correct=True)

    assert status == 400
    assert f"With /v1 added ({_BASE}/v1), it answered:" in body["message"]
    assert "API key" in body["message"]


async def test_a_model_named_like_the_sdks_error_prefix_is_still_retried_with_v1() -> None:
    """``str(e)`` reads "Error code: 404 - ..."; a model named ``code`` must not read as the 404 naming the model."""
    config = _config()
    config["configuration"]["model"] = "code"
    server = _Server(without_v1=_ROUTE_MISSING)

    status, body = await _route(server, config, correct=True)

    assert status == 200 and body["endpoint"] == f"{_BASE}/v1"


async def test_a_failed_retry_keeps_its_own_status_and_details() -> None:
    """A bare 404 then a 503 at /v1 is a provider failure (502), not the first answer's "model not found"."""
    unavailable = _status_error(openai.InternalServerError, 503, {"error": {"message": "overloaded"}})
    direct_status, direct = await _route(_Server(without_v1=unavailable, with_v1=unavailable), _config(f"{_BASE}/v1"), correct=True)

    status, body = await _route(_Server(without_v1=_ROUTE_MISSING, with_v1=unavailable), _config(), correct=True)

    assert direct_status >= 500 and (status, body.get("details")) == (direct_status, direct.get("details"))
    assert f"With /v1 added ({_BASE}/v1), it answered:" in body["message"]


@pytest.mark.parametrize(("correct", "calls"), [(False, 1), (True, 2)])
async def test_an_embedding_check_is_rerun_with_v1_only_for_a_caller_that_saves_it(correct: bool, calls: int) -> None:
    """The embedding check can rebuild empty vector collections for the model it checked: not for a URL nobody saves."""
    from fastapi.responses import JSONResponse

    endpoints: list[str] = []

    async def check(_request: object, config: dict, _logger: object) -> JSONResponse:
        endpoint = config["configuration"]["endpoint"]
        endpoints.append(endpoint)
        if endpoint.endswith("/v1"):
            return JSONResponse(status_code=200, content={"status": "healthy"})
        return JSONResponse(
            status_code=400, content={"message": "x", "details": {"model": "gemma4", health._V1_ENDPOINT: f"{endpoint}/v1"}},
        )

    body = {**_config(), **({"correctEndpoint": True} if correct else {})}
    with patch.dict(health._HEALTH_CHECKERS, {"embedding": check}), \
         patch.object(health, "_settings_refusal", new_callable=AsyncMock, return_value=None):
        response = await health.health_check(_request(), "embedding", body)

    assert len(endpoints) == calls
    assert response.status_code == (200 if correct else 400)


@pytest.mark.parametrize(("config", "error"), [
    (_config(), _MODEL_MISSING),
    (_config(f"{_BASE}/v1"), _ROUTE_MISSING),
    (_config(provider="openAI"), _ROUTE_MISSING),
    (_config(), _KEY_REJECTED),
    (_config(), health.ModelNotListedError("gemma4 is not in the list")),
], ids=["404-names-the-model", "already-v1", "not-openai-compatible", "not-a-404", "model-not-listed"])
async def test_no_second_call_when_the_endpoint_is_not_the_problem(config: dict, error: Exception) -> None:
    server = _Server(without_v1=error, with_v1=error)

    status, body = await _route(server, config, correct=True)

    assert status != 200
    assert server.endpoints == [config["configuration"]["endpoint"]]
    assert "answered \"Not Found\"" not in body["message"]


async def test_the_bulk_check_saves_what_it_was_sent_so_it_names_the_fix_instead_of_passing() -> None:
    server = _Server(without_v1=_ROUTE_MISSING)
    with patch.object(health, "_check_one_llm", side_effect=server.check_one), \
         patch.object(health, "_settings_refusal", new_callable=AsyncMock, return_value=None):
        response = await health.llm_health_check(_request(), [_config()])

    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["details"]["error_code"] == "endpoint_missing_v1"
    assert server.endpoints == [_BASE, f"{_BASE}/v1"]


@pytest.mark.parametrize("model_type", ["imageGeneration", "tts", "stt"])
@pytest.mark.parametrize("retried_code", [None, "model_not_found"])
async def test_a_model_checked_by_listing_names_the_models_url(model_type: str, retried_code: str | None) -> None:
    """Image, speech and transcription models are checked with /models, so that is the URL that answered."""
    from fastapi.responses import JSONResponse

    failed = JSONResponse(
        status_code=400, content={"message": "x", "details": {"model": "gemma4", health._V1_ENDPOINT: f"{_BASE}/v1"}},
    )
    retried = JSONResponse(status_code=400, content={"message": "y", "details": {"error_code": retried_code}})
    recheck = None if retried_code is None else AsyncMock(return_value=retried)

    response = await health._with_v1_endpoint(model_type, _config(), failed, recheck)

    message = json.loads(response.body)["message"]
    assert f"{_BASE}/models" in message
    if retried_code:
        assert f"{_BASE}/v1/models" in message
    assert "/images/" not in message
    assert "/audio/" not in message


@pytest.mark.parametrize("model", ["code", "t"])
async def test_a_bare_404_whose_json_keys_spell_the_model_is_still_retried_with_v1(model: str) -> None:
    """A model named ``code`` is not named by a body that only has a ``code`` key, nor ``t`` by "Not Found"."""
    config = _config()
    config["configuration"]["model"] = model
    server = _Server(without_v1=_status_error(openai.NotFoundError, 404, {"message": "Not Found", "code": None}))

    status, body = await _route(server, config, correct=True)

    assert status == 200 and body["endpoint"] == f"{_BASE}/v1"


@pytest.mark.parametrize("model_type", ["imageGeneration", "tts", "stt"])
async def test_a_v1_model_list_that_lacks_the_model_says_so_instead_of_not_found(model_type: str) -> None:
    from fastapi.responses import JSONResponse

    failed = JSONResponse(
        status_code=400, content={"message": "x", "details": {"model": "gemma4", health._V1_ENDPOINT: f"{_BASE}/v1"}},
    )
    not_listed = "gemma4 is not one of the models this endpoint lists"
    retried = JSONResponse(
        status_code=400,
        content={"message": not_listed, "details": {"error_code": "model_not_found", "listed": False}},
    )

    response = await health._with_v1_endpoint(model_type, _config(), failed, AsyncMock(return_value=retried))

    message = json.loads(response.body)["message"]
    assert f"With /v1 added ({_BASE}/v1), it answered: {not_listed}" in message
    assert "too" not in message
