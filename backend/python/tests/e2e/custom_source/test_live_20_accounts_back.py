"""Scenario 20: an account is removed or switched off, and comes back. The address may be somebody else's by now, so it
gets nothing from a custom source until an admin confirms it, and then only what the source sends again."""

from __future__ import annotations

import secrets
import time
from typing import TYPE_CHECKING

import pytest
from answers import DEEP, QUICK
from people import claims
from source_app.crm import Account

if TYPE_CHECKING:
    from collections.abc import Iterator

    from people import Person
    from world import World

EVERY_WAY = {**QUICK, **DEEP}


@pytest.fixture
def mia(world: World) -> Iterator[str]:
    name = f"mia{secrets.token_hex(3)}"  # new in every run: her address must never have been used before
    world.crm.accounts[name] = Account(name, world.org.email(name))
    world.answers.people[name] = world.org.invite(name)
    yield name
    world.org.people.pop(name, None)


def goes_and_comes_back(world: World, name: str, how: str) -> Iterator[Person]:
    """First the person as they are once shut out, then the account that came back."""
    person, admin = world.org.people[name], world.org
    place = f"/api/v1/users/{claims(person._session or '')['userId']}"
    if how == "removed":
        admin.change("DELETE", place)
        gone = time.time()
        yield person
        # A link's issue time is in whole seconds, and a link from the second of the removal is refused as an older one.
        time.sleep(max(0, gone + 1.1 - time.time()))
        yield world.org.invite(name)
    else:
        admin.change("PUT", f"{place}/deactivate")
        yield person
        admin.change("PUT", f"{place}/reactivate")
        person._session = person._api_token = person._mcp_session = None
        yield person


@pytest.mark.parametrize("how", ["removed", "switched off"])
def test_nothing_until_an_admin_confirms_and_the_source_sends_again(world: World, mia: str, how: str) -> None:
    crm, answers, org = world.crm, world.answers, world.org
    acme = crm.folder("Acme", only=(mia, "omar"))
    before = [crm.entry("note", "Welcome", only=(mia, "dana")), crm.entry("note", "Handbook", acme)]
    world.push.everything()
    for note in before:
        answers.finds(mia, note, EVERY_WAY)

    steps = goes_and_comes_back(world, mia, how)
    shut_out, admin_path = next(steps), f"/api/v1/connectors/{world.source.id}/ingest-admin/held-emails"
    for note in before:
        said = shut_out._send("POST", "/api/v1/search", json={"query": note.title}, headers={"Authorization": f"Bearer {shut_out._session}"})
        assert said.status_code in (401, 403, 404), f"{how}, and still answered: {said.status_code}"
    answers.compare(*before, people=("dana", "omar", "bob"))  # nothing changed for the others

    answers.people[mia] = next(steps)
    later = crm.entry("note", "Written since", only=(mia, "dana"))
    for note in before:
        answers.finds_nothing(mia, note, EVERY_WAY)
    world.push.entries(later)
    world.push.everything()  # sending it all again is no confirmation
    answers.compare(later, people=("dana", "omar", "bob"))
    for note in (*before, later):
        answers.finds_nothing(mia, note, EVERY_WAY)
    answers.no_hidden_names(mia, acme, *before, later)

    waiting = org.admin.call("GET", admin_path)
    listed = {w["email"]: w for w in waiting.json().get("heldEmails", ())}
    assert org.email(mia) in listed, f"{waiting.status} {waiting.text[:500]}"
    email = {"email": org.email(mia), "seen": listed[org.email(mia)]["seen"]}
    assert org.people["dana"].call("GET", admin_path).status in (403, 404)
    for stranger in (org.people["dana"], answers.people[mia], world.install.second.admin):
        assert stranger.call("POST", f"{admin_path}/confirm", json=email).status in (403, 404)
    # Not as listed: the account may have changed since, so nothing is confirmed
    assert org.admin.call("POST", f"{admin_path}/confirm", json={"email": org.email(mia)}).status == 400
    assert org.change("POST", f"{admin_path}/confirm", {**email, "seen": email["seen"][::-1]})["result"] == "unchanged"
    for note in (*before, later):
        answers.finds_nothing(mia, note)

    assert org.change("POST", f"{admin_path}/confirm", email)["result"] == "applied"
    for note in (*before, later):  # the confirmation itself hands nothing over
        answers.finds_nothing(mia, note, EVERY_WAY)
    answers.no_hidden_names(mia, acme, *before, later)
    end, client = time.monotonic() + 120, world.source.client
    while not client.about().get("resendNeeded"):
        assert time.monotonic() < end, "the source was not asked to send anything again"
        time.sleep(answers.step)
    asked = {p["id"] for p in client.problems() if p["code"] == "resend_needed"}
    assert asked == {before[0].id, acme.id, later.id}
    world.push.everything()
    for note in (*before, later):
        answers.finds(mia, note, EVERY_WAY)
    answers.compare(*before, later, people=("dana", "omar", "bob"))
    assert not client.about().get("resendNeeded")
    assert org.change("POST", f"{admin_path}/confirm", email)["result"] == "unchanged"
