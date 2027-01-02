"""``find_co_mentioned_entities``: entities mentioned with one entity, counted over
the records the user can read and spelled as those records spell them."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import co_mentions
from app.modules.retrieval.entity_permissions import (
    SEARCHABLE_ENTITY_TYPES,
    EntityAccessError,
    EntityRecordPage,
)
from harness_core.deadline import call_deadline
from tests.support.settle import settle
from tests.unit.agents.actions.knowledge_graph.policy_fakes import full_mode

ACME = "e-acme"


def _record(key: str, virtual: str | None = None) -> dict[str, Any]:
    return {"_key": key, "virtualRecordId": virtual or f"v-{key}", "recordName": f"doc {key}", "recordType": "FILE"}


def _mention(record: str, entity: str, kind: str, *names: str) -> dict[str, Any]:
    return {"recordId": record, "entityId": entity, "kind": kind, "extractedNames": list(names)}


# r1..r3 mention Acme and are readable. A record the user cannot read never reaches
# the mentions read, because only the listing's records are passed to it.
_ROWS = [
    _mention("r1", ACME, "organization", "Acme Corp"),
    _mention("r2", ACME, "organization", "Acme"),
    _mention("r3", ACME, "organization", "Acme Corp"),
    _mention("r1", "p-jane", "person", "Jane Doe"),
    _mention("r2", "p-jane", "person", "Jane Doe"),
    _mention("r3", "p-jane", "person", "Jane"),
    _mention("r2", "p-raj", "person", "Raj"),
    _mention("r1", "o-globex", "organization", "Globex"),
    _mention("r1", "x-mail", "email", "jane@acme.com"),
]


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(co_mentions, "load_entity_access_context", AsyncMock(return_value=MagicMock(org_id="org", time_range=None, leaves_out=False)))
    monkeypatch.setattr(co_mentions, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True))
    monkeypatch.setattr(co_mentions, "resolve_frontend_url", AsyncMock(return_value=None))
    page = AsyncMock(return_value=EntityRecordPage(records=[_record("r1"), _record("r2"), _record("r3")], next_offset=None))
    monkeypatch.setattr(co_mentions, "list_accessible_entity_records", page)
    monkeypatch.setattr(co_mentions, "record_line", lambda record, *_: f"- {record['_key']}")
    # No other type has a readable record unless a test says so.
    monkeypatch.setattr(co_mentions, "first_readable_offsets", AsyncMock(return_value={}), raising=False)
    return page


def _state(rows: list[dict[str, Any]] = _ROWS) -> dict[str, Any]:
    graph = MagicMock()
    graph.get_named_entity_mentions_from_records = AsyncMock(return_value=rows)
    graph.resolve_named_entity_redirects = AsyncMock(return_value={})
    return {"graph_provider": graph, "org_id": "org"}


async def test_entities_are_counted_over_readable_records_most_first(listing: AsyncMock) -> None:
    state = _state()
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME])
    lines = body.splitlines()
    assert ok and lines[0] == 'Entities mentioned with "Acme Corp", counted over all 3 readable records that mention it:'
    assert lines[1].startswith("- Jane Doe (person) | entity_id=p-jane | 3 records, e.g. r1, r2, r3")
    assert lines[2].startswith("- Globex (organization)") and lines[3].startswith("- Raj (person)")
    # The entity itself and contact details are not listed.
    assert "entity_id=e-acme" not in body and "jane@acme.com" not in body
    org, record_ids = state["graph_provider"].get_named_entity_mentions_from_records.await_args.args
    assert (org, record_ids) == ("org", ["r1", "r2", "r3"])


async def test_a_name_is_spelled_as_the_readable_records_spell_it_never_from_the_node(listing: AsyncMock) -> None:
    """A node may be named after a record the user cannot read; only edges of readable records spell it."""
    rows = [_mention("r1", ACME, "organization", "Acme"), _mention("r1", "p-1", "person", "Miguel")]
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(rows), entity_ids=[ACME])
    assert ok and "- Miguel (person)" in body and "Gallagher" not in body
    # An entity no readable record spells is left out.
    rows = [_mention("r1", ACME, "organization", "Acme"), _mention("r1", "p-2", "person")]
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(rows), entity_ids=[ACME])
    assert ok and "p-2" not in body and body.startswith("No other entities")


async def test_kinds_narrow_and_contact_details_need_asking_for(listing: AsyncMock) -> None:
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME], kinds=["person"])
    assert ok and "Globex" not in body and "Jane Doe" in body
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME], kinds=["email"])
    assert ok and "jane@acme.com (email)" in body and "Jane Doe" not in body


async def test_copies_of_one_document_count_once_and_ids_share_the_cap(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing.side_effect = [
        EntityRecordPage(records=[_record("r1", "v-1"), _record("r1-copy", "v-1")], next_offset=None),
        EntityRecordPage(records=[_record("r2")], next_offset=None),
    ]
    monkeypatch.setattr(co_mentions, "SEARCH_SCOPE_MAX_RECORDS", 3)
    state = _state()
    ok, _ = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME, "e-acme-2"])
    assert ok and state["graph_provider"].get_named_entity_mentions_from_records.await_args.args[1] == ["r1", "r2"]
    assert [call.kwargs["limit"] for call in listing.await_args_list] == [3, 2]


async def test_a_partial_listing_says_it_counted_a_sample(listing: AsyncMock) -> None:
    listing.return_value = EntityRecordPage(records=[_record("r1"), _record("r2"), _record("r3")], next_offset=9)
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert ok and "counted over a sample of 3 readable records (the newest)" in body.splitlines()[0]
    listing.return_value = EntityRecordPage(records=[_record("r1")], next_offset=None, capped=True)
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert ok and "a sample of 1" in body


async def test_no_readable_record_is_one_answer_whatever_the_reason(listing: AsyncMock) -> None:
    listing.return_value = EntityRecordPage(records=[], next_offset=None)
    for ids in (["unknown"], ["unreachable"]):
        state = _state()
        assert await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=ids) == (True, co_mentions.NO_RECORDS_MSG)
        state["graph_provider"].get_named_entity_mentions_from_records.assert_not_awaited()


async def test_a_failed_listing_is_a_failure_not_an_empty_answer(listing: AsyncMock) -> None:
    listing.side_effect = EntityAccessError("down")
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert (ok, body) == (False, co_mentions.LOOKUP_FAILED_MSG)


@pytest.mark.parametrize("page", [
    EntityRecordPage(records=[], next_offset=2000),
    EntityRecordPage(records=[], next_offset=None, capped=True),
])
async def test_an_id_whose_scan_ran_out_unread_reads_as_an_unknown_one(listing: AsyncMock, page) -> None:
    """"Too slow" would say the id names an entity with records the user cannot read."""
    listing.return_value = page
    assert await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME]) == (
        True, co_mentions.NO_RECORDS_MSG,
    )


async def test_a_slow_listing_with_nothing_found_reads_as_an_unknown_id(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _slow(*_: object, **__: object) -> EntityRecordPage:
        await asyncio.sleep(1)
        return EntityRecordPage(records=[], next_offset=None)

    listing.side_effect = _slow
    monkeypatch.setattr(co_mentions, "DEADLINE_SECONDS", 0.01)
    assert await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME]) == (True, co_mentions.NO_RECORDS_MSG)


async def test_a_slow_later_id_keeps_the_records_already_listed_as_a_sample(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _second_stalls(*_: object, entity_id: str, **__: object) -> EntityRecordPage:
        if entity_id == ACME:
            return EntityRecordPage(records=[_record("r1"), _record("r2"), _record("r3")], next_offset=None)
        await asyncio.sleep(5)
        return EntityRecordPage(records=[], next_offset=None)

    listing.side_effect = _second_stalls
    monkeypatch.setattr(co_mentions, "DEADLINE_SECONDS", 0.2)
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME, "e-acme-2"])
    assert ok and "a sample of 3 readable records" in body and "Jane Doe" in body


async def test_extraction_off_or_no_ids_is_refused(listing: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[" "])
    assert not ok and "entity_ids" in body
    monkeypatch.setattr(co_mentions, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=False))
    assert await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME]) == (
        False, co_mentions.NAMED_ENTITIES_DISABLED_MSG,
    )


async def test_example_records_are_remembered_for_citation(listing: AsyncMock) -> None:
    state = _state()
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME], limit=1)
    assert ok and "Example records:\n- r1\n- r2\n- r3" in body
    assert state["known_record_ids"] == {"r1", "r2", "r3"}



async def test_listed_entities_can_be_followed_up_without_a_search(listing: AsyncMock) -> None:
    from app.agents.actions.knowledge_graph.ops.entity_filters import (
        ENTITY_INDEX_CACHE_KEY,
    )

    state = _state()
    await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME])
    assert state[ENTITY_INDEX_CACHE_KEY]["p-jane"] == {"type": "named_entity", "name": "Jane Doe"}


async def test_kinds_are_checked_and_take_in_their_family(listing: AsyncMock) -> None:
    rows = [*_ROWS, _mention("r2", "c-pdx", "city", "Portland")]
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(rows), entity_ids=[ACME], kinds=["location"])
    assert ok and "Portland (city)" in body and "Jane Doe" not in body
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME], kinds=["people"])
    assert not ok and "'people' is not a named-entity kind" in body and "person" in body
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME], kinds=["person", "date"])
    assert ok and "Jane Doe" in body and "find_records_by_value" in body


async def test_a_merged_id_lists_the_node_it_moved_to(listing: AsyncMock) -> None:
    state = _state()
    state["graph_provider"].resolve_named_entity_redirects = AsyncMock(return_value={"e-old": ACME})
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=["e-old"])
    assert ok and listing.await_args.kwargs["entity_id"] == ACME and "entity_id=e-acme" not in body


async def test_the_subject_is_named_by_any_of_its_ids(listing: AsyncMock) -> None:
    rows = [_mention("r1", "e-alias", "organization", "Acme"), _mention("r1", "p-jane", "person", "Jane")]
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(rows), entity_ids=[ACME, "e-alias"])
    assert ok and body.startswith('Entities mentioned with "Acme"')


async def test_example_records_are_bounded(listing: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_record(f"r{i}") for i in range(60)]
    listing.return_value = EntityRecordPage(records=records, next_offset=None)
    rows = [_mention(f"r{i}", f"p-{i}", "person", f"Person {i:02d}") for i in range(60)]
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(rows), entity_ids=[ACME], limit=50)
    example_lines = body.split("Example records:\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert ok and len(example_lines) == 30 and body.count("| entity_id=p-") == 50



async def test_a_bare_kind_and_a_text_limit_are_read(listing: AsyncMock) -> None:
    ok, body = await co_mentions.execute_find_co_mentioned_entities(
        _state(), entity_ids=[ACME], kinds="person", limit="1",  # type: ignore[arg-type]
    )
    assert ok and body.count("| entity_id=") == 1 and "Jane Doe" in body
    ok, body = await co_mentions.execute_find_co_mentioned_entities(
        _state(), entity_ids=[ACME], limit="many",  # type: ignore[arg-type]
    )
    assert ok and "Jane Doe" in body


async def test_an_invalid_kind_error_lists_contact_kinds_too(listing: AsyncMock) -> None:
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME], kinds=["people"])
    assert not ok and "email" in body.split("Pass kinds from:")[1]


ACCOUNT = "org-vandelay"


def _typed_listing(listing: AsyncMock, readable_type: str, records: list[dict[str, Any]]) -> None:
    """Only a listing of ``readable_type`` finds ``records``; one of any other type finds nothing."""

    async def _list(*_: object, entity_type: str, **__: object) -> EntityRecordPage:
        return EntityRecordPage(records=records if entity_type == readable_type else [], next_offset=None)

    listing.side_effect = _list


def _remember(state: dict[str, Any], entity_id: str, entity_type: str, name: str) -> None:
    from app.agents.actions.knowledge_graph.ops.entity_filters import remember_entities

    remember_entities(state, [{"entityId": entity_id, "entityType": entity_type, "name": name}])


_ACCOUNT_ROWS = [
    _mention("r1", "p-jane", "person", "Jane Doe"),
    _mention("r2", "p-jane", "person", "Jane Doe"),
    _mention("r2", "ne-vandelay", "organization", "Vandelay"),
]


async def test_an_organisation_search_returned_is_listed_through_its_own_records(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6826: search_entities returns CRM organisations beside named entities, and the tool
    says to pass its ids: their records are reached through the organisation's own edges."""
    probe = AsyncMock(return_value={})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)
    _typed_listing(listing, "organization", [_record("r1"), _record("r2")])
    state = _state(_ACCOUNT_ROWS)
    _remember(state, ACCOUNT, "organization", "Vandelay Industries")

    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACCOUNT])

    assert ok and body.splitlines()[0] == (
        'Entities mentioned with "Vandelay Industries", counted over all 2 readable records '
        "that mention or are linked to it:"
    )
    assert "- Jane Doe (person) | entity_id=p-jane | 2 records" in body
    # The account's records name it too: that named entity is the subject, not a co-mention.
    assert "ne-vandelay" not in body
    assert [call.kwargs["entity_type"] for call in listing.await_args_list] == ["organization"]
    probe.assert_not_awaited()  # the type was known: nothing to resolve


async def test_a_remembered_topic_name_is_shown_only_as_a_readable_record_spells_it(listing: AsyncMock) -> None:
    _typed_listing(listing, "topic", [_record("r1"), _record("r2")])
    for spelled, heading in ((["Harbor Plan"], '"Harbor Plan"'), (["harbor"], '"harbor"'), ([], "that entity")):
        state = _state(_ACCOUNT_ROWS)
        _remember(state, "t-harbor", "topic", "Harbor Plan")
        state["graph_provider"].get_record_taxonomy_links = AsyncMock(return_value=[{
            "recordId": "r1", "entityId": "t-harbor", "collection": "topics", "name": "Harbor Plan",
            "extractedName": spelled[0] if spelled else None, "extractedNames": spelled, "canonical": True,
        }])

        ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=["t-harbor"])

        assert ok and body.startswith(f"Entities mentioned with {heading}, counted over all 2 readable records")


@pytest.mark.parametrize(("lost", "entity_type", "name"), [
    ("rg-harbor", "record_group", "Harbor collection"),
    ("u-ada", "person", "Ada Lovelace"),
])
async def test_the_remembered_name_of_an_id_without_a_readable_record_is_left_out(
    listing: AsyncMock, lost: str, entity_type: str, name: str,
) -> None:
    async def _list(*_: object, entity_id: str, **__: object) -> EntityRecordPage:
        return EntityRecordPage(records=[_record("r1")] if entity_id == ACCOUNT else [], next_offset=None)

    listing.side_effect = _list
    state = _state(_ACCOUNT_ROWS)
    _remember(state, lost, entity_type, name)
    _remember(state, ACCOUNT, "organization", "Vandelay Industries")

    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[lost, ACCOUNT])

    assert ok and body.startswith('Entities mentioned with "Vandelay Industries"')
    assert name not in body


async def test_an_id_no_search_in_the_request_returned_is_listed_as_the_type_its_readable_records_link(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP route and MCP tool answer each call with a fresh state, so the id's type is
    resolved by the access-checked probe once the named-entity listing finds nothing."""
    probe = AsyncMock(return_value={("organization", ACCOUNT): 4})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)
    _typed_listing(listing, "organization", [_record("r1"), _record("r2")])
    state = _state(_ACCOUNT_ROWS)
    # Named as a readable record links it, since this call was never shown the name.
    state["graph_provider"].get_record_organizations = AsyncMock(
        return_value=[{"id": "org-other", "name": "Globex"}, {"id": ACCOUNT, "name": "Vandelay Industries"}],
    )

    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACCOUNT])

    assert ok and body.startswith('Entities mentioned with "Vandelay Industries", counted over all 2 readable records')
    assert "Jane Doe" in body and "ne-vandelay" not in body
    assert state["graph_provider"].get_record_organizations.await_args.args == ("r1", "org")
    calls = [(c.kwargs["entity_type"], c.kwargs.get("offset")) for c in listing.await_args_list]
    assert calls == [("named_entity", 0), ("organization", 4)]
    refs = probe.await_args.args[2]
    assert {ref["id"] for ref in refs} == {ACCOUNT}
    assert {ref["type"] for ref in refs} == SEARCHABLE_ENTITY_TYPES - {"named_entity"}


async def test_an_unreachable_organisation_reads_exactly_as_an_unknown_id(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(co_mentions, "first_readable_offsets", AsyncMock(return_value={}), raising=False)
    listing.return_value = EntityRecordPage(records=[], next_offset=None)
    remembered = _state()
    _remember(remembered, ACCOUNT, "organization", "Vandelay Industries")
    for state, ids in ((_state(), [ACCOUNT]), (remembered, [ACCOUNT]), (_state(), ["unknown"])):
        assert await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=ids) == (True, co_mentions.NO_RECORDS_MSG)
        state["graph_provider"].get_named_entity_mentions_from_records.assert_not_awaited()


async def test_a_named_entity_with_readable_records_is_never_probed_for_another_type(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The common path costs what it did: one listing per id."""
    probe = AsyncMock(return_value={})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)
    ok, _ = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert ok
    probe.assert_not_awaited()
    # A named entity whose records exist but none is readable in the scan is not another type either.
    listing.return_value = EntityRecordPage(records=[], next_offset=2000)
    assert await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME]) == (True, co_mentions.NO_RECORDS_MSG)
    probe.assert_not_awaited()


async def test_ids_of_several_types_are_listed_each_through_its_own_edges(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AsyncMock(return_value={("record_group", "rg-1"): 0})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)

    async def _list(*_: object, entity_id: str, entity_type: str, **__: object) -> EntityRecordPage:
        found = {("organization", ACCOUNT): [_record("r1")], ("record_group", "rg-1"): [_record("r2")]}
        return EntityRecordPage(records=found.get((entity_type, entity_id), []), next_offset=None)

    listing.side_effect = _list
    state = _state(_ACCOUNT_ROWS)
    _remember(state, ACCOUNT, "organization", "Vandelay Industries")
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACCOUNT, "rg-1"])
    assert ok and "counted over all 2 readable records" in body
    assert {ref["id"] for ref in probe.await_args.args[2]} == {"rg-1"}


async def test_an_organisation_whose_name_cannot_be_read_is_still_listed(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        co_mentions, "first_readable_offsets", AsyncMock(return_value={("organization", ACCOUNT): 0}), raising=False,
    )
    _typed_listing(listing, "organization", [_record("r1"), _record("r2")])
    state = _state(_ACCOUNT_ROWS)
    state["graph_provider"].get_record_organizations = AsyncMock(side_effect=RuntimeError("down"))
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACCOUNT])
    assert ok and body.startswith("Entities mentioned with that entity, counted over all 2 readable records")
    assert "Jane Doe" in body


async def test_a_named_entity_subject_keeps_its_wording_and_never_looks_up_an_organisation(listing: AsyncMock) -> None:
    state = _state()
    state["graph_provider"].get_record_organizations = AsyncMock(return_value=[])
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME])
    assert ok and body.splitlines()[0].endswith("readable records that mention it:")
    state["graph_provider"].get_record_organizations.assert_not_awaited()


@pytest.mark.parametrize(("subject", "name", "kind", "same"), [
    ("Vandelay Industries", "Vandelay", "organization", True),
    ("Vandelay Industries Inc.", "vandelay industries", "organization", True),
    ("Northwind Traders", "Northwind", "organization", False),
    ("Google", "Google Cloud", "product", False),
    ("Sales EMEA", "sales emea", "topic", True),
    ("Sales EMEA", "Sales", "person", False),
])
def test_the_subjects_own_name_is_told_apart_from_other_names(subject: str, name: str, kind: str, same: bool) -> None:
    assert co_mentions._same_name(subject, name, kind) is same


async def test_the_organisation_is_named_from_a_record_that_links_it_whatever_the_order_of_ids(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first record listed may be another id's: it says nothing of the account."""
    monkeypatch.setattr(
        co_mentions, "first_readable_offsets", AsyncMock(return_value={("organization", ACCOUNT): 0}), raising=False,
    )

    async def _list(*_: object, entity_id: str, entity_type: str, **__: object) -> EntityRecordPage:
        found = {("named_entity", ACME): [_record("r1")], ("organization", ACCOUNT): [_record("r2")]}
        return EntityRecordPage(records=found.get((entity_type, entity_id), []), next_offset=None)

    listing.side_effect = _list
    state = _state(_ACCOUNT_ROWS)
    links = {"r2": [{"id": ACCOUNT, "name": "Vandelay Industries"}]}
    state["graph_provider"].get_record_organizations = AsyncMock(side_effect=lambda record, org: links.get(record, []))

    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACME, ACCOUNT])

    assert ok and "ne-vandelay" not in body
    assert state["graph_provider"].get_record_organizations.await_args.args == ("r2", "org")



_TWO_ACCOUNTS_ROWS = [
    *_ACCOUNT_ROWS,
    _mention("r1", "ne-globex", "organization", "Globex"),
    _mention("r1", "ne-initech", "organization", "Initech"),
]


async def _two_accounts(listing: AsyncMock, state: dict[str, Any]) -> str:
    async def _list(*_: object, entity_id: str, entity_type: str, **__: object) -> EntityRecordPage:
        found = {("organization", ACCOUNT): [_record("r2")], ("organization", "org-globex"): [_record("r1")]}
        return EntityRecordPage(records=found.get((entity_type, entity_id), []), next_offset=None)

    listing.side_effect = _list
    ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[ACCOUNT, "org-globex"])
    assert ok
    return body


async def test_every_linked_subject_is_left_out_of_its_own_co_mentions(listing: AsyncMock) -> None:
    """One entity can have several ids (the same account in two CRMs): each id's own named
    entity is the subject, not one mentioned with it, whatever its name."""
    state = _state(_TWO_ACCOUNTS_ROWS)
    _remember(state, ACCOUNT, "organization", "Vandelay Industries")
    _remember(state, "org-globex", "organization", "Globex Corporation")
    body = await _two_accounts(listing, state)
    assert body.startswith('Entities mentioned with "Vandelay Industries"')
    assert "ne-vandelay" not in body and "ne-globex" not in body
    assert "- Initech (organization) | entity_id=ne-initech" in body and "Jane Doe" in body


async def test_every_organisation_not_shown_is_named_from_its_own_record(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = AsyncMock(return_value={("organization", ACCOUNT): 0, ("organization", "org-globex"): 0})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)
    state = _state(_TWO_ACCOUNTS_ROWS)
    links = {"r2": [{"id": ACCOUNT, "name": "Vandelay Industries"}], "r1": [{"id": "org-globex", "name": "Globex"}]}
    state["graph_provider"].get_record_organizations = AsyncMock(side_effect=lambda record, org: links.get(record, []))
    # One id was shown by an earlier search, the other was not.
    _remember(state, ACCOUNT, "organization", "Vandelay Industries")
    body = await _two_accounts(listing, state)
    assert "ne-vandelay" not in body and "ne-globex" not in body and "Initech" in body
    assert [c.args for c in state["graph_provider"].get_record_organizations.await_args_list] == [("r1", "org")]


async def test_one_failed_name_lookup_cancels_the_others(listing: AsyncMock) -> None:
    """A lookup left running after another failed would outlive the names' budget."""
    cancelled = asyncio.Event()

    async def _lookup(record: str, org: str) -> list[dict[str, Any]]:
        if record == "r1":
            raise RuntimeError("down")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return []

    state = _state(_TWO_ACCOUNTS_ROWS)
    state["graph_provider"].get_record_organizations = AsyncMock(side_effect=_lookup)
    readable = co_mentions._Readable(
        types={ACCOUNT: "organization", "org-globex": "organization"},
        first_record={ACCOUNT: "r2", "org-globex": "r1"},
    )
    names = await settle(co_mentions._organization_names(
        state["graph_provider"], MagicMock(org_id="org"), [ACCOUNT, "org-globex"], readable,
    ))
    assert names == {} and cancelled.is_set()


async def test_a_slow_name_lookup_does_not_use_up_the_time_the_call_has_left_for_its_listing(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*_: object) -> list:
        await asyncio.Event().wait()
        return []

    probe = AsyncMock(return_value={("organization", ACCOUNT): 0, ("organization", "org-globex"): 0})
    monkeypatch.setattr(co_mentions, "first_readable_offsets", probe, raising=False)
    state = _state(_TWO_ACCOUNTS_ROWS)
    state["graph_provider"].get_record_organizations = AsyncMock(side_effect=never)
    with call_deadline(1.0):
        async with asyncio.timeout(1.0):
            body = await _two_accounts(listing, state)
    assert "- Initech (organization) | entity_id=ne-initech" in body and "Jane Doe" in body
    assert state["graph_provider"].get_record_organizations.await_count == 2


async def test_an_id_whose_type_is_not_found_leaves_the_count_a_sample(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe leaves out an id its deadline stopped, as it does one with no readable
    record: either way the records listed may not be all of them, and both read alike."""
    async def _list(*_: object, entity_id: str, entity_type: str, **__: object) -> EntityRecordPage:
        found = {("named_entity", ACME): [_record("r1"), _record("r2")]}
        return EntityRecordPage(records=found.get((entity_type, entity_id), []), next_offset=None)

    listing.side_effect = _list
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME, ACCOUNT])
    assert ok and "counted over a sample of 2 readable records" in body
    # One id, or every id typed: nothing undecided, so the count stays whole.
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert ok and "counted over all 2 readable records" in body


async def test_with_record_query_on_the_next_step_names_find_records(
    listing: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """find_records_by_entity is withdrawn there, so the hint must not send the model to it."""
    from dataclasses import replace

    monkeypatch.setattr(
        co_mentions, "knowledge_graph_policy_in", lambda _state: replace(full_mode(named_entities=True), record_query=True),
    )
    ok, body = await co_mentions.execute_find_co_mentioned_entities(_state(), entity_ids=[ACME])
    assert ok and "knowledgegraph__find_records(where=" in body and "find_records_by_entity" not in body
