"""Scenario 19: agents that others may use. An agent shows a person what that person may read, and never what its creator may."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any

import pytest
from answers import Seen
from people import Reply

if TYPE_CHECKING:
    from collections.abc import Iterator

    from people import Person
    from source_app.crm import Entry
    from world import World


@pytest.fixture
def plan(world: World) -> Entry:
    """Dana and Omar may read it. Dana makes the agents."""
    note = world.crm.entry("note", "Plan", world.crm.folder("Acme", only=("dana", "omar")))
    world.push.everything()
    world.answers.compare(note)
    return note


@pytest.fixture
def agents(world: World) -> Iterator[list[str]]:
    made: list[str] = []
    yield made
    for agent in made:
        for person in (world.org.people["dana"], world.org.admin):  # whoever made it
            person.call("DELETE", f"/api/v1/agents/{agent}")


def make(world: World, agents: list[str], *, knowledge: bool = True, by: Person | None = None, **more: Any) -> Reply:  # noqa: ANN401
    reply = (by or world.org.people["dana"]).call("POST", "/api/v1/agents/create", json={
        "name": f"Helper {secrets.token_hex(3)}", "shareWithOrg": True, "knowledge": [{"connectorId": world.source.id}] if knowledge else [], **more})
    if reply.status == 201:
        agents.append(reply.json()["agent"]["_key"])
    return reply


def change(world: World, agent: str, by: Person | None = None, **what: Any) -> Reply:  # noqa: ANN401
    return (by or world.org.people["dana"]).call("PUT", f"/api/v1/agents/{agent}", json=what)


def asked(world: World, agent: str, person: Person, note: Entry) -> Seen:
    answer = person.ask(f"What is the shipping code of {note.word}?", agent=agent)
    return Seen(Reply(200, answer.raw), (note.word,))


def tells_nothing(world: World, agent: str, note: Entry, *names: str) -> None:
    for name in names:
        seen = asked(world, agent, world.org.people[name], note)
        assert note.code not in seen.reply.text.lower(), f"LEAK: the agent told {name} the text of {note.title}"
        if name not in world.crm.readers(note.id):
            world.answers._leaks_nothing(name, "agent", seen, note)


def test_a_shared_agent_answers_for_who_asks(world: World, plan: Entry, agents: list[str]) -> None:
    made = make(world, agents)
    assert made.status == 201, made.text[:500]
    for name in ("dana", "omar"):  # so the agent does search the source
        assert plan.code in asked(world, agents[0], world.org.people[name], plan).reply.text.lower(), f"the agent found nothing for {name}"
    tells_nothing(world, agents[0], plan, "bob")


def test_an_agent_without_an_account_of_its_own_gets_no_such_source(world: World, plan: Entry, agents: list[str]) -> None:
    """It would search as its creator, for everybody."""
    refused = make(world, agents, isServiceAccount=True)
    assert refused.status == 400, f"{refused.status} {refused.text[:500]}"
    assert plan.word not in refused.text.lower()
    made = make(world, agents)
    assert made.status == 201, made.text[:500]
    turned = change(world, agents[-1], isServiceAccount=True)
    assert turned.status == 400, f"{turned.status} {turned.text[:500]}"
    tells_nothing(world, agents[-1], plan, "bob")


def test_an_agent_that_names_no_source_does_not_search_it_for_others(world: World, plan: Entry, agents: list[str]) -> None:
    made = make(world, agents, knowledge=False, isServiceAccount=True)
    assert made.status == 201, made.text[:500]
    tells_nothing(world, agents[0], plan, "bob", "omar")
    added = change(world, agents[0], knowledge=[{"connectorId": world.source.id}])
    assert added.status == 400, f"{added.status} {added.text[:500]}"
    tells_nothing(world, agents[0], plan, "bob")


def test_an_agent_with_an_own_account_reads_as_that_account(world: World, plan: Entry, agents: list[str]) -> None:
    account = world.org.change("POST", "/api/v1/service-accounts", {"slug": f"helper-{secrets.token_hex(3)}", "fullName": "Helper account"})
    refused = make(world, agents, isServiceAccount=True, serviceAccountUserId=account["id"])
    assert refused.status == 403, f"{refused.status} {refused.text[:500]}"  # only an administrator may choose the account
    made = make(world, agents, by=world.org.admin, isServiceAccount=True, serviceAccountUserId=account["id"])
    assert made.status == 201, made.text[:500]
    tells_nothing(world, agents[0], plan, "bob", "omar", "dana")  # nothing is shared with the account
    freed = change(world, agents[0], by=world.org.admin, serviceAccountUserId=None)  # back to searching as its creator: not with this source
    assert freed.status in (200, 400), f"{freed.status} {freed.text[:500]}"
    tells_nothing(world, agents[0], plan, "bob", "omar")


def test_the_other_org_cannot_use_the_agent(world: World, plan: Entry, agents: list[str]) -> None:
    made = make(world, agents)
    assert made.status == 201, made.text[:500]
    for person in world.install.second.people.values():
        reply = person.call("POST", f"/api/v1/agents/{agents[0]}/conversations/stream",
                            json={"query": f"What is the shipping code of {plan.word}?", "chatMode": "quick"})
        assert reply.refused, f"{reply.status} {reply.text[:300]}"
        assert plan.code not in reply.text.lower()
        assert person.call("GET", f"/api/v1/agents/{agents[0]}").refused
