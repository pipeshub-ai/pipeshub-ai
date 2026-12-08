"""The real configuration cache and the real AI-mode resolver in generated worlds.

Each world mixes random mode saves, change notifications that arrive, arrive late or are lost, slow and failing
store reads and a change feed that stops and starts. Saves, notifications and resolves are ordered by event, so two
saves at the same instant are told apart. Safety oracle: a resolve never answers cloud when (a) a deployment floor is
set, (b) the store held a Private mode continuously from 90.5 s before the resolve began until it ended (the 30 s
cache age plus the resolver's own windows), or (c) a Private save was announced before the resolve began and the store
held Private from that save until the resolve ended.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai_mode.errors import AiModeUnavailable
from app.ai_mode.resolver import AiModeResolver

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

KEY = "/services/aiModels"
PRIVATE = {"cpu", "gpu_small", "gpu_large"}
# The generated worlds that found a slow read cached as fresh after a lost notification.
SEED0 = 179633011869
WORLDS = 3000


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _service(store: AsyncMock) -> ConfigurationService:
    with (
        patch("app.config.configuration_service.os.getenv") as getenv,
        patch("app.config.configuration_service.EncryptionService.get_instance") as enc,
    ):
        getenv.side_effect = lambda key, default=None: {"SECRET_KEY": "test-secret", "KV_STORE_TYPE": "redis"}.get(
            key, default
        )
        enc.return_value = MagicMock()
        from app.config.configuration_service import ConfigurationService

        with patch.object(ConfigurationService, "_start_watch"):
            return ConfigurationService(logger=logging.getLogger("test-resolver-worlds"), key_value_store=store)


def _doc(mode: str | None) -> dict:
    return {"llm": [], "embedding": []} | ({"aiMode": {"mode": mode, "overrides": {}, "contractVersion": 1}} if mode else {})


async def _world(seed: int, floor: str | None) -> list[tuple]:
    rnd = random.Random(seed)
    clock = _Clock()
    seq = iter(range(1, 1_000_000))
    # Ordered by event, not by clock: several saves can land at the same instant.
    history: list[tuple[float, int, str | None]] = [(float("-inf"), 0, None)]
    announced: list[tuple[int, int, str | None]] = []  # (announcement event, save event, mode)
    state = {"mode": None, "fail": False, "feed": True}
    gates: list[asyncio.Event] = []

    async def get_key(key: str, **_: object) -> object:
        mode_at_start, fail = state["mode"], state["fail"]
        if rnd.random() < 0.3:
            gate = asyncio.Event()
            gates.append(gate)
            await gate.wait()
        if fail:
            raise ConnectionError("store down")
        return _doc(mode_at_start)

    def deliver(key: str) -> bool:
        """A notification reaches the subscription only while the feed runs; a stopped feed loses it."""
        if state["feed"]:
            svc._invalidation_callback(key)
        return bool(state["feed"])

    async def publish(key: str) -> None:
        deliver(key)

    store = AsyncMock()
    store.get_key = get_key
    store.publish_change = publish
    results: list[tuple] = []
    with patch("app.config.configuration_service.time.monotonic", clock):
        svc = _service(store)
        resolver = AiModeResolver(svc, env_mode=floor, clock=clock)
        pending: list[tuple[int, str | None]] = []
        tasks: list[asyncio.Future] = []

        async def resolve() -> None:
            began, began_at = clock.now, next(seq)
            try:
                answer = await resolver.resolve("org")
                results.append((began, began_at, next(seq), answer.mode))
            except AiModeUnavailable:
                results.append((began, began_at, next(seq), None))

        for _ in range(rnd.randint(10, 40)):
            x = rnd.random()
            if x < 0.2:
                mode = rnd.choice([None, "cloud", "cpu", "gpu_small", "gpu_large"])
                state["mode"] = mode
                saved = next(seq)
                history.append((clock.now, saved, mode))
                fate = rnd.random()
                if fate < 0.5:
                    if deliver(KEY):
                        announced.append((next(seq), saved, mode))
                elif fate < 0.8:
                    pending.append((saved, mode))
                # else: the notification is lost
            elif x < 0.3 and pending:
                saved, mode = pending.pop(0)
                if deliver(KEY):
                    announced.append((next(seq), saved, mode))
            elif x < 0.5:
                tasks.append(asyncio.ensure_future(resolve()))
            elif x < 0.6:
                state["fail"] = not state["fail"]
            elif x < 0.65:
                state["feed"] = not state["feed"]
            elif x < 0.8 and gates:
                gates.pop(rnd.randrange(len(gates))).set()
            else:
                clock.now += rnd.choice([0.1, 1, 3, 6, 15, 31, 45, 61, 95])
            await asyncio.sleep(0)
        while gates or not all(task.done() for task in tasks):
            for gate in list(gates):
                gate.set()
                gates.remove(gate)
            await asyncio.sleep(0)
        # A resolve that raised anything but AiModeUnavailable recorded no result: fail the world, never skip it.
        await asyncio.gather(*tasks)

    def private_from(save: int, until: int) -> bool:
        """Every save from ``save`` (included) up to event ``until`` was Private."""
        return all(m in PRIVATE for _, s, m in history if save <= s <= until)

    def private_since(when: float, until: int) -> bool:
        """The store held Private from clock time ``when`` until event ``until``."""
        holding = [s for t, s, _ in history if t <= when][-1]
        return private_from(holding, until)

    bad = []
    for began, began_at, ended_at, mode in results:
        if mode != "cloud":
            continue
        if floor or private_since(began - 90.5, ended_at):
            bad.append((seed, began, "floor" if floor else "private for 90 s"))
            continue
        if any(at < began_at and m in PRIVATE and private_from(saved, ended_at) for at, saved, m in announced):
            bad.append((seed, began, "announced private"))
    return bad


@pytest.mark.timeout(180)
@pytest.mark.asyncio
async def test_no_generated_world_answers_cloud_over_a_held_private_mode() -> None:
    logging.disable(logging.CRITICAL)
    try:
        violations = []
        for i in range(WORLDS):
            violations += await _world(SEED0 + i, "cpu" if i % 10 == 0 else None)
    finally:
        logging.disable(logging.NOTSET)
    assert violations == []


@pytest.mark.asyncio
async def test_a_slow_read_across_a_lost_notification_is_not_served_past_the_age_bound() -> None:
    """The world the generator found, by hand: a resolve whose read began before a cpu save that was never announced
    and took 40 s answers what it read; the next resolve, 41 s after the save, reads the store again."""
    clock = _Clock()
    state = {"mode": None}
    gate, started, reads = asyncio.Event(), asyncio.Event(), {"n": 0}

    async def get_key(key: str, **_: object) -> object:
        reads["n"] += 1
        mode = state["mode"]
        if reads["n"] == 1:
            started.set()
            await gate.wait()
        return _doc(mode)

    store = AsyncMock()
    store.get_key = get_key
    with patch("app.config.configuration_service.time.monotonic", clock):
        resolver = AiModeResolver(_service(store), env_mode=None, clock=clock)
        slow = asyncio.ensure_future(resolver.resolve("org"))
        await started.wait()
        state["mode"] = "cpu"
        clock.now += 40
        gate.set()
        assert (await slow).mode == "cloud"
        clock.now += 1
        after = await resolver.resolve("org")
    assert (after.mode, after.source) == ("cpu", "stored")
    assert reads["n"] == 2
