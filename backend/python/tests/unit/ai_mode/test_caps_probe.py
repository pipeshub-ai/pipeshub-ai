"""The endpoint probe, the stored answers, the clamp they allow and the budget they give a call."""

from __future__ import annotations

import asyncio

import httpx
import pytest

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
    # The thinking an asker may choose is reserved too, so a thinking call still fits the slot.
    assert small.thinking_tokens == start.thinking_tokens == 256
    assert small.max_prompt_tokens == 4096 - 500 - 256 - probe_module.CONTEXT_MARGIN_TOKENS
    tiny = budget_from_caps("cpu", EndpointCaps("llama_cpp", 1024, 2, None, None, 0))
    assert tiny is not None and tiny.max_output_tokens == 256
    assert tiny.max_prompt_tokens + tiny.max_output_tokens + (tiny.thinking_tokens or 0) <= 1024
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
    assert budget is not None and budget.max_prompt_tokens == 4096 - 500 - 256 - probe_module.CONTEXT_MARGIN_TOKENS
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


NAMED_LOCAL = {
    "provider": "openAICompatible", "modelKey": "k2", "isDefault": True, "locality": "local",
    "configuration": {"endpoint": "http://llm.internal:8080/v1", "model": "gemma", "apiKey": "entry-key"},
}


def _record_dials(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every TCP connection any httpx client opens, by the host it dials; none is opened."""
    import httpcore
    from httpcore._backends.auto import AutoBackend

    dialled: list[str] = []

    async def connect_tcp(self: object, host: str, port: int, **_: object) -> object:
        dialled.append(host)
        raise httpcore.ConnectError("recorded, not connected")

    monkeypatch.setattr(AutoBackend, "connect_tcp", connect_tcp)
    return dialled


def _resolves_public(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    import anyio

    async def getaddrinfo(host: str, port: int, **_: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(anyio, "getaddrinfo", getaddrinfo)


def _private_world(monkeypatch: pytest.MonkeyPatch) -> ModeConfig:
    import secrets

    from app.ai_mode import runtime

    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    monkeypatch.delenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", raising=False)
    runtime.reset_for_tests()
    config = ModeConfig("cpu", ai_models={"llm": [NAMED_LOCAL]})
    runtime.remember_config_service(config)
    return config


async def test_the_probe_after_a_health_check_never_dials_a_local_name_that_resolves_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe sends the entry's key, so it holds the same dial rule as the model's own client."""
    config = _private_world(monkeypatch)
    _resolves_public(monkeypatch)
    dialled = _record_dials(monkeypatch)
    with pytest.raises(httpx.ConnectError):
        await probe_module.probe_and_store(config, NAMED_LOCAL)
    assert dialled == [], f"the probe dialled {dialled}"


async def test_the_background_probe_never_dials_a_local_name_that_resolves_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _private_world(monkeypatch)
    _resolves_public(monkeypatch)
    dialled = _record_dials(monkeypatch)
    assert await CapsBudgetProbe(config).probed("cpu", "k2") is None
    probes = [t for t in asyncio.all_tasks() if t.get_name() == "ai-mode-probe"]
    assert probes, "no background probe started"
    await asyncio.gather(*probes)
    assert not probe_module._in_flight, "the background probe did not finish"
    assert dialled == [], f"the background probe dialled {dialled}"


@pytest.mark.parametrize(
    "entry",
    [None, {"provider": "openAI", "configuration": {"model": "gpt", "apiKey": "k"}}],
    ids=["no-entry", "cloud-entry"],
)
async def test_the_probe_client_is_refused_for_anything_but_a_local_model(
    monkeypatch: pytest.MonkeyPatch, entry: dict | None,
) -> None:
    """The client carries the entry's key, so it is built only when the locality guard marked it as a local model's."""
    from app.ai_mode.guard import LocalityRefused

    _private_world(monkeypatch)
    with pytest.raises(LocalityRefused):
        probe_module._probe_client("http://10.0.0.5:8080/v1", entry)


async def test_the_probe_never_goes_through_an_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _private_world(monkeypatch)
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    dialled = _record_dials(monkeypatch)
    entry = {**NAMED_LOCAL, "configuration": {**NAMED_LOCAL["configuration"], "endpoint": "http://10.0.0.5:8080/v1"}}
    with pytest.raises(httpx.ConnectError):
        await probe_module.probe_and_store(config, entry)
    assert dialled == ["10.0.0.5"], f"the probe dialled {dialled}"


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
def test_a_thinking_call_fits_its_slot(mode: str) -> None:
    for n_ctx in (1_024, 4_096, 8_192, 16_384, 32_768):
        budget = budget_from_caps(mode, EndpointCaps("llama_cpp", n_ctx, 2, None, None, 0))
        assert budget is not None and budget.max_prompt_tokens is not None and budget.max_output_tokens is not None
        thinking = budget.thinking_tokens or 0
        assert budget.max_prompt_tokens + budget.max_output_tokens + thinking <= n_ctx


async def test_a_props_page_that_is_not_json_falls_back_to_the_model_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, text="<html>not here</html>", headers={"content-type": "text/html"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "g", "owned_by": "vllm", "max_model_len": 32768}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        caps = await probe_endpoint("http://gpu:8000/v1", None, client=client, now=1.0)
    assert caps is not None and (caps.server_kind, caps.n_ctx_per_slot) == ("vllm", 32768)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html/>"))) as client:
        assert await probe_endpoint("http://gpu:8000/v1", None, client=client, now=1.0) is None


def test_the_model_list_answer_is_the_configured_models() -> None:
    listing = {"data": [{"id": "big", "owned_by": "vllm", "max_model_len": 32768},
                        {"id": "small", "owned_by": "vllm", "max_model_len": 1024}]}
    assert caps_from_models(listing, 0, "small").n_ctx_per_slot == 1024
    assert caps_from_models(listing, 0, "absent").n_ctx_per_slot is None  # never another model's context
    alias = {"data": [{"id": "served-name", "owned_by": "vllm", "max_model_len": 8192}]}
    assert caps_from_models(alias, 0, "configured-name").n_ctx_per_slot == 8192


async def test_two_models_on_one_endpoint_each_get_their_own_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_module, "refresh_in_background", lambda *_: True)
    url = "http://gpu:8000/v1"
    big = {**LOCAL_ENTRY, "modelKey": "big", "configuration": {"endpoint": url, "model": "big"}}
    small = {**LOCAL_ENTRY, "modelKey": "small", "isDefault": False, "configuration": {"endpoint": url, "model": "small"}}
    config = ModeConfig(ai_models={"llm": [big, small]})
    store = CapsStore(config)
    await store.put(url, EndpointCaps("vllm", 32768, None, "big", None, 1e12), "big")
    await store.put(url, EndpointCaps("vllm", 1024, None, "small", None, 1e12), "small")
    budget_probe = CapsBudgetProbe(config)
    small_budget = await budget_probe.probed("cpu", "small")
    big_budget = await budget_probe.probed("cpu", "big")
    assert small_budget is not None and small_budget.max_output_tokens == 256
    assert big_budget is not None and big_budget.max_output_tokens == 500
    # A llama.cpp answer is the whole server's: every model configured on it reads it.
    await store.put("http://llm:8080/v1", EndpointCaps("llama_cpp", 8192, 2, "gemma", None, 1e12), "gemma")
    assert (await store.get("http://llm:8080/v1", "any-name")) is not None


async def test_a_service_that_may_not_store_the_answer_probes_once_and_uses_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The indexing service reads the stored answers but may not write them. Its model calls start a probe when the
    answer is missing; a refused write must not start another probe on every later call."""
    import logging

    from app.ai_mode import caps as caps_module

    monkeypatch.setattr(caps_module, "_unstored", {})
    probes: list[str] = []

    async def fake_probe(url: str, api_key: str | None, **_: object) -> EndpointCaps:
        probes.append(url)
        return EndpointCaps("llama_cpp", 4096, 2, None, None, 1e12)

    monkeypatch.setattr(probe_module, "probe_endpoint", fake_probe)
    config = ModeConfig(ai_models={"llm": [LOCAL_ENTRY]})

    async def refused(key: str, value: object, **_: object) -> bool:
        return False

    monkeypatch.setattr(config, "set_config", refused)
    caplog.set_level(logging.WARNING, logger="app.ai_mode.probe")
    budgets = []
    for _ in range(3):
        budgets.append(await CapsBudgetProbe(config).probed("cpu", "k1"))
        await asyncio.gather(*[t for t in asyncio.all_tasks() if t.get_name() == "ai-mode-probe"])
    assert probes == ["http://llm:8080/v1"]
    assert budgets[0] is None  # the first call keeps the mode's starting budget while the probe runs
    from app.ai_mode.budget import STARTING_BUDGETS

    # The slot's context less the answer, the margin and the thinking reserve every call keeps.
    expected = 4096 - 500 - probe_module.CONTEXT_MARGIN_TOKENS - (STARTING_BUDGETS["cpu"].thinking_tokens or 0)
    assert all(b is not None and b.max_prompt_tokens == expected for b in budgets[1:])
    assert ENDPOINT_CAPS_KEY not in config.values
    assert [r.getMessage() for r in caplog.records].count("ai_mode.endpoint_caps_unstored") == 1


async def test_an_older_stored_answer_does_not_drop_a_newer_unstored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe A's write waits; probe B's newer answer is not stored. A's write then succeeds: B's answer must stay."""
    from app.ai_mode import caps as caps_module

    monkeypatch.setattr(caps_module, "_unstored", {})
    config = ModeConfig()
    entered, finish = asyncio.Event(), asyncio.Event()
    outcomes = iter([True, False])

    async def set_config(key: str, value: object, **_: object) -> bool:
        stored = next(outcomes)
        if stored:
            entered.set()
            await finish.wait()
        return stored

    monkeypatch.setattr(config, "set_config", set_config)
    older = EndpointCaps("llama_cpp", 4096, 2, None, None, 1.0)
    newer = EndpointCaps("llama_cpp", 8192, 4, None, None, 2.0)
    first = asyncio.create_task(CapsStore(config).put("http://llm:8080/v1", older))
    await entered.wait()
    assert await CapsStore(config).put("http://llm:8080/v1", newer) is False
    finish.set()
    assert await first is True
    assert caps_module._unstored == {"http://llm:8080": newer}


async def test_a_stored_answer_stays_in_this_process_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store read that fails right after a probe still answers its caps from the cache the write filled."""
    from app.ai_mode import caps as caps_module

    monkeypatch.setattr(caps_module, "_unstored", {})
    config = ModeConfig()
    writes: list[dict[str, object]] = []
    stored_set_config = config.set_config

    async def set_config(key: str, value: object, **kwargs: object) -> bool:
        writes.append(kwargs)
        return await stored_set_config(key, value, **kwargs)

    monkeypatch.setattr(config, "set_config", set_config)
    assert await CapsStore(config).put("http://llm:8080/v1", EndpointCaps("llama_cpp", 8192, 2, None, None, 1.0))
    assert writes == [{"keep_in_cache": True}]
