"""Scenario 10: groups and org-wide access are not supported. Sent anyway, they are refused clearly and save nothing."""

from __future__ import annotations

from typing import TYPE_CHECKING

import client
import pytest
from client import Refused

if TYPE_CHECKING:
    from world import World


def test_the_install_says_what_it_cannot_do(world: World) -> None:
    about = world.source.client.about()
    can = about["capabilities"]
    assert (can["groups"], can["orgGrants"], can["fullSync"], can["listFiles"]) == (False,) * 4
    may = about["limits"]  # the client fills its requests by these
    assert may["itemsPerRequest"] >= client.ENTRIES_PER_REQUEST
    assert may["grantsPerRequest"] >= client.GRANTS_PER_REQUEST
    assert may["requestBytes"] > client.BYTES_PER_REQUEST
    assert may["urgentRequestBytes"] > client.BYTES_PER_URGENT_REQUEST


def test_a_group_is_refused(world: World) -> None:
    group = {"id": "team-sales", "name": "Sales", "version": world.crm.now(), "members": [world.org.people["omar"].email]}
    result = world.source.client.push("/groups", "groups", [group])[0]
    assert (result["error"]["code"], result["error"]["retryable"]) == ("groups_not_supported", False)


@pytest.mark.parametrize(("grant", "code"), [({"type": "group", "id": "team-sales"}, "groups_not_supported"),
                                             ({"type": "org"}, "org_grants_not_supported")])
def test_an_item_shared_that_way_is_refused_and_nobody_reads_it(grant: dict[str, str], code: str, world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    item = world.push.item(note, world.push.content(note))
    item["access"]["grants"].append(grant)
    result = world.source.client.push("/items", "items", [item])[0]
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
