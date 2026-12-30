"""Scenario 3: another org. Its people find nothing, and neither side's credential opens the other's source."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from client import PushClient, Refused

if TYPE_CHECKING:
    from world import Install, World


def test_people_of_another_org_get_nothing(world: World, install: Install) -> None:
    note, file = world.crm.entry("note", "Plan", only=("dana",)), world.crm.entry("file", "Contract", only=("dana",))
    world.push.entries(note, file)
    world.answers.compare(deep=True)
    for name, person in install.second.people.items():
        world.answers.people[f"other {name}"] = person
        for entry in (note, file):
            world.answers.finds_nothing(f"other {name}", entry, _every_way())
        world.answers.no_hidden_names(f"other {name}")


def test_an_address_of_the_other_org_gives_no_way_in(world: World, install: Install) -> None:
    """A grant for somebody who has an account, but in the other org: they still get nothing."""
    note = world.crm.entry("note", "Plan", only=("dana",))
    theirs = install.second.people["dana"]
    item = world.push.item(note, world.push.content(note))
    item["access"]["grants"].append({"type": "user", "email": theirs.email})
    result = world.source.client.push("/items", "items", [item])[0]
    assert "error" not in result
    world.answers.learn("dana", note)
    world.answers.people["other dana"] = theirs
    world.answers.finds_nothing("other dana", note, _every_way())


def test_a_credential_opens_its_own_source_only(world: World, install: Install) -> None:
    """The same words for a source of another org, a source of the same org, and one that never existed."""
    same_org = world.org.new_source("neighbour")
    other_org = install.second.new_source("theirs")
    try:
        ours, answers = world.source.client, []
        for source_id in (other_org.id, same_org.id, "conn-never-existed"):
            for call in (("GET", "", None), ("POST", "/items", {"items": []}), ("POST", "/status", {"items": ["x"]})):
                stranger = PushClient(install.second.address if source_id == other_org.id else ours.address, source_id,
                                      ours.client_id, ours._secret)
                with pytest.raises(Refused) as refused:
                    stranger.call(*call)
                answers.append((call[1], refused.value.status, refused.value.reason))
        if install.second.address == world.org.address:
            assert {a[1:] for a in answers} == {(404, "not_found")}
        else:  # another install does not know the credential at all
            assert {a[1:] for a in answers[3:]} == {(404, "not_found")}
            assert {a[1] for a in answers[:3]} == {401}
    finally:
        install.second.clean_up()


def _every_way() -> dict:
    from answers import DEEP, QUICK
    return {**QUICK, **DEEP}
