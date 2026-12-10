"""The embedding rate limiter keeps process-wide state: the limits registry, the refreshers and their generations, the periodic
refresh task, the install secret (and whether one was bound), the debit gate and the home loop.

``isolated_embed_rate_state`` gives a test its own copy of all of it and puts every value back afterwards, so a test that applies
limits, binds a secret or starts the periodic refresh leaves nothing for the next test on the same worker. Import it where a test
changes any of this: ``from tests.support.embed_rate_state import isolated_embed_rate_state  # noqa: F401 - fixture``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import fleet_breaker as fb
from app.services.llm_gateway import rate_bucket as rb

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def isolated_embed_rate_state(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(rb, "_REGISTRY", rb.LimitsRegistry())
    monkeypatch.setattr(rb, "_debit_gate", None)
    monkeypatch.setattr(rb, "_home", rb._home)  # ``set_home_loop`` writes it
    monkeypatch.setattr(er, "_REFRESHERS", {})
    monkeypatch.setattr(er, "_GENERATIONS", {})
    monkeypatch.setattr(fb, "_install_secret", fb._install_secret)
    monkeypatch.setattr(fb, "_install_secret_bound", fb._install_secret_bound)  # ``bind_install_secret`` sets both
    metrics = dict(rb.METRICS)  # a test may clear or count in it; modules hold the object itself, so it is restored in place
    yield
    rb.METRICS.clear()
    rb.METRICS.update(metrics)
    await er.stop_periodic_limits_refresh()
