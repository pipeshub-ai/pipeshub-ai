"""Scenario 9: credential revoked, source paused, source removed.

What a client can check of "nothing is left" is that nobody finds, opens or downloads anything. Storage and database
are checked by whoever runs the install.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from client import Refused
from people import NOT_FOUND
from source_app.export import NotSaved

if TYPE_CHECKING:
    from world import World


def test_a_revoked_credential_stops_at_once(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.org.change("DELETE", f"/api/v1/connectors/{world.source.id}/ingest-admin/credentials/{world.source.client_id}")
    world.crm.rewrite(note)
    with pytest.raises(Refused) as refused:  # the token it holds is not an hour old
        world.push.entries(note)
    assert refused.value.status == 401
    fresh = world.org.credential(world.source.id).client
    fresh._sleep = world.source.client._sleep
    world.push.client = fresh
    world.push.entries(note)
    world.answers.compare()


def test_a_new_credential_replaces_the_old_one(world: World) -> None:
    old = world.source.client
    old.about()
    new = world.org.credential(world.source.id).client
    with pytest.raises(Refused) as refused:
        old.about()
    assert (refused.value.status, refused.value.reason) in ((401, "not_authenticated"), (401, None))  # None: the token call itself
    assert new.about()["state"] == "active"


def test_a_persons_own_token_does_not_push(world: World) -> None:
    client = world.source.client
    for person in (world.org.people["dana"], world.org.admin):
        client._auth = {"Authorization": f"Bearer {person.api_token}"}
        with pytest.raises(Refused) as refused:
            client.about()
        assert (refused.value.status, refused.value.reason) == (403, "wrong_credential")


def test_a_paused_source_takes_only_removals_and_stays_readable(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.compare()
    world.org.pause(world.source)
    more = world.crm.entry("note", "Later", only=("dana",))
    with pytest.raises(NotSaved) as refused:
        world.push.entries(more)
    assert "source_paused" in str(refused.value)
    world.answers.compare(note, deep=True)
    world.crm.delete(note)
    world.push.deleted(note)
    world.answers.compare(note, deep=True)
    world.org.pause(world.source, paused=False)
    world.push.entries(more)
    world.answers.compare()


def test_after_removal_nothing_is_left(world: World) -> None:
    acme = world.crm.folder("Acme", only=("dana",))
    note, file = world.crm.entry("note", "Plan", acme), world.crm.entry("file", "Contract", acme)
    world.push.everything()
    world.answers.compare(deep=True)
    world.org.remove(world.source)
    acme.sharing.open_to.clear()  # the CRM still has it all, but nobody may find it at PipesHub any more
    world.answers.compare(note, file, deep=True)
    for person in (world.org.people["dana"], world.org.admin):
        for record in world.answers.records.values():
            assert person.record(record).status in NOT_FOUND
            assert person.download(record).status in NOT_FOUND
    with pytest.raises(Refused) as refused:
        world.source.client.about()
    assert refused.value.status in (401, 404)


def test_the_push_credential_opens_nothing_else(world: World) -> None:
    """A stolen one reads no content, and makes no credentials."""
    import requests
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    record = world.answers.learn("dana", note)
    client = world.source.client
    client.sign_in()
    for method, path in (("GET", f"/api/v1/knowledgeBase/record/{record}"), ("GET", f"/api/v1/knowledgeBase/stream/record/{record}"),
                         ("POST", "/api/v1/search"), ("GET", "/api/v1/org"), ("GET", "/api/v1/connectors/navigate"),
                         ("POST", f"/api/v1/connectors/{world.source.id}/ingest-admin/credentials"),
                         ("DELETE", f"/api/v1/connectors/{world.source.id}")):
        answer = requests.request(method, client.address + path, headers=client._auth, json={"query": note.title}, timeout=60)
        assert answer.status_code in (401, 403, 404), f"{method} {path}: {answer.status_code}"
        assert note.word not in answer.text.lower()
