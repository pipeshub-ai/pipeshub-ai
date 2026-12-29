"""The kernel's request observer sees each model request as it is sent, on both paths, again for a request rebuilt
after a too-large refusal, and an observer that raises never fails the run."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.harness_core.context.kernel_support import answered, compiler, looked_up
from tests.unit.harness_core.context.test_request_too_large import Window, _size
from tests.unit.harness_core.durable.support import scripted
from tests.unit.harness_core.durable.test_slash2_c2_compact import Summaries, _world

if TYPE_CHECKING:
    from harness_core.kernel.durable.ports import ModelCall

PATHS = pytest.mark.parametrize("compiled", [True, False], ids=["compiler_on", "compiler_off"])


async def _no_wait(seconds: float) -> None:
    del seconds


def _context(compiled: bool) -> dict[str, Any]:
    if compiled:
        return {"context": compiler(strategy=Summaries())}
    return {"compactor": compiler(strategy=Summaries()), "auto_compact": True}


@PATHS
async def test_the_observer_sees_every_request_sent_and_the_one_rebuilt_after_a_too_large_refusal(
    compiled: bool,
) -> None:
    world = _world()
    world.admit(text="what is the travel cap", max_turns=12)
    _, port = scripted(*(looked_up(300, f"q{i}") for i in range(6)), answered())
    window = Window(port, limit=14_000)
    seen: list[ModelCall] = []
    kernel = world.kernel(window, request_observer=seen.append, sleep=_no_wait, **_context(compiled))  # type: ignore[arg-type]
    assert (await world.run(kernel)).status == "completed"
    assert window.refused >= 1
    assert len(seen) == len(window.sent) + window.refused, "each request once: the refused ones and their rebuilds"
    sent = [c for c in seen if _size(c) <= window.limit]
    assert len(sent) == len(window.sent) and all(a is b for a, b in zip(sent, window.sent, strict=True))


@PATHS
async def test_an_observer_that_raises_does_not_fail_the_run(
    compiled: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(call: ModelCall) -> None:
        raise RuntimeError("observer bug")

    world = _world()
    world.admit(text="what is the travel cap", max_turns=4)
    _, port = scripted(answered())
    kernel = world.kernel(port, request_observer=broken, **_context(compiled))
    with caplog.at_level(logging.WARNING):
        assert (await world.run(kernel)).status == "completed"
    line = logged_line(caplog.records, logging.WARNING, "model.request_observer_failed")
    assert line.harness["errorType"] == "RuntimeError"
    assert_text_free(caplog.records, "observer bug")
