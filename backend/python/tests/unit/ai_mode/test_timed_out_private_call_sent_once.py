"""A Private-mode call to a local model that ran out of time is sent once, end to end.

The call goes through ChatOpenAI with the SDK's retries on, the local wire (``LocalRuntimeTransport``) with its slot
leases, and the agent's own retry (``retry_with_status``). A server that is still working on the first send must never
get a second one: ``CallTimedOut`` marks the call's time used up for the SDK's retries, and ``retry_with_status``
stops on it. The fake server counts the requests it receives; a call that never got a slot sends nothing.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from langchain_openai import ChatOpenAI

from app.ai_mode import cache_params, local_wire, runtime
from app.ai_mode.budget import EndpointBudget
from app.ai_mode.caps import CapsStore, EndpointCaps
from app.ai_mode.local_wire import LocalRuntimeTransport
from app.ai_mode.slots import lease_for
from app.services.model_identity.call_context import bind_call_context
from tests.unit.agents.adapter.test_model_timeout_real_socket import _turn_with
from tests.unit.ai_mode.test_local_wire import ENDPOINT, ENTRY, ModeConfig, _ctx

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

KEY = "http://llm.internal:8080"


class SlowLlama(httpx.AsyncBaseTransport):
    """Counts chat requests and answers after ``delay`` seconds, honouring the client's read timeout as httpcore does.
    ``stall_after_first_chunk`` streams one chunk, then stalls."""

    def __init__(self, delay: float, *, stall_after_first_chunk: bool = False) -> None:
        self.delay = delay
        self.stall = stall_after_first_chunk
        self.requests = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={})
        self.requests += 1
        await request.aread()
        read = (request.extensions.get("timeout") or {}).get("read")
        if self.stall:
            async def stream() -> AsyncIterator[bytes]:
                frame = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "g",
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Partial "},
                                      "finish_reason": None}]}
                yield b"data: " + json.dumps(frame).encode() + b"\n\n"
                await asyncio.sleep(self.delay)
                yield b"data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream())
        await asyncio.sleep(self.delay if read is None else min(self.delay, read))
        if read is not None and self.delay > read:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> None:
    from openai._base_client import BaseClient

    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    monkeypatch.setattr(BaseClient, "_calculate_retry_timeout", lambda *_, **__: 0.0)


def _budget(timeout: float, thinking: int | None) -> Any:  # noqa: ANN401
    async def budget(*_: object, **__: object) -> EndpointBudget:
        return EndpointBudget(4000, 1200, 1200, 500, timeout, thinking_tokens=thinking)

    return budget


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
@pytest.mark.parametrize("case", ["server-slow", "thinking-allowance-sdk-read-timeout", "busy-then-sent-then-slow",
                                  "busy-throughout", "stall-mid-stream"])
async def test_a_timed_out_private_call_is_sent_once(case: str, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    thinking = 256 if case == "thinking-allowance-sdk-read-timeout" else None
    monkeypatch.setattr(local_wire, "budget_for", _budget(0.3, thinking))
    server = SlowLlama(3.0, stall_after_first_chunk=case == "stall-mid-stream")
    # The runtime holds the configuration service by weak reference only: this test keeps it for the whole call.
    config = ModeConfig(mode, ai_models={"llm": [ENTRY]})
    runtime.remember_config_service(config)
    await CapsStore(config).put(ENDPOINT, EndpointCaps("llama_cpp", 8192, 1, "g", "b", 1e12))
    client = httpx.AsyncClient(transport=server)
    client._transport = LocalRuntimeTransport(server, ENDPOINT, ENTRY)
    pool = lease_for(KEY, 1)
    held = None
    if case in ("busy-then-sent-then-slow", "busy-throughout"):
        held = await pool.acquire("other", interactive=True, timeout_s=0, ttl_s=60)
        if case == "busy-then-sent-then-slow":
            async def free_soon() -> None:
                await asyncio.sleep(0.12)
                pool.release(held)

            freeing = asyncio.get_running_loop().create_task(free_soon())
    extra: dict[str, Any] = {"reasoning_effort": "low"} if thinking else {}
    model = ChatOpenAI(model="gemma", base_url=ENDPOINT, api_key="server-key", http_async_client=client,
                       max_retries=3, streaming=True,
                       timeout=0.5 if case == "thinking-allowance-sdk-read-timeout" else 30.0, **extra)
    try:
        with bind_call_context(_ctx("u1", "conv-x")):
            await asyncio.wait_for(_turn_with(model, mode), 25)
    finally:
        if case == "busy-throughout" and held is not None:
            pool.release(held)
        if case == "busy-then-sent-then-slow":
            await freeing
    assert runtime.process_config_service() is config
    assert server.requests == (0 if case == "busy-throughout" else 1), f"{case}/{mode}: sent {server.requests} times"
