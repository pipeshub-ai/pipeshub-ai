"""The parsing service's hand-off at shutdown: tell the router first, stop later.

After a pod is told to stop, the Service keeps routing requests to it for a while: a few seconds while the endpoint
removal spreads when other pods are ready, and until the readiness probe has failed often enough when it is the only
pod or the kubelet stops it without deleting it. A process that stops accepting connections before then fails those
requests, which the caller cannot tell from an outage. The Helm chart sizes the delay from the readiness probe for that reason. This module lets the service
mark itself *draining* the moment it gets SIGTERM (``/health/ready`` then answers 503, so a readiness probe or a load
balancer takes it out of rotation) and keep serving for ``PARSING_DRAIN_DELAY_SECONDS`` before uvicorn's own shutdown
begins. At the end of the delay the stop notice for the parse route is set (``app.services.parsing.drain``) and uvicorn
stops accepting and finishes what is in flight, bounded by ``PARSING_DRAIN_INFLIGHT_SECONDS``. The notice's answer window
(``PARSING_DRAIN_ANSWER_SECONDS``) runs inside that bound, and the shutdown's join of cut parses after it
(``UNWIND_JOIN_SECONDS``); the chart checks that delay, bound and join fit the grace period.

Contract of :class:`ShutdownGate`: ``draining`` is False until the first stop signal and True from then on, and it
is set before the stop is issued. A delay of 0 (the default) issues the stop at once, as before. uvicorn stays the
only owner of the shutdown: :func:`install_shutdown_gate` wraps the handlers it installed and calls them.
A second signal during the delay passes straight through, so an operator can still force a stop.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

DELAY_ENV = "PARSING_DRAIN_DELAY_SECONDS"
INFLIGHT_ENV = "PARSING_DRAIN_INFLIGHT_SECONDS"
_WRAPPED = "_parsing_shutdown_gate_wrapped"


def _seconds_from_env(name: str) -> float | None:
    """A non-negative number of seconds from the environment; None when unset, not a number or negative."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; ignored", name, raw)
        return None
    if not (math.isfinite(value) and value >= 0):
        logger.warning("%s=%r is not a finite non-negative number; ignored", name, raw)
        return None
    return value


def drain_delay_seconds() -> float:
    """How long the service keeps serving after it is told to stop (``PARSING_DRAIN_DELAY_SECONDS``, default 0)."""
    return _seconds_from_env(DELAY_ENV) or 0.0


def inflight_drain_seconds() -> float | None:
    """How long uvicorn waits for in-flight requests once it stops accepting (``PARSING_DRAIN_INFLIGHT_SECONDS``);
    None (unset) waits for them without a bound, as before."""
    return _seconds_from_env(INFLIGHT_ENV)


class ShutdownGate:
    """Whether this process has been told to stop. Set before the stop is issued, never cleared (tests may ``reset``)."""

    def __init__(self) -> None:
        self._draining = False

    @property
    def draining(self) -> bool:
        return self._draining

    def mark_draining(self) -> None:
        self._draining = True

    def reset(self) -> None:
        self._draining = False


_gate = ShutdownGate()


def get_shutdown_gate() -> ShutdownGate:
    return _gate


def install_shutdown_gate(
    gate: ShutdownGate | None = None,
    delay_seconds: float | None = None,
    on_stop: Callable[[], None] | None = None,
) -> ShutdownGate:
    """Wrap the SIGTERM and SIGINT handlers in place; this is the one installer, and it fixes the order of a stop.

    1. The first signal marks *gate* draining (readiness 503). The service keeps serving as usual.
    2. After the delay (at once when it is 0) *on_stop* runs on the event loop (the parse route's stop notice), then the
       original handler: uvicorn stops accepting and finishes what is in flight.

    One stop is shared by both signals: a second signal of either kind stops at once and drops the stop still waiting,
    so uvicorn sees it exactly once from the delayed path. A second SIGINT (Ctrl-C) while the stop is still waiting begins it and escalates as uvicorn does (force quit).
    Call it from the app's startup, once uvicorn has installed its own handlers. A signal with no Python handler, or a
    thread that cannot set one, is left alone.
    """
    gate = gate or get_shutdown_gate()
    loop = asyncio.get_running_loop()
    state = {"stopped": False}  # set synchronously by the first stop that runs; a pending delayed stop then does nothing

    def stop(original: Any, received: int, frame: Any) -> None:  # noqa: ANN401
        """Runs on the event loop."""
        if on_stop is not None:
            on_stop()
        original(received, frame)

    for signum in (signal.SIGTERM, signal.SIGINT):
        original = signal.getsignal(signum)
        if not callable(original) or getattr(original, _WRAPPED, False):
            continue

        def wrapper(received: int, frame: Any, _original: Any = original) -> None:  # noqa: ANN401
            delay = drain_delay_seconds() if delay_seconds is None else delay_seconds
            first = not gate.draining
            gate.mark_draining()
            if not first or delay <= 0:
                already_stopped = state["stopped"]
                state["stopped"] = True
                if on_stop is not None:
                    loop.call_soon_threadsafe(on_stop)
                _original(received, frame)
                if received == signal.SIGINT and not first and not already_stopped:
                    # A second Ctrl-C while the stop is still waiting: begin it, then escalate as uvicorn does, so the
                    # operator can still force a quit.
                    _original(received, frame)
                return
            logger.info("Stop requested: not ready for new work, stopping in %.1f s", delay)

            def when_due() -> None:
                if not state["stopped"]:
                    state["stopped"] = True
                    stop(_original, received, frame)

            loop.call_soon_threadsafe(lambda: loop.call_later(delay, when_due))

        setattr(wrapper, _WRAPPED, True)
        try:
            signal.signal(signum, wrapper)
        except ValueError:
            logger.warning("The shutdown gate could not be installed for %s: not the main thread", signum.name)
    return gate
