"""Scenario 10: groups, and org-wide access.

An installation says in its capabilities whether it takes groups. Where it does not, a group is refused clearly and nothing
is saved. Where it does, a group's members read what is shared with it, and nobody else. Org-wide access is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import client
import pytest
from client import Refused
from test_live_15_two_orgs import nothing_crosses
from world import make_world

if TYPE_CHECKING:
    from source_app.crm import Entry
    from world import Install, World

TEAM = "team-sales"


def takes_groups(world: World) -> bool:
    """A missing or odd answer is a failure: it must not decide which half of a scenario runs."""
    can = world.source.client.about()["capabilities"]
    assert type(can.get("groups")) is bool, f"the install does not say whether it takes groups: {can}"
    return can["groups"]


def members(world: World, *names: str) -> dict:
    """Sends the whole member list of the group."""
    emails = [world.org.people[n].email for n in names]
    group = {"id": TEAM, "name": "Sales", "version": world.crm.now(), "members": emails}
    return world.source.client.push("/groups", "groups", [group])[0]


def refuses(world: World) -> None:
    error = members(world, "bob")["error"]
    assert (error["code"], error["retryable"]) == ("groups_not_supported", False)
    assert world.source.client.status([TEAM], "groups")[0]["state"] == "unknown", "it was stored anyway"


def team_note(world: World, *names: str) -> Entry:
    """A note shared with the group alone. The CRM lists who is in it, so the answers are compared as for people."""
    note = world.crm.entry("note", "Plan", only=names)
    world.push.shared_with(note, [{"type": "group", "id": TEAM}])
    return note


def test_the_install_says_what_it_cannot_do(world: World) -> None:
    about = world.source.client.about()
    can = about["capabilities"]
    takes_groups(world)
    assert (can["orgGrants"], can["fullSync"], can["listFiles"]) == (False,) * 3
    may = about["limits"]  # the client fills its requests by these
    assert may["itemsPerRequest"] >= client.ENTRIES_PER_REQUEST
    assert may["grantsPerRequest"] >= client.GRANTS_PER_REQUEST
    assert may["requestBytes"] > client.BYTES_PER_REQUEST
    assert may["urgentRequestBytes"] > client.BYTES_PER_URGENT_REQUEST


def test_a_group_counts_for_its_members_or_is_refused(world: World) -> None:
    if not takes_groups(world):
        refuses(world)
        return
    assert "error" not in (result := members(world, "omar", "bob")), result
    note = team_note(world, "omar", "bob")
    world.answers.compare(note, deep=True)
    assert note.title in world.org.people["omar"].browse().text, "a member does not see it in the list"
    world.crm.share(note, only=("bob",))
    assert "error" not in (result := members(world, "bob")), result  # omar is taken out
    world.answers.compare(note, deep=True)


def test_the_same_group_id_in_another_org_gives_nothing(world: World, install: Install) -> None:
    other = make_world(install, install.second.new_source("the same group"))
    try:
        refusing = [side for side in (world, other) if not takes_groups(side)]  # the two may be separate installations
        for side in refusing:
            refuses(side)
        if refusing:
            return
        for side, name in ((world, "omar"), (other, "bob")):
            assert "error" not in (result := members(side, name)), result
        for side, name in ((world, "omar"), (other, "bob")):
            side.answers.compare(team_note(side, name), deep=True)
        nothing_crosses(world, other)
        nothing_crosses(other, world)
    finally:
        install.second.clean_up()


@pytest.mark.parametrize(("grant", "code"), [({"type": "group", "id": "never-sent"}, "groups_not_supported"),
                                             ({"type": "org"}, "org_grants_not_supported")])
def test_an_item_shared_that_way_is_refused_and_nobody_reads_it(grant: dict[str, str], code: str, world: World) -> None:
    """Where groups are taken, a group that was never sent is saved with a warning and lets nobody read."""
    note = world.crm.entry("note", "Plan", only=("dana",))
    item = world.push.item(note, world.push.content(note))
    item["access"]["grants"].append(grant)
    result = world.source.client.push("/items", "items", [item])[0]
    if grant["type"] == "group" and takes_groups(world):
        assert "error" not in result, result
        assert {"code": "group_not_defined", "ref": grant["id"]} in result.get("warnings", ()), result
        world.push.records[note.id] = result["recordId"]
    else:
        assert (result["error"]["code"], result["error"]["retryable"]) == (code, False)
        assert world.source.client.status([note.id])[0]["state"] == "unknown", "it was stored anyway"
        world.crm.delete(note)
    world.answers.compare(deep=True)


def test_an_update_shared_that_way_leaves_the_stored_access_alone(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    access = {"version": world.crm.now(), "inheritFrom": "none", "grants": [{"type": "org"}]}
    result = world.source.client.push("/items/access", "items", [{"id": note.id, "access": access}])[0]
    assert result["error"]["code"] == "org_grants_not_supported"
    world.answers.compare(deep=True)


@pytest.mark.parametrize("word", ["team", "domain", "anyone", "role", "deny"])
def test_words_kept_for_later_are_refused_by_name(word: str, world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    item = world.push.item(note, world.push.content(note))
    item["access"]["grants"] = [{"type": word, "id": "everybody"}]
    result = world.source.client.push("/items", "items", [item])[0]
    assert result["error"]["code"] == "invalid_entry"
    assert "access.grants.0" in str(result["error"]["fieldErrors"])


def test_a_full_sync_is_refused(world: World) -> None:
    with pytest.raises(Refused) as refused:
        world.source.client.call("POST", "/sessions", {"syncId": "nightly"})
    assert (refused.value.status, refused.value.reason) == (404, "not_offered")
