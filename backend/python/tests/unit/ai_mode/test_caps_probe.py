"""The endpoint probe, the stored answers, the clamp they allow and the budget they give a call."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from app.ai_mode import probe as probe_module
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.caps import (
    ENDPOINT_CAPS_KEY,
    CapsStore,
    EndpointCaps,
    StoredCapsReader,
    endpoint_key,
)
from app.ai_mode.probe import (
    CapsBudgetProbe,
    budget_from_caps,
    caps_from_models,
    probe_endpoint,
)
from tests.support.ai_mode_world import ModeConfig
from tests.support.fake_llama import FakeLlama

if TYPE_CHECKING:
    import pytest

LOCAL_ENTRY = {
    "provider": "openAICompatible", "modelKey": "k1", "isDefault": True, "locality": "local",
    "configuration": {"endpoint": "http://llm:8080/v1", "model": "gemma", "apiKey": "server-key"},
}


def test_an_endpoint_is_one_key_however_it_is_written() -> None:
    assert endpoint_key("http://LLM:8080/v1/") == "http://llm:8080"
    assert endpoint_key("http://user:pass@llm:8080/v1") == "http://llm:8080"
    assert endpoint_key("llm:8080") == "http://llm:8080"


async def test_the_probe_reads_props_with_the_key_and_never_slots() -> None:
    server = FakeLlama(total_slots=3, n_ctx=8192, api_key="server-key")
    async with httpx.AsyncClient(transport=server.transport()) as client:
        caps = await probe_endpoint("http://llm:8080/v1", "server-key", client=client, now=10.0)
    assert caps == EndpointCaps("llama_cpp", 8192, 3, "gemma-4-E4B_q4_0-it.gguf", "b12921-08dc1cea9", 10.0)
    assert "/slots" not in server.paths
    assert set(server.paths) <= {"/health", "/props", "/v1/models"}
    # The server refuses /props without its key, so reading llama.cpp's answer shows the key was sent.


async def test_a_server_without_props_is_read_from_its_model_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(404)
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "g", "owned_by": "vllm", "max_model_len": 32768}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        caps = await probe_endpoint("http://gpu:8000/v1", None, client=client, now=1.0)
    assert caps is not None and (caps.server_kind, caps.n_ctx_per_slot, caps.total_slots) == ("vllm", 32768, None)
    assert caps_from_models({"data": [{"id": "x"}]}, 0).server_kind == "openai_compatible"


async def test_probe_and_store_never_probes_a_cloud_model(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    async def fake_probe(url: str, api_key: str | None, **_: object) -> EndpointCaps:
        called.append(url)
        return EndpointCaps("llama_cpp", 8192, 2, None, None, 1.0)

    monkeypatch.setattr(probe_module, "probe_endpoint", fake_probe)
    config = ModeConfig()
    cloud = {"provider": "openAI", "configuration": {"model": "gpt", "apiKey": "k"}}
    assert await probe_module.probe_and_store(config, cloud) is None
    assert called == []
    caps = await probe_module.probe_and_store(config, LOCAL_ENTRY)
    assert caps is not None and called == ["http://llm:8080/v1"]
    stored = config.values[ENDPOINT_CAPS_KEY]["endpoints"]["http://llm:8080"]
    assert stored["total_slots"] == 2
    assert "server-key" not in str(config.values[ENDPOINT_CAPS_KEY])


async def test_the_clamp_is_the_most_demanding_mode_a_probed_endpoint_serves() -> None:
    config = ModeConfig()
    reader = StoredCapsReader(config)
    assert await reader.max_private_mode() is None
    await CapsStore(config).put("http://llm:8080/v1", EndpointCaps("llama_cpp", 8192, 2, None, None, 1.0))
    assert await reader.max_private_mode() == "cpu"
    assert (await reader.card_availability())["gpu_small"] == "blocked"
    await CapsStore(config).put("http://gpu:8000/v1", EndpointCaps("vllm", 32768, None, None, None, 1.0))
    assert await reader.max_private_mode() == "gpu_large"
    assert (await reader.card_availability())["gpu_large"] == "available"


def test_the_budget_fits_the_slot_and_never_raises_the_answer_limit() -> None:
    small = budget_from_caps("cpu", EndpointCaps("llama_cpp", 4096, 2, None, None, 0))
    assert small is not None
    start = STARTING_BUDGETS["cpu"]
    assert small.max_output_tokens == start.max_output_tokens
    assert small.max_prompt_tokens == 4096 - 500 - probe_module.CONTEXT_MARGIN_TOKENS
    tiny = budget_from_caps("cpu", EndpointCaps("llama_cpp", 1024, 2, None, None, 0))
    assert tiny is not None and tiny.max_output_tokens == 256
    assert tiny.max_prompt_tokens + tiny.max_output_tokens <= 1024
    assert budget_from_caps("cpu", None) is None
    assert budget_from_caps("cpu", EndpointCaps("openai_compatible", None, None, None, None, 0)) is None


async def test_the_budget_probe_reads_stored_answers_and_refreshes_a_missing_one(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(probe_module, "refresh_in_background", lambda _c, e: started.append(e["modelKey"]) or True)
    config = ModeConfig(ai_models={"llm": [LOCAL_ENTRY]})
    budget_probe = CapsBudgetProbe(config)
    assert await budget_probe.probed("cpu", None) is None
    assert started == ["k1"]
    await CapsStore(config).put("http://llm:8080/v1", EndpointCaps("llama_cpp", 4096, 2, None, None, 1e12))
    budget = await budget_probe.probed("cpu", "k1")
    assert budget is not None and budget.max_prompt_tokens == 4096 - 500 - probe_module.CONTEXT_MARGIN_TOKENS
    assert started == ["k1"]


async def test_a_cloud_model_gets_no_budget_from_a_probe() -> None:
    config = ModeConfig(ai_models={"llm": [{"provider": "openAI", "modelKey": "c", "configuration": {"model": "g"}}]})
    assert await CapsBudgetProbe(config).probed("cpu", "c") is None


async def test_a_remote_model_server_is_probed_with_the_key_the_installer_gave(monkeypatch: pytest.MonkeyPatch) -> None:
    """``install.sh --model-url --model-key-file``: the model server on another machine of the private network."""
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_URL", "http://10.1.2.3:8080/v1")
    monkeypatch.setenv("PIPESHUB_LOCAL_LLM_API_KEY", "remote-key")
    server = FakeLlama(total_slots=2, n_ctx=8192, api_key="remote-key")
    async with httpx.AsyncClient(transport=server.transport()) as client:
        caps = await probe_endpoint("http://10.1.2.3:8080/v1", None, client=client, now=1.0)
    assert caps is not None and caps.server_kind == "llama_cpp" and caps.total_slots == 2
