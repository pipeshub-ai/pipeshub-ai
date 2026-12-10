"""``isolated_embed_rate_state`` hands a test its own limiter state and puts everything back at teardown.

The consumers of the fixture never look at the state after it finishes, so a teardown that stopped restoring something would
pass every one of them. This test drives the fixture by hand: change what it tracks, finish it, check the originals."""

from __future__ import annotations

import asyncio

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import fleet_breaker as fb
from app.services.llm_gateway import rate_bucket as rb
from tests.support.embed_rate_state import isolated_embed_rate_state


async def test_everything_the_fixture_tracks_is_back_after_teardown() -> None:
    fixture = isolated_embed_rate_state.__wrapped__  # the generator behind the pytest fixture
    registry, refreshers, generations = rb._REGISTRY, er._REFRESHERS, er._GENERATIONS
    secret, bound, gate, home = fb._install_secret, fb._install_secret_bound, rb._debit_gate, rb._home
    metrics = dict(rb.METRICS)
    with pytest.MonkeyPatch.context() as monkeypatch:
        state = fixture(monkeypatch)
        await anext(state)
        # inside the test: its own registry and tables, and whatever the test then changes
        assert rb._REGISTRY is not registry
        assert er._REFRESHERS is not refreshers
        assert er._GENERATIONS is not generations
        fb.bind_install_secret("a-secret-this-test-binds")
        rb.set_debit_gate(lambda: "no_store")
        rb.set_home_loop(asyncio.get_running_loop())
        rb.METRICS["embed_rate_state_fixture_probe"] += 1
        er._ensure_periodic(rb._REGISTRY)
        assert er._periodic is not None and not er._periodic.done()
        with pytest.raises(StopAsyncIteration):
            await anext(state)  # the code after the yield
        monkeypatch.undo()
    assert (rb._REGISTRY, er._REFRESHERS, er._GENERATIONS) == (registry, refreshers, generations)
    assert (fb._install_secret, fb._install_secret_bound, rb._debit_gate, rb._home) == (secret, bound, gate, home)
    assert dict(rb.METRICS) == metrics
    assert er._periodic is None or er._periodic.done()  # the periodic refresh the test started is stopped
