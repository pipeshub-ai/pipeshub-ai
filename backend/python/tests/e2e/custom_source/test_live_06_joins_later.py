"""Scenario 6: a push for an address without an account. Nothing before that person joins, the item after."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from source_app.crm import Account

if TYPE_CHECKING:
    from world import World


def test_somebody_who_joins_later_gets_what_was_shared_with_them(world: World) -> None:
    name = f"priya{secrets.token_hex(3)}"  # new in every run: an address that joined once cannot join again
    world.crm.accounts[name] = Account(name, world.org.email(name))
    acme = world.crm.folder("Acme", only=(name, "omar"))
    direct, through_folder = world.crm.entry("note", "Welcome", only=(name, "dana")), world.crm.entry("file", "Handbook", acme)
    taken_away = world.crm.entry("note", "Offer", only=(name, "dana"))
    world.push.folders(acme)
    results = world.push.entries(direct, through_folder, taken_away)
    assert [w["code"] for w in results[0].get("warnings", ())] == ["email_pending"]
    world.answers.compare()  # for the others nothing waits
    world.crm.share(taken_away, only=("dana",))
    world.push.sharing(taken_away)

    world.answers.people[name] = world.org.invite(name)
    try:
        world.answers.compare(direct, through_folder, taken_away, deep=True)
    finally:
        world.org.people.pop(name)
