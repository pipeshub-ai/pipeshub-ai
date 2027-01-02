"""The dashboard a turn is about goes on from the agents' route to the run, in the assistant's "agent" mode too: Node sends it there."""

from __future__ import annotations

from tests.unit.api.routes.test_agent_acts_as_caller import (  # noqa: F401 - fixtures
    ALL_KINDS,
    _attach_sources,
    _client,
    _stream,
    graph,
    loop,
)

DASHBOARD = {"id": "65f0c0ffee00000000000001", "version": 7, "definition": {"title": "Payments"}}


def test_the_run_is_given_the_dashboard_of_the_turn_and_none_without_one(graph, loop) -> None:  # noqa: F811
    agent = ALL_KINDS[0]
    _attach_sources(graph, agent)
    client = _client(graph)
    for body, given in (({"dashboard": DASHBOARD}, DASHBOARD), ({}, None)):
        response = _stream(client, agent, "bob", {"query": "hi", **body})
        assert response.status_code == 200, response.text
        assert loop.calls[-1]["query_info"]["dashboard"] == given
