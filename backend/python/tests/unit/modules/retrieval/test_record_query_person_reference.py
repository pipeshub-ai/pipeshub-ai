"""PERSON and REFERENCE attributes in the record query: ``in`` names people and records, never stored ids.

A people column holds ``u:<account id>`` values of the key's own connector; a relation column ``x:<external id>``
values of records of the same connector. The engine maps a person to their accounts (a member's user sync link, an
outsider's source key) and a record to its external id only when the asker can read it, then compares stored values.
An account no person is known for is unknown for every person asked about, never a miss; a shown value is a person's
label, a readable record's title, or one fixed label, never the stored id.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.attributes.claims import Unreadable, unreadable
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.record_query import attribute_refs, engine, policy
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.model import RecordQuery
from app.utils.clock import use_clock
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    JIRA,
    NOW,
    FakeProvider,
    _definition,
    _row,
)

OWNERS = f"{JIRA}/customfield_owners"
RELATED = f"{JIRA}/customfield_related"
DEFS = {
    OWNERS: _definition(OWNERS, "Owners", AttributeType.PERSON, cardinality=Cardinality.MANY),
    RELATED: _definition(RELATED, "Related", AttributeType.REFERENCE, cardinality=Cardinality.MANY),
}
#: People of the org: the asker ``u`` and Alice are members linked to Jira accounts; Bob is an outsider stored under the
#: Atlassian namespace key a Jira connector gives him.
NODES = [
    {"id": "u", "collection": "users", "name": "Asker", "email": "me@example.com"},
    # The asker's other node: an outsider stored under the same address, holding an account of its own.
    {"id": "p-me", "collection": "person", "name": "Asker", "email": "me@example.com"},
    {"id": "alice", "collection": "users", "name": "Alice Able", "email": "alice@example.com"},
    {"id": "p-bob", "collection": "person", "name": "Bob Bell", "email": None},
    {"id": "carol", "collection": "users", "name": "Carol Cole", "email": "carol@example.com"},
    {"id": "dan", "collection": "users", "name": "Dan Doe", "email": None},
]
LINKS = {("u", "acc-me"), ("p-me", "acc-me-2"), ("alice", "acc-alice"), ("alice", "acc-alice-2")}
PERSON_KEYS = {"p-bob": "atlassian-cloud:acc-bob"}
#: Records a relation points at: t10 the asker can read, t11 they cannot.
TARGETS = {"t10": ("EXT-10", "Launch plan"), "t11": ("EXT-11", "Secret merger")}


def _world() -> list[dict[str, Any]]:
    return [
        _row(1, {OWNERS: ["u:acc-me"]}),
        _row(2, {OWNERS: ["u:acc-alice", "u:acc-bob"]}),
        _row(3, {OWNERS: ["u:acc-ghost"]}),  # an account no person is known for
        _row(4, {OWNERS: unreadable(Unreadable.CUT)}),
        _row(5, {OWNERS: ["u:bot-1"]}),  # a bot: stored as given
        _row(6, None),
        _row(7, {RELATED: ["x:EXT-10"]}),
        _row(8, {RELATED: ["x:EXT-11"]}),
    ]


class PeopleProvider(FakeProvider):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.account_reads: list[dict[str, Any]] = []
        self.person_reads: list[list[str]] = []

    async def find_users(self, org_id: str, asked: str, **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return []

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        # As the stores read them: the nodes asked for and every node sharing an address with one, at most ``limit``.
        self.person_reads.append(sorted(ids))
        emails = {n["email"] for n in NODES if n["id"] in ids and n["email"]}
        return [dict(n) for n in NODES if n["id"] in ids or (n["email"] and n["email"] in emails)][:limit]

    async def find_nodes_by_emails(self, org_id: str, emails: list[str], *, limit: int | None = None,
                                   after: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        found = sorted(({"id": n["id"], "collection": n["collection"], "email": n["email"]} for n in NODES
                        if n["email"] and n["email"] in emails), key=lambda n: (n["collection"], n["id"]))
        found = [n for n in found if after is None or (n["collection"], n["id"]) > after]
        return found[:limit] if limit else found

    async def get_connector_accounts(self, org_id: str, connector_id: str, *, node_ids: list[str] | None = None,
                                     source_ids: list[str] | None = None,
                                     source_keys: list[str] | None = None) -> list[dict[str, str]]:
        self.account_reads.append({"node_ids": node_ids, "source_ids": source_ids, "source_keys": source_keys})
        assert connector_id == JIRA
        kind = {n["id"]: n["collection"] for n in NODES}
        out = [{"collection": kind[u], "id": u, "sourceUserId": a} for u, a in sorted(LINKS)
               if u in (node_ids or ()) or a in (source_ids or ())]
        out += [{"collection": "person", "id": p, "sourceKey": k} for p, k in PERSON_KEYS.items()
                if p in (node_ids or ()) or k in (source_keys or ())]
        return out

    async def get_records_by_record_ids(self, record_ids: list[str], org_id: str, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{"_key": k, "externalRecordId": TARGETS[k][0], "connectorId": JIRA, "recordName": TARGETS[k][1]}
                for k in record_ids if k in TARGETS]

    async def get_records_by_connector_external_ids(self, connector_id: str, external_ids: list[str],
                                                    **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        return {ext: SimpleNamespace(id=k, record_name=title) for k, (ext, title) in TARGETS.items()
                if ext in external_ids}


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = {f"r{i:03d}" for i in range(1, 9)} | {"t10"}

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    for module in (engine, access_module, attribute_refs):
        monkeypatch.setattr(module, "admitted_node_ids", admitted)
    monkeypatch.setattr(attribute_refs, "UNRESOLVED_ACCOUNTS", {})
    return allowed


async def _run(query: dict[str, Any], provider: PeopleProvider | None = None) -> Any:  # noqa: ANN401
    binding = attr.AttributeBinding(DEFS, frozenset(DEFS))
    with use_clock(NOW):
        return await engine.run_record_query(provider or PeopleProvider(_world()), CONTEXT,
                                             RecordQuery.model_validate(query), attributes=binding,
                                             people_and_companies=True)


def _ids(result: Any) -> list[str]:  # noqa: ANN401
    return sorted(r["record_id"] for r in result.rows)


def _unresolved(*stored: str) -> None:
    async def reader(graph: object, org_id: str, connector_id: str) -> frozenset[str]:
        return frozenset(stored)

    attribute_refs.UNRESOLVED_ACCOUNTS["JIRA"] = reader


async def test_me_is_the_askers_own_linked_account(readable: set[str]) -> None:
    _unresolved("u:acc-ghost")
    result = await _run({"where": [{"field": OWNERS, "in": ["me"]}]})
    assert _ids(result) == ["r001"]
    # The ghost account may be anyone, the marker holds an unread list: both unknown. Alice and Bob, and a bot the source
    # did not list as unresolved, are misses.
    assert result.unknown == {OWNERS: 2}


async def test_a_person_by_id_matches_every_account_of_theirs_member_or_outsider(readable: set[str]) -> None:
    _unresolved()
    assert _ids(await _run({"where": [{"field": OWNERS, "in": ["alice"]}]})) == ["r002"]
    assert _ids(await _run({"where": [{"field": OWNERS, "in": ["p-bob"]}]})) == ["r002"]


async def test_a_source_that_keeps_no_list_of_unnamed_accounts_leaves_every_other_holder_unknown(
    readable: set[str],
) -> None:
    result = await _run({"where": [{"field": OWNERS, "in": ["alice"]}]})
    assert _ids(result) == ["r002"]
    # r001, r003, r004 and r005 each hold an account that is not Alice's, but no one knows whose the unlisted ones are.
    assert result.unknown == {OWNERS: 4}


async def test_the_scan_is_pruned_to_the_resolved_values_not_the_words_asked(readable: set[str]) -> None:
    _unresolved("u:acc-ghost")
    provider = PeopleProvider(_world())
    await _run({"where": [{"field": OWNERS, "in": ["alice"]}]}, provider)
    values = provider.pushed[-1]["attributes"][0]["values"]
    assert values == ['"$unreadable":', "e:alice@example.com", "u:acc-alice", "u:acc-alice-2", "u:acc-ghost"]
    # One read of the accounts for the people asked, never one per row.
    assert [r for r in provider.account_reads if r["node_ids"]] == [{"node_ids": ["alice"], "source_ids": None,
                                                                    "source_keys": None}]


async def test_a_person_with_no_account_matches_nothing_and_the_askers_own_missing_link_is_said(
    readable: set[str],
) -> None:
    _unresolved()
    result = await _run({"where": [{"field": OWNERS, "in": ["carol"]}]})
    assert result.total == 0
    note = attribute_refs.NO_OWN_ACCOUNT.format(label="Owners")
    # Dan has no linked account and no address: nothing can name him, and the answer says why.
    mine = await _run_as("dan", {"where": [{"field": OWNERS, "in": ["me"]}]})
    assert mine.total == 0 and note in mine.notes
    # Carol has no linked account but an address, which a record may hold: it matches, and no note says otherwise.
    readable.add("r009")
    addressed = [*_world(), _row(9, {OWNERS: ["e:carol@example.com"]})]
    mine = await _run_as("carol", {"where": [{"field": OWNERS, "in": ["me"]}]}, PeopleProvider(addressed))
    assert _ids(mine) == ["r009"] and note not in mine.notes


async def _run_as(user: str, query: dict[str, Any], provider: PeopleProvider | None = None) -> Any:  # noqa: ANN401
    context = {**CONTEXT.__dict__, "user_key": user}
    context.pop("_resolved_access", None)
    with use_clock(NOW):
        return await engine.run_record_query(provider or PeopleProvider(_world()), type(CONTEXT)(**context),
                                             RecordQuery.model_validate(query),
                                             attributes=attr.AttributeBinding(DEFS, frozenset(DEFS)),
                                             people_and_companies=True)


async def test_me_is_every_node_of_the_asker_as_a_person_condition_reads_it(readable: set[str]) -> None:
    """An account linked to the asker's other node (an outsider stored under their address) names them too."""
    readable.add("r009")
    rows = [*_world(), _row(9, {OWNERS: ["u:acc-me-2"]})]
    assert _ids(await _run({"where": [{"field": OWNERS, "in": ["me"]}]}, PeopleProvider(rows))) == ["r001", "r009"]
    assert _ids(await _run({"where": [{"field": OWNERS, "in": ["u"]}]}, PeopleProvider(rows))) == ["r001", "r009"]


def _accounts_world() -> list[dict[str, Any]]:
    """Alice holds two accounts on six records; Bob one account on four."""
    return [*(_row(i, {OWNERS: ["u:acc-alice"]}) for i in range(1, 4)),
            *(_row(i, {OWNERS: ["u:acc-alice-2"]}) for i in range(4, 6)),
            _row(6, {OWNERS: ["u:acc-alice", "u:acc-alice-2"]}),
            *(_row(i, {OWNERS: ["u:acc-bob"]}) for i in range(7, 11))]


async def test_a_person_is_counted_whole_before_the_groups_and_values_are_bounded(readable: set[str]) -> None:
    """Each of Alice's accounts alone ranks below Bob; Alice herself, on six records, ranks first."""
    readable.update(f"r{i:03d}" for i in range(1, 11))
    result = await _run({"where": [{"field": OWNERS, "missing": False}], "group_by": {"field": OWNERS}, "top": 1,
                         "limit": 0}, PeopleProvider(_accounts_world()))
    assert [(g.label, g.count) for g in result.groups] == [("Alice Able (alice@example.com)", 6)]
    described = await _run({"describe": [OWNERS], "limit": 0}, PeopleProvider(_accounts_world()))
    assert described.attribute_summaries[OWNERS].values == [("Alice Able (alice@example.com)", 6),
                                                            ("Bob Bell (not a member)", 4)]


async def test_a_readable_title_in_a_stored_form_is_shown_as_the_title(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(TARGETS, "t10", ("EXT-10", "x:Launch"))
    result = await _run({"where": [{"field": RELATED, "in": ["t10"]}], "describe": [RELATED]})
    shown = result.rows[0]["attributes"][RELATED]
    assert shown == ["x:Launch"] and attr.shown_value(DEFS[RELATED], shown) == ["x:Launch"]
    assert result.attribute_summaries[RELATED].values == [("x:Launch", 1)]


async def test_resolving_people_stops_at_the_query_deadline(readable: set[str]) -> None:
    class Slow(PeopleProvider):
        async def get_connector_accounts(self, *a: Any, **kw: Any) -> list[dict[str, str]]:  # noqa: ANN401
            await asyncio.sleep(10)
            return []

    with use_clock(NOW), pytest.raises(EntityAccessError):
        await engine.run_record_query(Slow(_world()), CONTEXT,
                                      RecordQuery.model_validate({"where": [{"field": OWNERS, "in": ["alice"]}]}),
                                      attributes=attr.AttributeBinding(DEFS, frozenset(DEFS)),
                                      people_and_companies=True, deadline_seconds=0.05)


async def test_naming_after_the_scan_has_its_own_bounded_time(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    class SlowAfter(PeopleProvider):
        async def get_connector_accounts(self, *a: Any, **kw: Any) -> list[dict[str, str]]:  # noqa: ANN401
            nonlocal calls
            calls += 1
            await asyncio.sleep(10)
            return []

    monkeypatch.setattr(engine, "NAMING_FLOOR_SECONDS", 0.05)
    with use_clock(NOW), pytest.raises(EntityAccessError):
        await engine.run_record_query(SlowAfter(_world()), CONTEXT,
                                      RecordQuery.model_validate({"group_by": {"field": OWNERS}, "limit": 0}),
                                      attributes=attr.AttributeBinding(DEFS, frozenset(DEFS)),
                                      people_and_companies=True, deadline_seconds=0.05)
    assert calls == 1


async def test_missing_counts_only_records_known_to_hold_no_one(readable: set[str]) -> None:
    result = await _run({"where": [{"field": OWNERS, "missing": True}, {"field": RELATED, "missing": True}]})
    assert _ids(result) == ["r006"]
    assert result.unknown.get(OWNERS) == 1  # the marker: a value the source holds, not read whole


async def test_a_grouping_names_each_person_and_folds_the_unnamed_accounts(readable: set[str]) -> None:
    result = await _run({"where": [{"field": OWNERS, "missing": False}], "group_by": {"field": OWNERS}, "limit": 0})
    groups = {g.label: g.count for g in result.groups}
    assert groups["Alice Able (alice@example.com)"] == 1 and groups["Bob Bell (not a member)"] == 1
    assert groups["Asker (me@example.com)"] == 1
    # The ghost account and the bot are both nobody known: one group, a record counted once.
    assert groups[attr.UNNAMED_PERSON] == 2
    assert "acc-" not in json.dumps([g.model_dump() for g in result.groups]) and "bot-1" not in str(result.groups)


async def test_rows_and_describe_show_people_by_label_never_by_account(readable: set[str]) -> None:
    result = await _run({"where": [{"field": OWNERS, "missing": False}], "describe": [OWNERS], "limit": 10})
    shown = json.dumps([r.get("attributes") for r in result.rows]) + str(result.attribute_summaries[OWNERS].values)
    assert "Alice Able" in shown and attr.UNNAMED_PERSON in shown
    assert "u:" not in shown and "acc-" not in shown


async def test_a_record_id_matches_the_records_that_point_at_it(readable: set[str]) -> None:
    result = await _run({"where": [{"field": RELATED, "in": ["t10"]}]})
    assert _ids(result) == ["r007"]
    assert result.rows[0]["attributes"][RELATED] == ["Launch plan"]
    assert not result.unknown


async def test_a_target_the_asker_cannot_read_stays_opaque(readable: set[str]) -> None:
    """An unreadable record matches as one that does not exist, and a row pointing at it never names it."""
    asked = await _run({"where": [{"field": RELATED, "in": ["t11"]}]})
    assert asked.total == 0
    shown = await _run({"where": [{"field": RELATED, "missing": False}]})
    by_id = {r["record_id"]: r["attributes"][RELATED] for r in shown.rows}
    assert by_id == {"r007": ["Launch plan"], "r008": [attr.UNNAMED_RECORD]}
    assert "Secret merger" not in str(shown.rows) and "EXT-11" not in str(shown.rows)


async def test_a_record_of_another_connector_is_no_target(readable: set[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TARGETS, "t12", ("EXT-10", "Elsewhere"))

    class Elsewhere(PeopleProvider):
        async def get_records_by_record_ids(self, record_ids: list[str], org_id: str, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            return [{"_key": k, "externalRecordId": "EXT-10", "connectorId": "zd"} for k in record_ids]

    readable.add("t12")
    assert (await _run({"where": [{"field": RELATED, "in": ["t12"]}]}, Elsewhere(_world()))).total == 0


def test_in_and_group_by_bind_on_a_person_key_and_a_range_does_not() -> None:
    bound = attr.bind(RecordQuery.model_validate({"where": [{"field": OWNERS, "in": ["Alice Able"]}],
                                                  "group_by": {"field": OWNERS}}), DEFS)
    assert bound.asked == {OWNERS: [("Alice Able",)]}
    with pytest.raises(attr.AttributeQueryError, match="takes"):
        attr.bind(RecordQuery.model_validate({"where": [{"field": OWNERS, "from": 1}]}), DEFS)
    with pytest.raises(attr.AttributeQueryError, match="cannot be grouped"):
        attr.bind(RecordQuery.model_validate({"group_by": {"field": RELATED}}), DEFS)


async def test_an_address_is_counted_as_the_person_whose_email_it_is(readable: set[str]) -> None:
    """A condition matches Alice's address as Alice: a grouping and a summary count it as her too."""
    readable.update(f"r{i:03d}" for i in range(1, 11))
    rows = [*_accounts_world()[:3], _row(4, {OWNERS: ["e:alice@example.com"]}), *_accounts_world()[6:]]
    result = await _run({"group_by": {"field": OWNERS}, "limit": 0}, PeopleProvider(rows))
    assert {g.label: g.count for g in result.groups} == {"Alice Able (alice@example.com)": 4,
                                                          "Bob Bell (not a member)": 4}
    described = await _run({"describe": [OWNERS], "limit": 0}, PeopleProvider(rows))
    assert ("Alice Able (alice@example.com)", 4) in described.attribute_summaries[OWNERS].values


async def test_a_read_of_people_that_reaches_its_node_limit_is_read_again_in_halves(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable.update(f"r{i:03d}" for i in range(1, 11))
    rows = [*_accounts_world(), _row(11, {OWNERS: ["u:acc-me", "u:acc-me-2"]})]
    readable.add("r011")
    monkeypatch.setattr(attribute_refs, "MAX_PERSON_NODES", 3)
    provider = PeopleProvider(rows)
    result = await _run({"describe": [OWNERS], "limit": 0}, provider)
    # Asked together, Alice, Bob and the asker reach three nodes; read apart, each is whole.
    assert sorted(result.attribute_summaries[OWNERS].values) == [
        ("Alice Able (alice@example.com)", 6), ("Asker (me@example.com)", 1), ("Bob Bell (not a member)", 4)]
    assert any(len(r) > 1 for r in provider.person_reads) and any(len(r) == 1 for r in provider.person_reads)


async def test_one_person_past_the_node_limit_is_not_counted(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable.add("r011")
    monkeypatch.setattr(attribute_refs, "MAX_PERSON_NODES", 2)
    rows = [_row(11, {OWNERS: ["u:acc-me", "u:acc-me-2"]})]
    with pytest.raises(engine.QueryNotRunnable):
        await _run({"describe": [OWNERS], "limit": 0}, PeopleProvider(rows))


async def test_more_values_than_are_read_into_people_make_the_count_not_exact(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable.update(f"r{i:03d}" for i in range(1, 11))
    whole = await _run({"group_by": {"field": OWNERS}, "limit": 0}, PeopleProvider(_accounts_world()))
    assert policy.PEOPLE_COUNTED_APART not in whole.not_exact
    monkeypatch.setattr(attribute_refs, "MAX_IDENTITY_VALUES", 1)
    result = await _run({"group_by": {"field": OWNERS}, "limit": 0}, PeopleProvider(_accounts_world()))
    assert policy.PEOPLE_COUNTED_APART in result.not_exact


async def test_an_asker_whose_own_nodes_reach_the_node_limit_is_not_read_as_me(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read cut at the limit would drop nodes of the asker, and the accounts they hold would not count as ``me``."""
    monkeypatch.setattr(attribute_refs, "MAX_PERSON_NODES", 2)
    with pytest.raises(engine.QueryNotRunnable):
        await _run({"where": [{"field": OWNERS, "in": ["me"]}], "limit": 0})


async def test_a_list_that_names_one_person_past_the_node_limit_is_refused_as_a_grouping_is(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable.add("r011")
    monkeypatch.setattr(attribute_refs, "MAX_PERSON_NODES", 2)
    rows = [_row(11, {OWNERS: ["u:acc-me", "u:acc-me-2"]})]
    with pytest.raises(engine.QueryNotRunnable):
        await _run({"where": [{"field": OWNERS, "missing": False}], "limit": 10}, PeopleProvider(rows))


async def test_records_the_conditions_reject_do_not_split_the_people_the_matches_name(
    readable: set[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identities are read over the matches only: values of rejected records sort first and would fill the cap."""
    readable.update(f"r{i:03d}" for i in range(1, 21))
    rejected = [_row(10 + i, {OWNERS: [f"u:aaa-{i}"]}, priority="LOW") for i in range(3)]
    monkeypatch.setattr(attribute_refs, "MAX_IDENTITY_VALUES", 2)
    result = await _run({"where": [{"field": "priority", "in": ["HIGH"]}], "group_by": {"field": OWNERS}, "limit": 0},
                        PeopleProvider([*_accounts_world()[:6], *rejected]))
    assert {g.label: g.count for g in result.groups} == {"Alice Able (alice@example.com)": 6}
    assert policy.PEOPLE_COUNTED_APART not in result.not_exact
