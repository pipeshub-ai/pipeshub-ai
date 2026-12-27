"""The agent route keys a run's provider prompt cache to the person asking.

For every kind of agent, through the real ``/agent/{id}/chat/stream`` and ``/chat`` routes: the run's
``cache_principal_id`` is the caller, never the agent's creator or its bound service account, which every caller of
the agent shares. A name in ``callerEmail`` changes nothing for a person's own request.
"""

from __future__ import annotations

import pytest

from tests.unit.api.routes.test_agent_acts_as_caller import (  # noqa: F401 - fixtures
    ALL_KINDS,
    _attach_sources,
    _chat,
    _client,
    _stream,
    graph,
    loop,
)

try:  # a build whose unbound service agents only their creator or an administrator may run
    from tests.unit.api.routes.test_agent_acts_as_caller import (
        callers_administer_the_org,
    )
except ImportError:  # pragma: no cover - every caller may run them

    @pytest.fixture
    def callers_administer_the_org() -> None:
        return None


@pytest.mark.usefixtures("callers_administer_the_org")
@pytest.mark.parametrize("agent", ALL_KINDS)
@pytest.mark.parametrize("send", [_stream, _chat])
def test_the_cache_principal_is_the_person_asking(graph, loop, agent, send) -> None:  # noqa: F811
    _attach_sources(graph, agent)
    client = _client(graph)
    principals = []
    for caller in ("bob", "carol"):
        response = send(client, agent, caller, {"query": "hi", "callerEmail": "cfo@acme.test"})
        assert response.status_code == 200, response.text
        principals.append(loop.calls[-1]["query_info"].get("cache_principal_id"))
    bob, carol = principals
    assert bob == "user:u-bob" and carol == "user:u-carol", principals
    # Never the identity the agent runs as (its creator alice, or its bound service account).
    assert bob not in {"user:u-alice", "user:u-svc", "sa:u-svc"}
