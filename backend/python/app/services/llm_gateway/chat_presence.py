"""Tells indexing that people are using a provider key right now (``llm_window``).

Chat never waits for this and never fails because of it. A process that answers people calls ``watch_chat`` at start-up; from
then on the HTTP hooks of ``wire`` report each model request it sends, and one Redis key per provider key says "somebody used it
in the last minute". A second key, kept for as long as the provider asks, says that it refused one of theirs. The window reads
both: with no stated limit it goes back to its starting size while people are active, and it starts no call while the provider
is refusing them.

A provider key here is the address and credential of the request itself, because HTTP clients are shared between models. So chat
on one model also slows indexing on another behind the same credential. Not seen: requests that do not go through a hooked client
(Bedrock, Google's own client, Ollama's direct transport), and those that carry another credential than indexing does (a token
per process or per person). Indexing then keeps to its own rules.

Nothing is watched while ``INDEXING_LLM_AUTO_CONCURRENCY`` is off.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from app.core.org_context import spawn_detached
from app.services.llm_gateway import wire
from app.services.llm_gateway.fleet_breaker import install_secret_bound, provider_pk
from app.services.llm_gateway.fleet_redis import get_fleet_redis
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.llm_gateway.fleet_redis import FleetRedis

logger = logging.getLogger(__name__)

ACTIVE_FOR_S = 60.0
REFUSED_FOR_S = 10.0
REFUSED_MAX_S = 60.0
_WRITE_EVERY_S = 5.0
_STORE_TIMEOUT_S = 2.0
_MAX_ORIGINS = 1024


def digest_of(origin: wire.Origin) -> str:
    """The Redis name of a provider key: stretched and salted (``provider_pk``), as it covers a credential. Slow the first time."""
    return provider_pk(f"origin:{origin[0]}", origin[1])


def _keys(fleet: FleetRedis, digest: str) -> tuple[str, str]:
    return fleet.key(f"llmw:chat:{digest}"), fleet.key(f"llmw:chat_refused:{digest}")


async def chat_state(fleet: FleetRedis, origin: wire.Origin) -> tuple[bool, bool]:
    """(people used this provider key in the last minute, it is refusing them). Raises when the store cannot say."""
    if not install_secret_bound():
        return False, False
    active_key, refused_key = _keys(fleet, await asyncio.to_thread(digest_of, origin))
    client = fleet.client()
    async with asyncio.timeout(_STORE_TIMEOUT_S):
        return await client.get(active_key) is not None, await client.get(refused_key) is not None


def _for_background_work() -> bool:
    from app.services.model_identity.call_context import peek_call_context
    from app.services.model_identity.workload import WorkloadClass

    ctx = peek_call_context()
    return ctx is not None and ctx.workload_class is WorkloadClass.BACKGROUND


class ChatWatch:
    """Reports the model requests of one process that answers people."""

    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, fleet: Callable[[], FleetRedis | None] = get_fleet_redis,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._loop = loop
        self._fleet = fleet
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._written: OrderedDict[wire.Origin, float] = OrderedDict()
        self._tasks: set[asyncio.Task[Any]] = set()

    def __call__(self, origin: wire.Origin, refused_for_s: float | None) -> None:
        """Called by the HTTP hooks, from any thread, once per request and once per 429 (``refused_for_s``, 0 when not said)."""
        if _for_background_work():
            return
        if refused_for_s is None:
            now = self._monotonic()
            with self._lock:
                if now - self._written.get(origin, -_WRITE_EVERY_S) < _WRITE_EVERY_S:
                    return
                self._written[origin] = now
                self._written.move_to_end(origin)
                while len(self._written) > _MAX_ORIGINS:
                    self._written.popitem(last=False)
        with contextlib.suppress(RuntimeError):  # the process is stopping: its loop has closed
            self._loop.call_soon_threadsafe(self._start, origin, refused_for_s)

    def _start(self, origin: wire.Origin, refused_for_s: float | None) -> None:
        task = spawn_detached(self._write(origin, refused_for_s), name="llm_chat_presence")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write(self, origin: wire.Origin, refused_for_s: float | None) -> None:
        fleet = self._fleet()
        if fleet is None or not install_secret_bound():
            return
        try:
            active_key, refused_key = _keys(fleet, await asyncio.to_thread(digest_of, origin))
            client = fleet.client()
            async with asyncio.timeout(_STORE_TIMEOUT_S):
                await client.set(active_key, "1", px=int(ACTIVE_FOR_S * 1000))
                if refused_for_s is not None:
                    pause_s = min(REFUSED_MAX_S, max(1.0, refused_for_s or REFUSED_FOR_S))
                    await client.set(refused_key, "1", px=int(pause_s * 1000))
        except Exception as exc:
            log_failure(logger, "llm_window.store_unavailable", exc, include_error_text=False)


def watch_chat() -> bool:
    """Report this process's model requests as people's, when indexing sizes its calls automatically. Call it on the main loop."""
    from app.services.llm_gateway.llm_window import configured_mode

    if configured_mode() == "off":
        return False
    wire.watch_requests(ChatWatch(asyncio.get_running_loop()))
    return True


async def bind_and_watch_chat(config_service: Any, log: Any) -> Any | None:  # noqa: ANN401 - ConfigurationService, any logger
    """``watch_chat`` for a process that has no fleet Redis yet (the harness worker, the model gateway): also binds it, in the
    background. Returns what to ``close`` at the end, or None when nothing is watched."""
    if not watch_chat():
        return None
    from app.services.llm_gateway.query_rate import QueryRateBinding

    binding = QueryRateBinding(config_service, log)
    await binding.start()
    return binding
