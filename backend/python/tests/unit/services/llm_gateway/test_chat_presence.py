"""Indexing gives way to people on the same provider key: what is reported, and what the window does with it."""

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from app.agents.agent_loop.direct_transport import _watched
from app.services.llm_gateway import chat_presence as mod
from app.services.llm_gateway import llm_window, wire
from app.services.llm_gateway.fleet_redis import FleetRedis
from app.services.llm_gateway.gateway import LLMGateway
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.services.llm_gateway.llm_window import LLMWindow, WindowBusy
from tests.support.eventually import until
from tests.support.spend_world import SimClock

ORIGIN = ("model.test:", "authorization=Bearer k1")
PK = "pk0"


@pytest.fixture(autouse=True)
def _bound(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(mod, "install_secret_bound", lambda: True)
    yield
    wire.watch_requests(None)


def _watch(fleet: FleetRedis) -> mod.ChatWatch:
    watch = mod.ChatWatch(asyncio.get_running_loop(), fleet=lambda: fleet)
    wire.watch_requests(watch)
    return watch


def _client(status: int = 200, headers: dict[str, str] | None = None, key: str = "k1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, headers=headers, json={})),
        headers={"Authorization": f"Bearer {key}"},
    )


async def _reported(fleet: FleetRedis) -> bool:
    return (await mod.chat_state(fleet, ORIGIN))[0]


async def _drain(watch: mod.ChatWatch) -> None:
    await asyncio.sleep(0)  # the hook posts to the loop
    while watch._tasks:
        await asyncio.gather(*watch._tasks)


async def test_a_persons_request_is_reported_under_its_credential_only(fleet: FleetRedis) -> None:
    watch = _watch(fleet)
    async with _client() as client:
        wire.install_wire_hook(client)
        await client.post("http://model.test/v1/chat/completions")
    await _drain(watch)
    assert await mod.chat_state(fleet, ORIGIN) == (True, False)
    assert await mod.chat_state(fleet, (ORIGIN[0], "authorization=Bearer k2")) == (False, False)
    keys = [k.decode() if isinstance(k, bytes) else k for k in await fleet.client().keys("*")]
    assert keys and not any("k1" in k or "model.test" in k for k in keys)


@pytest.mark.parametrize(("headers", "seconds"), [({"Retry-After": "7"}, 7), ({}, 10), ({"Retry-After": "900"}, 60)])
async def test_a_refusal_is_reported_for_as_long_as_the_provider_asks(
    fleet: FleetRedis, headers: dict[str, str], seconds: int
) -> None:
    watch = _watch(fleet)
    async with _client(429, headers) as client:
        wire.install_wire_hook(client)
        await client.post("http://model.test/v1/chat/completions")
    await _drain(watch)
    assert await mod.chat_state(fleet, ORIGIN) == (True, True)
    left = await fleet.client().pttl(mod._keys(fleet, mod.digest_of(ORIGIN))[1])
    assert (seconds - 2) * 1000 < left <= seconds * 1000


@pytest.mark.parametrize("path", ["/v1/embeddings", "/v2/embed", "/v1/models/m:batchEmbedContents"])
async def test_embedding_requests_are_not_chat(fleet: FleetRedis, path: str) -> None:
    watch = _watch(fleet)
    async with _client() as client:
        wire.install_wire_hook(client)
        await client.post(f"http://model.test{path}")
    await _drain(watch)
    assert not await _reported(fleet)


async def test_background_work_of_an_answering_process_is_not_chat(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_for_background_work", lambda: True)
    watch = _watch(fleet)
    watch(ORIGIN, None)
    await _drain(watch)
    assert not await _reported(fleet)


async def test_a_call_through_the_gateway_is_reported_too(fleet: FleetRedis) -> None:
    watch = _watch(fleet)
    async with _client() as client:
        wire.install_wire_hook(client)
        await LLMGateway(4).call(lambda: client.post("http://model.test/v1"), provider="p", credential="c", hooked=True)
    await _drain(watch)
    assert await _reported(fleet)


async def test_a_direct_transports_own_client_is_watched_once(fleet: FleetRedis) -> None:
    class Sdk:
        def __init__(self, client: httpx.AsyncClient) -> None:
            self._client = client

    async with _client() as client:
        sdk = Sdk(client)
        _watched(Sdk(sdk))  # type: ignore[arg-type]
        assert client.event_hooks["request"] == []  # nobody watches
        watch = _watch(fleet)
        _watched(Sdk(sdk))  # type: ignore[arg-type]
        _watched(Sdk(sdk))  # type: ignore[arg-type]
        assert len(client.event_hooks["request"]) == 1
        await client.post("http://model.test/v1/messages")
    await _drain(watch)
    assert await _reported(fleet)


async def test_a_broken_store_never_reaches_the_request(fleet: FleetRedis) -> None:
    def down() -> FleetRedis:
        raise ConnectionError("down")

    watch = mod.ChatWatch(asyncio.get_running_loop(), fleet=lambda: FleetRedis(down, lambda k: k))  # type: ignore[arg-type]
    wire.watch_requests(watch)
    async with _client() as client:
        wire.install_wire_hook(client)
        assert (await client.post("http://model.test/v1")).status_code == 200
    await _drain(watch)


async def test_nothing_is_watched_while_the_window_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_window, "configured_mode", lambda: "off")
    assert mod.watch_chat() is False and wire._watcher is None
    assert await mod.bind_and_watch_chat(None, None) is None
    monkeypatch.setattr(llm_window, "configured_mode", lambda: "observe")
    assert mod.watch_chat() is True and wire._watcher is not None


async def test_the_window_learns_the_key_from_its_own_calls_and_steps_back(fleet: FleetRedis, sim_clock: SimClock) -> None:
    now = [0.0]
    w = LLMWindow(4, cap=16, mode="on", fleet=lambda: fleet, monotonic=lambda: now[0])
    gateway = LLMGateway(4, window=w)
    async with _client() as client:
        wire.install_wire_hook(client)

        async def index() -> None:
            await gateway.call(lambda: client.post("http://model.test/v1"), provider="p", credential="c", hooked=True)

        await index()
        (pk,) = w._seen
        state = fleet.key(f"llmw:{{{pk}}}:state")
        await fleet.client().hset(state, "limit", 9)
        watch = _watch(fleet)
        watch(ORIGIN, None)
        await _drain(watch)
        wire.watch_requests(None)
        now[0] += 4
        await index()
        assert w._seen[pk].limit == 4
        await fleet.client().delete(*mod._keys(fleet, mod.digest_of(ORIGIN)))
        now[0] += 4
        await index()
        assert w._seen[pk].limit == 9  # its earlier size is kept


async def test_no_call_starts_while_the_provider_refuses_people(fleet: FleetRedis) -> None:
    now = [0.0]
    slept: list[float] = []
    reported = asyncio.Event()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds
        if len(slept) == 3:
            await fleet.client().delete(mod._keys(fleet, mod.digest_of(ORIGIN))[1])
            reported.set()

    w = LLMWindow(4, cap=16, mode="on", fleet=lambda: fleet, monotonic=lambda: now[0], sleep=sleep)
    w._note_origin(PK, ORIGIN)
    watch = _watch(fleet)
    watch(ORIGIN, 30.0)
    await _drain(watch)
    with pytest.raises(WindowBusy):
        async with w.slot(PK, 10, CrossLoopSemaphore(4).slot, max_wait_s=0.5):
            pytest.fail("started while people are refused")
    async with w.slot(PK, 10, CrossLoopSemaphore(4).slot):
        assert reported.is_set()
    await until(lambda: w._seen[PK].in_use == 0)
