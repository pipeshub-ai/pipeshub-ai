"""Golden: with no AI mode saved (and in cloud), a model request is byte-for-byte what it was before the AI mode's
guards and local wire existed, for cloud models and for a local model alike."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.ai_mode import guard, runtime
from app.services.llm_gateway.wire import find_http_clients
from app.utils.aimodels import get_generator_model
from tests.support.ai_mode_world import ModeConfig, clear_proxy_env

ENTRIES = {
    "openAI": {"provider": "openAI", "configuration": {"model": "gpt-4o-mini", "apiKey": "k"}},
    "openAICompatible": {"provider": "openAICompatible",
                         "configuration": {"model": "m", "apiKey": "k", "endpoint": "https://models.example/v1"}},
    "local-openAICompatible": {"provider": "openAICompatible", "locality": "local",
                               "configuration": {"model": "m", "apiKey": "k", "endpoint": "http://llm:8080/v1"}},
}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_proxy_env(monkeypatch)


def _answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "c", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


def _fresh_shared_clients() -> None:
    """LangChain shares one httpx client per base URL between models; each build here starts from a new one, so a
    build without the guards cannot reuse a client the build with them changed."""
    from langchain_openai.chat_models import _client_utils

    _client_utils._cached_async_httpx_client.cache_clear()
    _client_utils._cached_sync_httpx_client.cache_clear()


async def _sent(name: str) -> tuple[str, bytes]:
    entry: dict[str, Any] = ENTRIES[name]
    _fresh_shared_clients()
    llm = get_generator_model(entry["provider"], entry)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer(request)

    # LangChain shares one client per base URL between models: put every transport back afterwards.
    restore: list[tuple[Any, str, Any]] = []
    for client in find_http_clients(llm):
        if isinstance(client, httpx.AsyncClient):
            inner = getattr(client._transport, "_inner", None)
            owner, attr = (client._transport, "_inner") if inner is not None else (client, "_transport")
            restore.append((owner, attr, getattr(owner, attr)))
            setattr(owner, attr, httpx.MockTransport(handler))
    try:
        await llm.ainvoke([("system", "static"), ("human", "hello")], max_tokens=4000)
    finally:
        for owner, attr, original in restore:
            setattr(owner, attr, original)
    assert len(seen) == 1
    return str(seen[0].url), bytes(seen[0].content)


@pytest.mark.parametrize("name", list(ENTRIES))
@pytest.mark.parametrize("mode", [None, "cloud"])
async def test_a_cloud_request_is_unchanged(name: str, mode: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    config = ModeConfig(mode)
    runtime.remember_config_service(config)
    with_guards = await _sent(name)
    monkeypatch.setattr(guard, "install_ai_mode_guards", lambda model, *_a, **_k: model)
    without = await _sent(name)
    assert with_guards == without
    _fresh_shared_clients()


async def test_the_comparison_sees_a_change_in_a_private_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative control: the same comparison in cpu mode finds the salt and the lowered output limit."""
    import secrets

    from app.ai_mode import cache_params

    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    config = ModeConfig("cpu")
    runtime.remember_config_service(config)
    with_guards = await _sent("local-openAICompatible")
    monkeypatch.setattr(guard, "install_ai_mode_guards", lambda model, *_a, **_k: model)
    without = await _sent("local-openAICompatible")
    assert with_guards != without
    assert b"<conversation id=" in with_guards[1] and b'"max_completion_tokens":500' in with_guards[1]
    _fresh_shared_clients()
