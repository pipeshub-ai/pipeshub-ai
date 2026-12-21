"""How a person becomes text for the agent (docs/record-query.md, "Person labels").

A member is named with their email only while the install shows emails (``HIDE_EMAIL`` is not ``true``); a
non-member is named, never given an email, whatever their node holds. With emails hidden a member's email is no match
key either, and "me" still resolves. These go through the tool and engine entry points, so each holds for every surface
that prints a person: a record query's groups, ``find_records_by_person`` and its continuation call.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.modules.retrieval.entity_permissions import EntityRecordPage
from app.modules.retrieval.record_query.evaluate import groups
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.agents.actions.knowledge_graph.test_find_records_by_person import (
    DARSHAN,
    _row,
    _state,
    listing,  # noqa: F401 - the fixture the tests below take by name
)

OUTSIDER_EMAIL = "requester@customer.example"
MEMBER_EMAIL = "ravi@x.io"


def _ticket(key: str, people: list[dict]) -> dict:
    return {
        "_key": key, "recordName": key, "recordType": "TICKET", "connectorId": "jira-1", "connectorName": "JIRA",
        "recordGroupId": "queue", "createdAt": 1, "updatedAt": 1, "ticket": {"status": "OPEN"},
        "people": people, "organizations": [], "links": [],
    }


def _assignee(node_id: str, name: str, email: str, collection: str) -> dict:
    return {"role": "ASSIGNED_TO", "id": node_id, "collection": collection, "name": name, "email": email}


def _labels(rows: list[dict]) -> list[str]:
    return [g.label for g in groups(RecordQuery.model_validate({"group_by": {"person_role": "assignee"}}), rows)]


@pytest.fixture
def emails_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIDE_EMAIL", raising=False)


@pytest.fixture
def emails_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIDE_EMAIL", "true")


@pytest.mark.usefixtures("emails_shown")
def test_group_by_person_role_never_prints_a_non_members_email() -> None:
    rows = [_ticket("a", [_assignee("p-1", "Casey Requester", OUTSIDER_EMAIL, "person")]),
            _ticket("b", [_assignee("p-1", "Casey Requester", OUTSIDER_EMAIL, "person")])]
    labels = _labels(rows)
    assert len(labels) == 1 and labels[0].startswith("Casey Requester")
    assert OUTSIDER_EMAIL not in labels[0] and "@" not in labels[0]


@pytest.mark.usefixtures("emails_hidden")
def test_a_member_email_is_not_printed_with_email_hidden() -> None:
    labels = _labels([_ticket("a", [_assignee("u-r", "Ravi", MEMBER_EMAIL, "users")])])
    assert labels == ["Ravi"]


@pytest.mark.usefixtures("emails_shown")
def test_a_member_is_named_with_their_email_while_the_install_shows_emails() -> None:
    labels = _labels([_ticket("a", [_assignee("u-r", "Ravi", MEMBER_EMAIL, "users")])])
    assert labels == [f"Ravi ({MEMBER_EMAIL})"]


@pytest.mark.usefixtures("emails_hidden")
async def test_find_records_by_person_prints_no_member_email_with_email_hidden(listing) -> None:  # noqa: F811 - the imported fixture
    listing.pages["u-d"] = EntityRecordPage(records=[_row("r1")], next_cursor="cur-2")
    ok, text = await execute_find_records_by_person(_state([DARSHAN]), "Darshan Godase")
    assert ok is True and text.startswith("Records linked to Darshan Godase ")
    # Neither the header nor the continuation call (which pinned the person by email) prints the address.
    assert DARSHAN["email"] not in text and "@" not in text
    assert 'person="Darshan Godase"' in text


@pytest.mark.usefixtures("emails_hidden")
async def test_a_members_email_is_not_a_match_key_with_email_hidden(listing) -> None:  # noqa: F811 - the imported fixture
    listing.pages["u-d"] = EntityRecordPage(records=[_row("r1")], next_cursor=None)
    state = _state([DARSHAN])

    async def find_users(org_id: str, query: str, *, limit: int = 10, match_email: bool = True) -> list[dict]:
        return [DARSHAN] if match_email or "@" not in query else []

    state["graph_provider"].find_users = AsyncMock(side_effect=find_users)
    ok, text = await execute_find_records_by_person(state, DARSHAN["email"])
    assert ok is True and text.startswith("No readable records are linked to a person matching")


@pytest.mark.usefixtures("emails_hidden")
async def test_me_still_resolves_with_email_hidden(listing) -> None:  # noqa: F811 - the imported fixture
    listing.pages["ukey"] = EntityRecordPage(records=[_row("r1")], next_cursor=None)
    ok, text = await execute_find_records_by_person(_state(), "me")
    assert ok is True and "Ticket r1" in text and "me@x.io" not in text


@pytest.mark.usefixtures("emails_hidden")
def test_find_records_tells_namesakes_apart_by_an_id_its_person_condition_takes() -> None:
    from app.agents.actions.knowledge_graph.ops import people
    from app.agents.actions.knowledge_graph.ops import record_query as find_records

    alex_a = [{"id": "u-a", "fullName": "Alex", "email": "a@x.io"}]
    alex_b = [{"id": "u-b", "fullName": "Alex", "email": "b@x.io"}]
    text = people._ambiguous("Alex", [alex_a, alex_b], again=find_records._AGAIN, ids_hint=find_records._IDS_HINT)
    assert "- Alex (id u-a)" in text and "- Alex (id u-b)" in text and find_records._IDS_HINT in text
    assert "@" not in text and find_records._AGAIN not in text
    # find_records_by_person takes no id: its list names the two alike and asks for more of the name.
    plain = people._ambiguous("Alex", [alex_a, alex_b])
    assert plain.count("- Alex\n") == 2 and people.EMAILS_NOT_SHOWN in plain
