"""A failed model check tells the admin why: the provider's own words reach the dialog, masked."""

import json

import httpx
import openai
import pytest
from fastapi import HTTPException

from app.api.routes.health import (
    _http_exception_response,
    _is_settings_failure,
    _model_setup_failed_response,
)

_KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
_CONFIG = {"provider": "openAI", "configuration": {"model": "gpt-6-luna", "apiKey": _KEY}}
_REQUEST = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def _openai_error(cls: type[openai.APIStatusError], status: int, message: str) -> openai.APIStatusError:
    return cls(
        message,
        response=httpx.Response(status, request=_REQUEST),
        body={"error": {"message": message, "type": "error", "code": None}},
    )


async def _check(error: BaseException) -> tuple[int, dict]:
    response = await _model_setup_failed_response("chat model", _CONFIG, "gpt-6-luna", error)  # type: ignore[arg-type]
    return response.status_code, json.loads(response.body)


async def test_exhausted_quota_says_quota_and_quotes_openai() -> None:
    quota = "You exceeded your current quota, please check your plan and billing details."
    status, body = await _check(_openai_error(openai.RateLimitError, 429, quota))
    assert status == 400
    assert body["details"]["error_code"] == "rate_limit"
    assert "exhausted quota" in body["message"]
    assert "API key" not in body["message"]
    assert body["message"].endswith(f'OpenAI said: "{quota}"')


async def test_an_empty_openai_balance_says_out_of_credit_not_wait_a_minute() -> None:
    # OpenAI answers an empty balance with the same 429 as a rate limit; only the code tells them apart.
    quota = "You exceeded your current quota, please check your plan and billing details."
    error = openai.RateLimitError(
        f"Error code: 429 - {quota}",
        response=httpx.Response(429, request=_REQUEST),
        body={"error": {"message": quota, "type": "insufficient_quota", "code": "insufficient_quota"}},
    )
    status, body = await _check(error)
    assert status == 400
    assert body["details"]["error_code"] == "quota_exceeded"
    assert "out of credit" in body["message"]
    assert "wait a minute" not in body["message"]
    assert "Couldn't connect" not in body["message"]


def test_an_empty_balance_takes_the_embedding_check_to_the_out_of_credit_answer() -> None:
    # The embedding check answers a generic "not healthy" 500 unless the failure is one the admin can fix.
    error = openai.RateLimitError(
        "Error code: 429",
        response=httpx.Response(429, request=_REQUEST),
        body={"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}},
    )
    assert _is_settings_failure(error)
    assert not _is_settings_failure(_openai_error(openai.RateLimitError, 429, "Rate limit reached"))


async def test_provider_server_error_is_a_502_with_the_provider_reason() -> None:
    status, body = await _check(_openai_error(openai.InternalServerError, 500, "The server had an error."))
    assert status == 502
    assert body["details"]["error_code"] == "provider_error"
    assert body["message"].endswith('OpenAI said: "The server had an error."')


async def test_rejected_settings_keep_their_advice_and_add_the_provider_reason() -> None:
    reason = "The model `gpt-6-luna` does not exist or you do not have access to it."
    status, body = await _check(_openai_error(openai.NotFoundError, 404, reason))
    assert status == 400
    assert "couldn't find the model" in body["message"]
    assert body["message"].endswith(f'OpenAI said: "{reason}"')


async def test_a_refusal_no_branch_names_is_a_400_that_adds_the_reason() -> None:
    reason = "This model is only supported in v1/responses and not in v1/chat/completions."
    status, body = await _check(_openai_error(openai.UnprocessableEntityError, 422, reason))
    assert status == 400  # the provider refused the call: not a fault of ours, so not a 500
    assert body["message"].startswith("OpenAI refused the test call")
    assert body["message"].endswith(f'OpenAI said: "{reason}"')


async def test_the_configured_key_and_urls_never_reach_the_dialog() -> None:
    leaky = f"Incorrect API key provided: {_KEY}. See https://platform.openai.com/account/api-keys?key={_KEY}"
    _, body = await _check(_openai_error(openai.AuthenticationError, 401, leaky))
    assert _KEY not in body["message"]
    assert "platform.openai.com" not in body["message"]
    assert "Incorrect API key provided" in body["message"]


async def test_a_long_provider_message_is_capped() -> None:
    _, body = await _check(_openai_error(openai.InternalServerError, 500, "overloaded " * 200))
    reason = body["message"].split('OpenAI said: "', 1)[1].rstrip('"')
    assert len(reason) <= 300
    assert reason.endswith("…")


class _InternalFailure(Exception):
    pass


_InternalFailure.__module__ = "app.services.example"


async def test_pipeshub_own_exception_text_stays_out_of_the_response() -> None:
    _, body = await _check(_InternalFailure("connection to neo4j://graph-db:7687 refused"))
    assert "neo4j" not in body["message"]
    assert "said:" not in body["message"]


async def test_the_provider_cause_under_a_pipeshub_wrapper_is_quoted() -> None:
    cause = _openai_error(openai.RateLimitError, 429, "Rate limit reached for requests.")
    try:
        try:
            raise cause
        except openai.RateLimitError as exc:
            raise _InternalFailure("model call failed") from exc
    except _InternalFailure as wrapped:
        _, body = await _check(wrapped)
    assert body["message"].endswith('OpenAI said: "Rate limit reached for requests."')
    assert "model call failed" not in body["message"]


def test_plain_text_http_exception_detail_becomes_a_message() -> None:
    response = _http_exception_response(HTTPException(status_code=500, detail="No default embedding model found"))
    assert response.status_code == 500
    assert json.loads(response.body) == {"status": "error", "message": "No default embedding model found"}


def test_structured_http_exception_detail_is_sent_as_is() -> None:
    detail = {"status": "not healthy", "error": "The embedding model couldn't start."}
    response = _http_exception_response(HTTPException(status_code=500, detail=detail))
    assert json.loads(response.body) == detail


async def _check_as(provider: str, error: BaseException) -> dict:
    config = {**_CONFIG, "provider": provider}
    response = await _model_setup_failed_response("chat model", config, "gpt-6-luna", error)  # type: ignore[arg-type]
    return json.loads(response.body)


async def test_a_self_hosted_endpoint_answer_stays_in_the_log() -> None:
    error = _openai_error(openai.RateLimitError, 429, "vLLM queue full on worker-3")
    for provider in ("openAICompatible", "litellmProxy", "ollama"):
        body = await _check_as(provider, error)
        assert "said:" not in body["message"]
        assert "worker-3" not in body["message"]


async def test_an_error_no_provider_sdk_raised_stays_in_the_log() -> None:
    _, body = await _check(RuntimeError("cannot schedule new futures after shutdown"))
    assert "said:" not in body["message"]


async def test_provider_text_naming_internals_is_dropped() -> None:
    for leaked in (
        "Traceback (most recent call last): boom",
        'File "/srv/app/main.py", line 3',
        "upstream gpt-gateway.svc refused",
        "proxy at 10.0.4.17:8080 refused the call",
        "connect to localhost failed",
    ):
        _, body = await _check(_openai_error(openai.InternalServerError, 500, leaked))
        assert "said:" not in body["message"], leaked


async def test_provider_text_naming_a_local_file_path_is_dropped() -> None:
    from google.auth.exceptions import DefaultCredentialsError

    body = await _check_as("gemini", DefaultCredentialsError("File /home/app/creds/sa.json was not found."))
    assert "said:" not in body["message"]
    assert "sa.json" not in json.dumps(body)
    for leaked in (
        "cannot read /var/run/secrets/token",
        "cannot read /data/creds/sa.json",
        r"cannot open C:\keys\sa.json",
        "cannot open C:/vault/sa.json",
    ):
        _, body = await _check(_openai_error(openai.InternalServerError, 500, leaked))
        assert "said:" not in body["message"], leaked


async def test_provider_text_with_an_api_path_is_kept() -> None:
    for reason in (
        "Invalid URL (POST /v1/chat/completions); see https://platform.openai.com/docs/app/usage",
        "Model /v1/models/gpt-4.1 is not enabled; see /app/usage.",
    ):
        _, body = await _check(_openai_error(openai.InternalServerError, 500, reason))
        assert 'said: "' + reason.split(";")[0] in body["message"], reason


class _StatuslessProviderError(Exception):
    pass


_StatuslessProviderError.__module__ = "anthropic"


async def test_a_quota_named_only_in_the_text_gets_the_billing_advice() -> None:
    text = "Your credit balance is too low to access the Anthropic API."
    response = await _model_setup_failed_response(  # type: ignore[arg-type]
        "chat model", {"provider": "anthropic", "configuration": {"model": "claude"}}, "claude",
        _StatuslessProviderError(text),
    )
    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["details"]["error_code"] == "quota_exceeded"
    assert "out of credit" in body["message"]
    assert body["message"].endswith(f'said: "{text}"')


async def test_a_provider_5xx_that_mentions_a_refused_connection_is_not_an_unreachable_endpoint() -> None:
    status, body = await _check(_openai_error(openai.InternalServerError, 502, "upstream connection refused"))
    assert status == 502
    assert body["details"]["error_code"] == "provider_error"
    assert "Couldn't reach" not in body["message"]


async def _check_with(provider: str, endpoint: str) -> dict:
    config = {"provider": provider, "configuration": {"model": "gpt-6-luna", "apiKey": _KEY, "endpoint": endpoint}}
    error = _openai_error(openai.RateLimitError, 429, "Rate limit reached for requests.")
    response = await _model_setup_failed_response("chat model", config, "gpt-6-luna", error)  # type: ignore[arg-type]
    return json.loads(response.body)


async def test_an_openai_provider_pointed_at_another_server_keeps_that_server_text_in_the_log() -> None:
    for provider, endpoint in (
        ("openAI", "https://llm-gateway.example.com/v1"),
        ("azureOpenAI", "https://apim.example.com/openai"),
        ("azureAI", "https://models.example.net/v1"),
    ):
        body = await _check_with(provider, endpoint)
        assert "said:" not in body["message"], provider


async def test_the_vendor_own_endpoints_still_quote_the_reason() -> None:
    for provider, endpoint in (
        ("openAI", "https://us.api.openai.com/v1"),
        ("azureOpenAI", "https://team.openai.azure.com/"),
        ("azureAI", "https://team.services.ai.azure.com/models"),
    ):
        body = await _check_with(provider, endpoint)
        assert body["message"].endswith('said: "Rate limit reached for requests."'), provider


async def test_provider_text_naming_a_private_ipv6_address_is_dropped() -> None:
    for leaked in ("upstream [fd00::1]:8080 refused", "peer ::1 closed", "fe80::1%eth0 is down"):
        _, body = await _check(_openai_error(openai.InternalServerError, 500, leaked))
        assert "said:" not in body["message"], leaked


async def test_provider_text_with_a_public_address_or_a_time_is_kept() -> None:
    reason = "Retry after 12:30:45 UTC; status page at 2606:4700::1111."
    _, body = await _check(_openai_error(openai.InternalServerError, 500, reason))
    assert body["message"].endswith(f'said: "{reason}"')


_GATEWAY_CONFIG = {
    "provider": "openAICompatible",
    "configuration": {"model": "gemini/gemini-4-carbon", "apiKey": _KEY, "endpoint": "https://gateway.example.com/v1"},
}
_BUDGET_BODY = {"type": "budget_exceeded", "message": "model_config * on gemini budget exceeded: 100.0048 >= 100.0000 dollars"}


def _budget_refusal() -> openai.APIStatusError:
    response = httpx.Response(402, json=_BUDGET_BODY, request=httpx.Request("POST", "https://gateway.example.com/v1/chat/completions"))
    return openai.APIStatusError(f"Error code: 402 - {_BUDGET_BODY}", response=response, body=_BUDGET_BODY)


async def test_a_gateway_budget_refusal_is_a_4xx_that_blames_neither_key_nor_endpoint() -> None:
    """A 402 ``budget_exceeded`` used to fall to the catch-all: HTTP 500 and "Check the API key, model name and endpoint"."""
    response = await _model_setup_failed_response(  # type: ignore[arg-type]
        "chat model", _GATEWAY_CONFIG, "gemini/gemini-4-carbon", _budget_refusal(),
    )
    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["details"]["error_code"] == "budget_exceeded"
    message = body["message"]
    assert "usage limit" in message and "try again later" in message
    assert "Check the API key" not in message
    assert _KEY not in message and "gateway.example.com" not in message


async def test_the_embedding_check_answers_a_budget_refusal_the_same_way() -> None:
    error = _budget_refusal()
    assert _is_settings_failure(error)
    response = await _model_setup_failed_response(  # type: ignore[arg-type]
        "embedding model", _GATEWAY_CONFIG, "text-embedding", error,
    )
    body = json.loads(response.body)
    assert response.status_code == 400 and body["details"]["error_code"] == "budget_exceeded"
    assert "embedding model" in body["message"] or "usage limit" in body["message"]


async def test_insufficient_quota_through_an_openai_compatible_endpoint_is_a_4xx_out_of_credit() -> None:
    body = {"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}}
    response = httpx.Response(429, json=body, request=_REQUEST)
    error = openai.RateLimitError("Error code: 429 - no credit", response=response, body=body["error"])
    out = await _model_setup_failed_response("chat model", _GATEWAY_CONFIG, "m", error)  # type: ignore[arg-type]
    parsed = json.loads(out.body)
    assert out.status_code == 400 and parsed["details"]["error_code"] == "quota_exceeded"
    assert "out of credit" in parsed["message"]


# --- the reason reaches the dialog on every failure branch, with an honest status ---------------------------------------


def _status_error(
    cls: type[openai.APIStatusError], status: int, message: str, *, host: str = "api.openai.com"
) -> openai.APIStatusError:
    request = httpx.Request("POST", f"https://{host}/v1/chat/completions")
    return cls(message, response=httpx.Response(status, request=request), body={"error": {"message": message}})


async def test_the_gateway_budget_reason_is_quoted_from_a_self_hosted_endpoint_and_reaches_details() -> None:
    response = await _model_setup_failed_response(  # type: ignore[arg-type]
        "chat model", _GATEWAY_CONFIG, "gemini/gemini-4-carbon", _budget_refusal(),
    )
    body = json.loads(response.body)
    assert response.status_code == 400
    assert "budget exceeded: 100.0048 >= 100.0000 dollars" in body["details"]["reason"]
    assert body["details"]["reason"] in body["message"]
    assert _KEY not in json.dumps(body)


async def test_an_invalid_key_carries_the_providers_words_in_details_and_stays_a_400() -> None:
    words = "Incorrect API key provided: sk-proj-****6789."
    status, body = await _check(_status_error(openai.AuthenticationError, 401, words))
    assert status == 400
    assert body["details"]["error_code"] == "auth_error"
    assert "Incorrect API key provided" in body["details"]["reason"]
    assert body["details"]["reason"] in body["message"]
    assert _KEY not in json.dumps(body)


async def test_an_unknown_model_carries_the_providers_words_and_stays_a_400() -> None:
    words = "The model `gpt-6-luna` does not exist or you do not have access to it."
    status, body = await _check(_status_error(openai.NotFoundError, 404, words))
    assert status == 400
    assert body["details"]["error_code"] == "model_not_found"
    assert "does not exist" in body["details"]["reason"]


async def test_a_4xx_no_branch_names_is_the_servers_refusal_not_our_500() -> None:
    """A 422 from the endpoint used to fall to "Check the API key, model name and endpoint" with a 500."""
    words = "Unsupported parameter: temperature"
    status, body = await _check(_status_error(openai.UnprocessableEntityError, 422, words))
    assert status == 400
    assert body["details"]["error_code"] == "provider_refused"
    assert "HTTP 422" in body["message"] and words in body["details"]["reason"]
    assert "Check the API key" not in body["message"]


async def test_an_unrelated_4xx_from_a_self_hosted_endpoint_gives_its_status_and_keeps_its_text_in_the_log() -> None:
    secret_text = "internal handler crashed at /srv/app/handler.py line 9"
    error = _status_error(openai.UnprocessableEntityError, 422, secret_text, host="llm.corp.example")
    response = await _model_setup_failed_response("chat model", _GATEWAY_CONFIG, "m", error)  # type: ignore[arg-type]
    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["details"]["reason"] == "the server answered HTTP 422"
    assert "handler.py" not in json.dumps(body)


async def test_a_timeout_is_a_504_that_says_so_not_a_wrong_endpoint() -> None:
    error = openai.APITimeoutError(request=_REQUEST)
    status, body = await _check(error)
    assert status == 504
    assert body["details"]["error_code"] == "timeout"
    assert "Check the API key" not in body["message"] and "in time" in body["message"]


async def test_a_failure_of_our_own_is_still_a_500_without_a_reason() -> None:
    status, body = await _check(RuntimeError("boom in our code"))
    assert status == 500
    assert body["details"]["reason"] is None
    assert "boom" not in json.dumps(body)


async def test_the_reason_is_length_bounded_and_masked_on_every_branch() -> None:
    long_words = "Incorrect API key provided: " + _KEY + " " + "x" * 2000
    status, body = await _check(_status_error(openai.AuthenticationError, 401, long_words))
    assert len(body["details"]["reason"]) <= 300
    assert _KEY not in json.dumps(body)


async def test_a_budget_body_at_http_400_is_a_budget_not_a_wrong_model_name() -> None:
    nested = {"error": {"type": "budget_exceeded", "message": "Budget has been exceeded! Current cost: 5.1, Max budget: 5.0"}}
    response = httpx.Response(400, json=nested, request=httpx.Request("POST", "https://gateway.example.com/v1/chat/completions"))
    error = openai.BadRequestError(f"Error code: 400 - {nested}", response=response, body=nested["error"])
    out = await _model_setup_failed_response("chat model", _GATEWAY_CONFIG, "gemini/x", error)  # type: ignore[arg-type]
    body = json.loads(out.body)
    assert out.status_code == 400 and body["details"]["error_code"] == "budget_exceeded"
    assert "usage limit" in body["message"] and "refused these" not in body["message"]


async def test_the_budget_and_credit_messages_read_without_a_stray_article() -> None:
    out = await _model_setup_failed_response(  # type: ignore[arg-type]
        "chat model", _GATEWAY_CONFIG, "m", _budget_refusal(),
    )
    assert "The OpenAI Compatible" not in json.loads(out.body)["message"]
    body = {"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}}
    quota = openai.RateLimitError("x", response=httpx.Response(429, json=body, request=_REQUEST), body=body["error"])
    out = await _model_setup_failed_response("chat model", _GATEWAY_CONFIG, "m", quota)  # type: ignore[arg-type]
    assert "The OpenAI Compatible" not in json.loads(out.body)["message"]


# --- the embedding check answers every upstream failure the way the chat check does ----------------------------------------


def _embedding_error(kind: str) -> BaseException:
    if kind == "timeout":
        return openai.APITimeoutError(request=_REQUEST)
    if kind == "connection":
        error = openai.APIConnectionError(request=_REQUEST)
        error.__cause__ = httpx.ConnectError("connection refused")
        return error
    status = {"402": 402, "422": 422, "500": 500, "429": 429}[kind]
    cls = openai.RateLimitError if status == 429 else openai.APIStatusError
    return cls("upstream said no", response=httpx.Response(status, request=_REQUEST), body={"error": {"message": "upstream said no"}})


async def _embedding_check(error: BaseException) -> tuple[int, dict]:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from app.api.routes import health

    request = SimpleNamespace(app=SimpleNamespace(container=SimpleNamespace(logger=lambda: __import__("logging").getLogger("t"))))
    config = {"provider": "openAI", "configuration": {"model": "text-embedding-3-small", "apiKey": _KEY}}
    with patch.object(health, "initialize_embedding_model", AsyncMock(side_effect=error)), \
            patch.object(health, "_probe_outbound_connectivity", AsyncMock(return_value=True)), \
            patch.object(health, "_settings_refusal", AsyncMock(return_value=None)):
        response = await health.embedding_health_check(request, [config])  # type: ignore[arg-type]
    return response.status_code, json.loads(response.body)


@pytest.mark.parametrize(("kind", "status"), [("timeout", 504), ("connection", 400), ("402", 400), ("422", 400), ("500", 502), ("429", 400)])
async def test_the_embedding_check_gives_the_same_status_and_a_reason_as_chat(kind: str, status: int) -> None:
    code, body = await _embedding_check(_embedding_error(kind))
    assert code == status, (kind, code, body)
    assert body["details"]["error_code"] and "reason" in body["details"]


async def test_an_embedding_failure_of_our_own_is_still_a_generic_500() -> None:
    code, body = await _embedding_check(RuntimeError("boom in our code"))
    assert code == 500 and body["status"] == "not healthy" and "boom" not in json.dumps(body)


# Why a model endpoint could not be reached. The chains are the ones the guarded Ollama client raised
# against a real unknown name, a real closed port, and a real port behind a firewall that drops packets.

_ON_THE_HOST = {"provider": "ollama", "configuration": {"model": "qwen", "endpoint": "http://host.docker.internal:11434"}}


def _chained(*errors: BaseException) -> BaseException:
    for outer, inner in zip(errors, errors[1:]):
        outer.__cause__ = inner
    return errors[0]


def _unresolved() -> BaseException:
    import socket

    return _chained(
        httpx.ConnectError("Model endpoint 'ollama.internal' does not resolve"),
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
    )


def _refused() -> BaseException:
    return _chained(
        httpx.ConnectError("All connection attempts failed"),
        ConnectionRefusedError(111, "Connect call failed ('172.17.0.1', 11434)"),
    )


def _dropped() -> BaseException:
    return _chained(httpx.ConnectTimeout(""), TimeoutError())


async def _unreachable(config: dict, error: BaseException) -> tuple[int, dict]:
    from unittest.mock import AsyncMock, patch

    from app.api.routes import health

    with patch.object(health, "_probe_outbound_connectivity", AsyncMock(return_value=True)):
        response = await _model_setup_failed_response("chat model", config, "qwen", error)  # type: ignore[arg-type]
    return response.status_code, json.loads(response.body)


async def test_a_hostname_that_does_not_resolve_is_named_as_the_fault() -> None:
    status, body = await _unreachable(_ON_THE_HOST, _unresolved())
    assert (status, body["details"]["error_code"]) == (400, "endpoint_unreachable")
    assert "did not resolve" in body["message"] and "spelling" in body["message"]
    assert "firewall" not in body["message"] and "127.0.0.1" not in body["message"]


async def test_a_lookup_failure_without_a_gaierror_is_still_a_name_that_does_not_resolve() -> None:
    _, body = await _unreachable(_ON_THE_HOST, httpx.ConnectError("Model endpoint 'x' does not resolve to any address"))
    assert "did not resolve" in body["message"]


async def test_a_local_model_behind_a_firewall_is_unreachable_not_slow() -> None:
    status, body = await _unreachable(_ON_THE_HOST, _dropped())
    assert (status, body["details"]["error_code"]) == (400, "endpoint_unreachable")
    assert "firewall" in body["message"]
    assert "try again" not in body["message"]


async def test_a_refused_local_model_points_at_where_it_listens_not_at_a_firewall() -> None:
    status, body = await _unreachable(_ON_THE_HOST, _refused())
    assert (status, body["details"]["error_code"]) == (400, "endpoint_unreachable")
    assert "127.0.0.1" in body["message"] and "firewall" not in body["message"]


async def test_a_hosted_provider_that_never_connected_still_times_out_and_gets_no_docker_advice() -> None:
    status, body = await _unreachable(_CONFIG, _dropped())
    assert (status, body["details"]["error_code"]) == (504, "timeout")
    status, body = await _unreachable(_CONFIG, _refused())
    assert status == 400
    assert "firewall" not in body["message"] and "127.0.0.1" not in body["message"]


async def test_a_local_model_that_connected_and_then_ran_out_of_time_is_still_a_slow_model() -> None:
    status, body = await _unreachable(_ON_THE_HOST, httpx.ReadTimeout(""))
    assert (status, body["details"]["error_code"]) == (504, "timeout")


@pytest.mark.parametrize(
    "text",
    [
        "Timed out looking up model endpoint 'ollama.internal'",  # app.utils.model_egress
        "timed out looking up a local model endpoint",  # app.ai_mode.guard
    ],
)
async def test_a_hostname_lookup_that_timed_out_is_neither_a_wrong_name_nor_a_firewall(text: str) -> None:
    status, body = await _unreachable(_ON_THE_HOST, _chained(httpx.ConnectTimeout(text), TimeoutError()))
    assert (status, body["details"]["error_code"]) == (504, "timeout")
    message = body["message"]
    assert "could not be looked up" in message
    assert "did not resolve" not in message and "spelling" not in message and "firewall" not in message


@pytest.mark.parametrize(
    "text",
    [
        "Temporary DNS failure looking up model endpoint 'ollama.internal'",  # app.utils.model_egress
        "a local model endpoint does not resolve",  # app.ai_mode.guard, which words every lookup failure alike
    ],
)
async def test_a_lookup_the_resolver_failed_for_now_is_not_a_wrong_name(text: str) -> None:
    import socket

    error = _chained(httpx.ConnectError(text), socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))
    status, body = await _unreachable(_ON_THE_HOST, error)
    assert (status, body["details"]["error_code"]) == (400, "endpoint_unreachable")
    message = body["message"]
    assert "could not be looked up" in message
    assert "did not resolve" not in message and "spelling" not in message and "firewall" not in message


async def test_the_real_ollama_check_answers_a_connect_that_never_completes_with_the_firewall_sentence(monkeypatch) -> None:
    """End to end through the real Ollama client: its own timeout is None, so only the wire hook's connect cap
    (app.services.llm_gateway.wire) turns a dropped connection into a ConnectTimeout before the check's own wait."""
    import functools
    import logging

    import anyio

    from app.api.routes import health
    from app.services.llm_gateway import wire

    async def never_answers(*_args, **_kwargs) -> None:  # a firewall that drops the SYN
        await anyio.sleep_forever()

    monkeypatch.setattr(anyio, "connect_tcp", never_answers)
    monkeypatch.setattr(wire, "cap_connect_timeout", functools.partial(wire.cap_connect_timeout, cap=0.2))
    # Without the cap the check would wait this long and answer 504 health_check_timeout instead.
    monkeypatch.setattr(health, "_LLM_HEALTH_TIMEOUT_S", 3.0)
    config = {"provider": "ollama", "configuration": {"model": "qwen3.5:2b", "endpoint": "http://10.255.255.1:11434"}}

    response = await health.perform_llm_health_check(config, logging.getLogger("test"))

    body = json.loads(response.body)
    assert (response.status_code, body["details"]["error_code"]) == (400, "endpoint_unreachable")
    assert "got no reply at all" in body["message"] and "firewall" in body["message"]
