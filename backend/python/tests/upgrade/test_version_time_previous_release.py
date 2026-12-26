"""Version times across the previous release, on Neo4j and ArangoDB: one phase a run (tests/support/version_time_upgrade.py).

Run only by .github/workflows/version-time-upgrade.yml, which runs phase A and C on this build and B on the previous
release's checkout with this file copied in. Without a phase it skips; the workflow fails on a skip.
"""

from __future__ import annotations

import pytest

from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import version_time_upgrade as up

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(up.logger, monkeypatch)
        else:
            provider = await connect_arango(up.logger, "version_time_upgrade")
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    if (disconnect := getattr(provider, "disconnect", None)) is not None:
        await disconnect()


async def test_version_times_across_the_previous_release(graph: object, request: pytest.FixtureRequest) -> None:
    tag = request.node.callspec.id
    step = up.phase()
    if step == "A":
        await up.phase_a(graph, tag)
    elif step == "B":
        await up.phase_b(graph, tag)
    else:
        await up.phase_c(graph, tag)
