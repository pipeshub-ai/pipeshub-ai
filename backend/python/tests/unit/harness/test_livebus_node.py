"""Live frames of an install without a Redis server: posted to Node with the attempt's token, never in a run's way."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.harness import livebus_node
from app.harness.journal_node import NodeJournal
from app.harness.livebus import RedisLiveBus
from app.harness.livebus_node import (
    NODE_BATCH_BYTES,
    NODE_BATCH_FRAMES,
    QUEUE_FRAMES,
    LiveSinks,
    NodeLiveBus,
)
from harness_core.journal.types import LIVE_FRAMES, AttemptToken, LiveFrame
from harness_core.testing.contracts.livebus import frame
from tests.unit.harness.test_node_journal_client import _claimed, _Credential

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

VECTORS = Path(__file__).resolve().parents[5] / "contracts" / "harness" / "vectors"


class _Uncapped:
    """The rate cap is the Redis bus's (test_livebus.py); here every frame of a burst counts."""

    def admit(self, _run_id: str) -> bool:
        return True


class _Node:
    """A Node that grants every claim and keeps the live posts it is sent."""

    def __init__(self, features: list[str] | None = None) -> None:
        self.features = [LIVE_FRAMES] if features is None else features
        self.posts: list[tuple[str, str, dict[str, Any]]] = []
        self.answer: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None
        self.under_way = 0
        self.most_under_way = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/claim"):
            run_id = request.url.path.split("/")[-2]
            body = _claimed(token=f"tok-{run_id}")
            body["run"] |= {"runId": run_id, "sessionId": f"ses-{run_id}"}
            body["journal"] = {"lastSeq": {f"ses-{run_id}": 3}}
            body["nodeCapabilities"] = {"harnessMajor": 2, "features": self.features}
            return httpx.Response(200, json=body)
        sent = json.loads(request.content)
        self.posts.append((request.url.path, request.headers["authorization"], sent))
        self.under_way += 1
        self.most_under_way = max(self.most_under_way, self.under_way)
        try:
            if self.answer is not None:
                return await self.answer(request)
            await asyncio.sleep(0)
            return httpx.Response(200, json={"accepted": len(sent["frames"])})
        finally:
            self.under_way -= 1

    def journal(self) -> NodeJournal:
        return NodeJournal(
            base_url="http://node",
            credentials=_Credential(),
            http_client=httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(self.handler)),
        )

    def numbers(self, run_id: str = "run-1") -> list[int]:
        return [int(f["n"]) for path, _, sent in self.posts if f"/{run_id}/" in path for f in sent["frames"]]


async def _bus(node: _Node, *runs: str, **options: Any) -> tuple[NodeLiveBus, NodeJournal]:  # noqa: ANN401
    journal = node.journal()
    for run_id in runs or ("run-1",):
        assert await journal.claim(run_id, worker_id="w1", org_id="org-1") is not None
    return NodeLiveBus(journal, **{"cap": _Uncapped(), "interval_s": 0.0, **options}), journal


async def _sent(bus: NodeLiveBus) -> None:
    async with asyncio.timeout(10):
        while bus._tasks:
            _ = await asyncio.wait(set(bus._tasks))
            await asyncio.sleep(0)


def _at_once(bus: NodeLiveBus, published: LiveFrame) -> None:
    """Publishes without giving the loop a turn: a publish that waited for anything fails here."""
    with pytest.raises(StopIteration):
        bus.publish(published).send(None)


async def test_frames_go_to_the_runs_route_with_its_attempt_token_in_order() -> None:
    node = _Node()
    bus, _ = await _bus(node)
    for n in range(1, 251):
        await bus.publish(frame(n=n))
    await _sent(bus)
    assert node.numbers() == list(range(1, 251))
    assert node.most_under_way == 1
    assert max(len(sent["frames"]) for _, _, sent in node.posts) <= NODE_BATCH_FRAMES
    for path, bearer, sent in node.posts:
        assert path == "/api/v1/agent-harness/internal/runs/run-1/live"
        assert bearer == "Bearer tok-run-1"
        assert {k: v for k, v in sent.items() if k != "frames"} == {
            "attemptId": "att-1",
            "fence": 1,
            "channel": "live",
        }


@pytest.mark.parametrize(("channel", "name"), [("live", "livebus-frames.json"), ("activity", "activity-frames.json")])
async def test_every_frame_of_the_shared_vector_is_posted_as_the_vector_has_it(channel: Any, name: str) -> None:  # noqa: ANN401
    cases = json.loads((VECTORS / name).read_text(encoding="utf-8"))["frames"]
    for case in cases:
        raw = case["frame"]
        node = _Node()
        bus, journal = await _bus(node, raw["runId"], channel=channel)
        for attempt in journal._attempts.values():
            attempt.fence = raw["fence"]
        journal._attempts = {(raw["runId"], "att-1", raw["fence"]): a for a in journal._attempts.values()}
        await bus.publish(LiveFrame(raw["runId"], raw["fence"], raw["modelAttempt"], raw["n"], raw["kind"], raw["data"]))
        await _sent(bus)
        assert [sent["frames"] for _, _, sent in node.posts] == [[case["fields"]]]
        assert node.posts[0][2]["channel"] == channel


async def test_a_node_that_does_not_name_the_route_is_sent_nothing() -> None:
    node = _Node(features=["message_parts"])
    bus, _ = await _bus(node)
    await bus.publish(frame())
    await bus.publish(frame(run_id="run-of-another-worker"))
    await _sent(bus)
    assert node.posts == []


async def test_a_node_that_never_answers_holds_no_publish_and_is_left_alone_for_the_backoff() -> None:
    node = _Node()

    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError

    node.answer = never
    bus, _ = await _bus(node, timeout_s=0.05, backoff_s=60)
    for n in range(1, 50):
        _at_once(bus, frame(n=n))
    await _sent(bus)
    assert len(node.posts) == 1
    with pytest.raises(ConnectionError):
        await bus.publish(frame(n=50))
    assert len(node.posts) == 1


@pytest.mark.parametrize("down", ["refused", "500"])
async def test_a_node_that_is_down_loses_frames_only_until_it_is_back(
    down: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(livebus_node, "time", SimpleNamespace(monotonic=lambda: now[0]))
    node = _Node()

    async def fail(request: httpx.Request) -> httpx.Response:
        if down == "refused":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(500)

    node.answer = fail
    bus, _ = await _bus(node, backoff_s=60)
    _at_once(bus, frame(n=1))
    await _sent(bus)
    with pytest.raises(ConnectionError):
        await bus.publish(frame(n=2))
    node.answer = None
    node.posts.clear()
    now[0] += 61
    await bus.publish(frame(n=3))
    await _sent(bus)
    assert node.numbers() == [3]


async def test_a_slow_post_pauses_its_own_run_and_no_other() -> None:
    node = _Node()

    async def slow_for_the_first(request: httpx.Request) -> httpx.Response:
        if "/run-1/" in request.url.path:
            await asyncio.Event().wait()
        return httpx.Response(200)

    node.answer = slow_for_the_first
    bus, _ = await _bus(node, "run-1", "run-2", timeout_s=0.05, backoff_s=60)
    await bus.publish(frame(n=1))
    await _sent(bus)
    with pytest.raises(ConnectionError):
        await bus.publish(frame(n=2))
    await bus.publish(frame(run_id="run-2", n=1))
    await _sent(bus)
    assert [path.split("/")[-2] for path, _, _ in node.posts] == ["run-1", "run-2"]


async def test_a_refused_attempt_stops_its_own_frames_and_no_other_runs() -> None:
    node = _Node()

    async def refuse_the_first(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401 if "/run-1/" in request.url.path else 200)

    node.answer = refuse_the_first
    bus, _ = await _bus(node, "run-1", "run-2")
    await bus.publish(frame(n=1))
    await bus.publish(frame(run_id="run-2", n=1))
    await _sent(bus)
    with pytest.raises(ConnectionError):
        await bus.publish(frame(n=2))
    await bus.publish(frame(run_id="run-2", n=2))
    await _sent(bus)
    assert (node.numbers("run-1"), node.numbers("run-2")) == ([1], [1, 2])


async def test_a_superseded_attempt_stays_refused_while_its_successor_publishes() -> None:
    node = _Node()

    async def refuse(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    node.answer = refuse
    bus, _ = await _bus(node)
    await bus.publish(frame(n=1))
    await _sent(bus)
    await bus.publish(frame(fence=frame().fence + 1, n=1))
    with pytest.raises(ConnectionError):
        await bus.publish(frame(n=2))
    assert node.numbers() == [1]


async def test_what_waits_is_bounded_and_a_frame_too_large_to_post_is_dropped() -> None:
    node = _Node()
    bus, _ = await _bus(node)
    _at_once(bus, frame(n=1, text="x" * NODE_BATCH_BYTES))
    for n in range(2, QUEUE_FRAMES + 50):
        _at_once(bus, frame(n=n))
    await _sent(bus)
    assert node.numbers() == list(range(2, QUEUE_FRAMES + 2))


async def test_a_run_that_left_this_worker_still_sends_its_suggested_questions() -> None:
    node = _Node()
    bus, journal = await _bus(node, channel="activity")
    journal.forget(AttemptToken("run-1", "att-1", 1))
    await bus.publish(LiveFrame("run-1", 1, 0, 0, "followups", {"items": []}))
    await _sent(bus)
    assert [sent["frames"][0]["k"] for _, _, sent in node.posts] == ["followups"]


async def test_closing_drops_what_is_queued_and_waits_for_nothing() -> None:
    node = _Node()

    async def never(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError

    node.answer = never
    bus, _ = await _bus(node, timeout_s=60)
    await bus.publish(frame())
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        await bus.aclose()
    assert not bus._tasks


@pytest.mark.parametrize("mode", ["postgres", "inprocess"])
async def test_without_a_redis_server_the_sinks_post_to_node(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    import fakeredis

    monkeypatch.setenv("REDIS_MODE", mode)
    for live in (None, RedisLiveBus(fakeredis.FakeAsyncRedis(decode_responses=True))):
        sinks = LiveSinks(live, _Node().journal())
        assert isinstance(sinks.chat, NodeLiveBus)
        assert isinstance(sinks.activity(), NodeLiveBus)
        assert sinks.transport == "node"


async def test_with_a_redis_the_sinks_are_the_redis_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    import fakeredis

    monkeypatch.setenv("REDIS_MODE", "standalone")
    live = RedisLiveBus(fakeredis.FakeAsyncRedis(decode_responses=True))
    sinks = LiveSinks(live, _Node().journal())
    assert sinks.chat is live
    assert isinstance(sinks.activity(), RedisLiveBus)
    assert sinks.transport == "redis"
    down = LiveSinks(None, _Node().journal())
    assert (down.chat, down.activity(), down.transport) == (None, None, "none")
