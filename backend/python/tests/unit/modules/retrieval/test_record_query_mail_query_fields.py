"""The shared mail fields in the record query: sender and recipient address and domain, ``has_attachment``,
``thread``, a mail draft as ``content_state``, and the ``mail`` pushdown key.

Every field reads a property of the Mail node a store returns in the row's ``mail`` part. Absent is unknown, never
"none", also on a mail its connector stored before it wrote them; a recipient list at the writers' cut is unknown for an address it lacks.
Pushdown prunes known misses only, so a pushed answer equals the evaluator's.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import (
    field_guide,
    type_fields_guide,
    work_guide,
)
from app.config.constants.arangodb import Connectors
from app.modules.dashboards.generated import enums as dashboard_enums
from app.modules.record_index import projection as record_index_projection
from app.modules.retrieval import record_fields
from app.modules.retrieval.record_fields import (
    FIELDS,
    LAZY_FIELDS_POINTER,
    LAZY_TYPES,
    MAIL_FIELDS_NOT_ANSWERED,
    MAIL_LIST_CUT_AT,
    MAIL_TYPES,
    FieldKind,
    Store,
    canonical_field,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query import pushdown as pushdown_module
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.schema.arango.documents import mail_record_schema
from app.services.graph_db.common.record_query_rows import (
    PUSHED_MAIL_PROPERTIES,
    pushed_mail_properties,
)
from app.services.graph_db.postgres import record_query as pg
from app.services.graph_db.postgres.kg.listing import Params
from app.utils import mail_address

NEW_FIELDS = ("sender_address", "sender_domain", "recipient_address", "recipient_domain", "has_attachment", "thread")
ANN, BOB = "ann@acme.com", "bob@partner.example"
FULL_MAIL: dict[str, Any] = {
    "subject": "Plan", "fromAddress": ANN, "fromDomain": "acme.com", "toAddresses": [BOB], "ccAddresses": [],
    "recipientDomains": ["partner.example"], "hasAttachments": True, "isDraft": False, "mailboxId": "mbx-1",
    "threadId": "AAQkThRead", "recipientsPartial": False,
}
# A value each field matches on FULL_MAIL, as a question may write it.
ASKED = {
    "sender_address": "Ann <ANN@Acme.com>", "sender_domain": "ACME.com", "recipient_address": BOB,
    "recipient_domain": "partner.example", "has_attachment": "true", "thread": "mbx-1:AAQkThRead",
}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _row(key: str, mail: dict[str, Any] | None, *, connector: str = Connectors.OUTLOOK.value,
         record_type: str = "MAIL", **extra: object) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": record_type, "connectorName": connector, "createdAt": 0,
            "updatedAt": 0, "ticket": None, "project": None, "deal": None, "mail": mail, "people": [],
            "organizations": [], "links": [], **extra}


def _mail(key: str, **props: object) -> dict[str, Any]:
    return _row(key, {**FULL_MAIL, **props})


def _without(key: str, *props: str) -> dict[str, Any]:
    return _row(key, {k: v for k, v in FULL_MAIL.items() if k not in props})


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


# ---------------------------------------------------------------- the registry


@pytest.mark.parametrize("name", NEW_FIELDS)
def test_each_field_reads_a_mail_node_property_the_schema_accepts_and_is_lazy(name: str) -> None:
    spec = FIELDS[name]
    assert (spec.store, spec.record_types, spec.kind) == (Store.MAIL, MAIL_TYPES, FieldKind.VALUE)
    assert spec.lazy and spec.missing_is_unknown
    assert spec.property in mail_record_schema["rule"]["properties"]


def test_bcc_is_in_no_field_no_pushdown_key_no_row_part_and_no_index_term() -> None:
    # Only the sender's copy holds Bcc; no path may make it a key a recipient's reader could reach.
    stored = {f.property for f in FIELDS.values() if f.store is Store.MAIL}
    assert not {p for p in stored if "bcc" in str(p).lower()}
    assert not {p for p in PUSHED_MAIL_PROPERTIES if "bcc" in p.lower()}
    assert not {p for p in pg._TYPED["mail"][1].values() if "bcc" in p.lower()}
    assert not {p for p in record_index_projection._TYPE_FIELDS["mail"] if "bcc" in p.lower()}


def test_the_pushed_mail_properties_are_those_the_pushdown_names() -> None:
    named = {p for props in pushdown_module._MAIL_PUSHED.values() for p in props} | {"mailboxId", "threadId"}
    assert named == set(PUSHED_MAIL_PROPERTIES)
    for prop, is_list in PUSHED_MAIL_PROPERTIES.items():
        assert (mail_record_schema["rule"]["properties"][prop]["type"] == "array") is is_list


@pytest.mark.parametrize("name", ["", "bcc", "fromAddress}) OR true //", "FROMADDRESS", "m.fromAddress"])
def test_a_mail_property_not_in_the_closed_set_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="mail property"):
        pushed_mail_properties({"properties": [name], "values": ["x"]})


def test_the_cut_is_the_writers_cut() -> None:
    assert MAIL_LIST_CUT_AT == mail_address.MAIL_RECIPIENTS_STORED_MAX


# ---------------------------------------------------------------- reading a value


def test_each_field_reads_its_value_from_the_mail_part() -> None:
    row = _mail("m1")
    assert field_value(row, "sender_address") == ANN
    assert field_value(row, "sender_domain") == "acme.com"
    assert field_value(row, "recipient_address") == [BOB]
    assert field_value(row, "recipient_domain") == ["partner.example"]
    assert field_value(row, "has_attachment") == "TRUE"
    assert field_value(row, "thread") == "mbx-1:AAQkThRead"
    assert field_value(_mail("m2", hasAttachments=False), "has_attachment") == "FALSE"


@pytest.mark.parametrize("name", NEW_FIELDS)
def test_each_field_matches_the_value_as_a_question_writes_it(name: str) -> None:
    assert _verdict({"field": name, "in": [ASKED[name]]}, _mail("m1")) is True


@pytest.mark.parametrize(("name", "prop"), [
    ("sender_address", "fromAddress"), ("sender_domain", "fromDomain"), ("recipient_address", "toAddresses"),
    ("recipient_address", "ccAddresses"), ("recipient_domain", "recipientDomains"), ("has_attachment", "hasAttachments"),
    ("thread", "mailboxId"), ("thread", "threadId"),
])
def test_a_property_not_stored_is_unknown_never_a_miss_or_missing(name: str, prop: str) -> None:
    row = _without("m1", prop)
    other = {"has_attachment": "false", "thread": "mbx-2:x"}.get(name, "zed@else.example" if "address" in name else "else.example")
    for cond in ({"field": name, "in": [ASKED[name]]}, {"field": name, "in": [other]},
                 {"not": {"field": name, "in": [ASKED[name]]}}, {"field": name, "missing": True},
                 {"field": name, "missing": False}):
        verdict = evaluate_all(q(where=[cond]).where, row)
        assert verdict.value is None and verdict.unknown_fields == frozenset({name}), cond


@pytest.mark.parametrize("name", NEW_FIELDS)
def test_a_mail_whose_row_has_no_mail_part_is_unknown(name: str) -> None:
    verdict = evaluate_all(q(where=[{"field": name, "in": [ASKED[name]]}]).where, _row("m1", None))
    assert verdict.value is None and verdict.unknown_fields == frozenset({name})


GMAIL_CONNECTORS = (Connectors.GOOGLE_MAIL.value, Connectors.GOOGLE_MAIL_WORKSPACE.value)
# What a Gmail mail stored before Gmail wrote the shared fields holds on its Mail node.
OLDER_GMAIL_MAIL: dict[str, Any] = {"subject": "Plan", "threadId": "18c2f0a1b2", "from": "Ann <ann@acme.com>",
                                    "to": ["bob@partner.example"]}


@pytest.mark.parametrize("connector", GMAIL_CONNECTORS)
@pytest.mark.parametrize("name", NEW_FIELDS)
def test_a_gmail_mail_answers_each_field_from_what_it_stores(name: str, connector: str) -> None:
    row = _row("g1", dict(FULL_MAIL), connector=connector)
    assert _verdict({"field": name, "in": [ASKED[name]]}, row) is True
    assert _verdict({"not": {"field": name, "in": [ASKED[name]]}}, row) is False
    assert _verdict({"field": name, "missing": True}, row) is False


@pytest.mark.parametrize("connector", GMAIL_CONNECTORS)
@pytest.mark.parametrize("name", NEW_FIELDS)
def test_a_gmail_mail_stored_before_gmail_wrote_the_fields_is_unknown_for_each(name: str, connector: str) -> None:
    # Never a match, a miss, a zero or "none" until a sync writes the mail again.
    row = _row("g0", dict(OLDER_GMAIL_MAIL), connector=connector)
    assert field_value(row, name) is None
    for cond in ({"field": name, "in": [ASKED[name]]}, {"not": {"field": name, "in": [ASKED[name]]}},
                 {"field": name, "missing": True}, {"field": name, "missing": False}):
        verdict = evaluate_all(q(where=[cond]).where, row)
        assert verdict.value is None and verdict.unknown_fields == frozenset({name}), cond


def test_every_mail_connector_has_left_the_gate() -> None:
    assert frozenset() == MAIL_FIELDS_NOT_ANSWERED


@pytest.mark.parametrize("name", NEW_FIELDS)
def test_a_record_of_a_connector_in_the_gate_answers_no_mail_field_whatever_it_stores(
    name: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(record_fields, "MAIL_FIELDS_NOT_ANSWERED", frozenset({Connectors.GOOGLE_MAIL.value}))
    row = _row("g1", dict(FULL_MAIL), connector=Connectors.GOOGLE_MAIL.value)
    assert field_value(row, name) is None
    for cond in ({"field": name, "in": [ASKED[name]]}, {"not": {"field": name, "in": [ASKED[name]]}},
                 {"field": name, "missing": True}, {"field": name, "missing": False}):
        verdict = evaluate_all(q(where=[cond]).where, row)
        assert verdict.value is None and verdict.unknown_fields == frozenset({name}), cond


def test_a_record_that_is_no_mail_never_matches_and_neither_lacks_nor_carries_a_mail_field() -> None:
    ticket = _row("t1", None, record_type="TICKET", ticket={"status": "OPEN"})
    for name in NEW_FIELDS:
        assert _verdict({"field": name, "in": [ASKED[name]]}, ticket) is False
        assert _verdict({"field": name, "missing": True}, ticket) is False


def test_known_empty_recipient_lists_are_no_recipient_not_unknown() -> None:
    row = _mail("m1", toAddresses=[], ccAddresses=[], recipientDomains=[])
    assert _verdict({"field": "recipient_address", "in": [BOB]}, row) is False
    assert _verdict({"field": "recipient_address", "missing": True}, row) is True
    assert _verdict({"field": "recipient_domain", "missing": True}, row) is True


def test_recipients_are_to_and_cc_together() -> None:
    row = _mail("m1", toAddresses=[], ccAddresses=[BOB])
    assert _verdict({"field": "recipient_address", "in": [BOB]}, row) is True


@pytest.mark.parametrize(("name", "prop", "asked"), [
    ("recipient_address", "toAddresses", "zed@else.example"), ("recipient_address", "ccAddresses", "zed@else.example"),
    ("recipient_domain", "recipientDomains", "else.example"),
])
def test_a_list_at_the_cut_is_unknown_for_a_value_it_lacks_and_a_match_for_one_it_holds(
        name: str, prop: str, asked: str) -> None:
    full = [f"p{i}@partner.example" if "Addresses" in prop else f"d{i}.example" for i in range(MAIL_LIST_CUT_AT)]
    row = _mail("m1", **{prop: full})
    assert _verdict({"field": name, "in": [asked]}, row) is None
    assert _verdict({"not": {"field": name, "in": [asked]}}, row) is None
    assert _verdict({"field": name, "in": [full[0]]}, row) is True
    below = _mail("m2", **{prop: full[:-1]})
    assert _verdict({"field": name, "in": [asked]}, below) is False


def test_a_domain_is_matched_whole_a_lookalike_or_subdomain_is_another() -> None:
    row = _mail("m1", fromDomain="notacme.com")
    assert _verdict({"field": "sender_domain", "in": ["acme.com"]}, row) is False
    assert _verdict({"field": "sender_domain", "in": ["acme.com"]}, _mail("m2", fromDomain="eu.acme.com")) is False
    assert _verdict({"field": "sender_domain", "in": ["@acme.com"]}, _mail("m3")) is True


def test_a_question_value_goes_through_the_one_address_form() -> None:
    # A quoted display name with a comma is one address, and an IDN domain is asked as its A-label.
    asked = q(where=[{"field": "recipient_address", "in": ['"Doe, John" <John.Doe@Bücher.example>']}]).where[0]
    assert asked.in_ == [mail_address.normalise_mail_address('"Doe, John" <John.Doe@Bücher.example>')]
    assert asked.in_ == ["john.doe@xn--bcher-kva.example"]
    domain = q(where=[{"field": "sender_domain", "in": ["Bücher.example."]}]).where[0]
    assert domain.in_ == ["xn--bcher-kva.example"]


@pytest.mark.parametrize(("name", "value"), [
    ("sender_address", "acme.com"), ("sender_address", "Ann"), ("recipient_address", "/O=ORG/CN=ann"),
    ("sender_domain", "ann@acme.com"), ("recipient_domain", "two words"), ("thread", "no-separator"),
])
def test_a_value_not_of_the_fields_form_is_refused_without_repeating_it(name: str, value: str) -> None:
    with pytest.raises(ValueError) as caught:
        q(where=[{"field": name, "in": [value]}])
    said = " ".join(str(e["msg"]) for e in caught.value.errors())  # type: ignore[attr-defined]
    assert name in said and value not in said


def test_a_thread_is_unknown_without_its_mailbox_and_its_key_keeps_case() -> None:
    assert field_value(_without("m1", "mailboxId"), "thread") is None
    assert field_value(_mail("m2", mailboxId="bad:id"), "thread") is None
    assert _verdict({"field": "thread", "in": ["mbx-1:aaqkthread"]}, _mail("m3")) is False
    # The same thread id in another mailbox is another thread.
    assert _verdict({"field": "thread", "in": ["mbx-1:AAQkThRead"]}, _mail("m4", mailboxId="mbx-2")) is False


@pytest.mark.parametrize(("name", "prop"), [("sender_address", "fromAddress"), ("sender_domain", "fromDomain"),
                                             ("thread", "threadId"), ("thread", "mailboxId")])
def test_a_blank_stored_text_is_not_stored_so_unknown(name: str, prop: str) -> None:
    assert field_value(_mail("m", **{prop: ""}), name) is None
    assert _verdict({"field": name, "in": [ASKED[name]]}, _mail("m", **{prop: ""})) is None


def test_a_thread_key_splits_on_its_first_separator() -> None:
    key = record_fields.thread_key("mbx", "a:b")
    assert key == "mbx:a:b" and record_fields.split_thread_key(key) == ("mbx", "a:b")


def test_has_attachment_has_three_states() -> None:
    rows = [_mail("y"), _mail("n", hasAttachments=False), _without("u", "hasAttachments")]
    result = engine._result(q(where=[{"field": "has_attachment", "in": ["TRUE"]}]), rows, approximate=False, app_names={})
    assert result.total == 1 and result.unknown == {"has_attachment": 1}


def test_involving_an_address_is_an_any_of_of_sender_and_recipient() -> None:
    involving = {"any_of": [{"field": "sender_address", "in": [BOB]}, {"field": "recipient_address", "in": [BOB]}]}
    rows = [_mail("to-bob"), _mail("from-bob", fromAddress=BOB, toAddresses=[ANN]),
            _mail("neither", toAddresses=[ANN]), _without("unknown", "toAddresses", "fromAddress")]
    result = engine._result(q(where=[involving]), rows, approximate=False, app_names={})
    assert result.total == 2 and set(result.unknown) == {"sender_address", "recipient_address"}
    assert sorted(r["record_id"] for r in result.rows) == ["from-bob", "to-bob"]


def test_grouping_by_a_domain_keeps_the_mail_not_read_out_of_the_mail_without_one() -> None:
    rows = [_mail("m1"), _mail("m2", fromDomain="other.example"), _without("m3", "fromDomain")]
    result = engine._result(q(group_by={"field": "sender_domain"}), rows, approximate=False, app_names={})
    assert sorted((g.key, g.count) for g in result.groups) == [("acme.com", 1), ("other.example", 1)]
    assert [(g.label, g.count) for g in result.unassigned] == [("unknown (sender_domain not read)", 1)]


def test_grouping_by_a_recipient_domain_puts_a_mail_not_read_with_the_unknown() -> None:
    rows = [_mail("m1"), _mail("m2", recipientDomains=[]), _without("m3", "recipientDomains")]
    result = engine._result(q(group_by={"field": "recipient_domain"}), rows, approximate=False, app_names={})
    assert [(g.key, g.count) for g in result.groups] == [("partner.example", 1)]
    assert sorted((g.label, g.count) for g in result.unassigned) == [
        ("(no recipient_domain)", 1), ("unknown (recipient_domain not read)", 1)]


@pytest.mark.parametrize("name", ["recipient_address", "recipient_domain"])
@pytest.mark.parametrize(("size", "more"), [(MAIL_LIST_CUT_AT - 1, False), (MAIL_LIST_CUT_AT, True)])
def test_a_grouping_by_recipients_says_more_groups_may_exist_only_past_a_cut_list(name: str, size: int,
                                                                                  more: bool) -> None:
    prop = "recipientDomains" if name == "recipient_domain" else "toAddresses"
    # One value written over and over: one group shown, so only the cut can say another may exist.
    many = [BOB if prop == "toAddresses" else "partner.example"] * size
    rows = [_mail("m1", **{prop: many})]
    result = engine._result(q(group_by={"field": name}), rows, approximate=False, app_names={})
    assert len(result.groups) == 1
    assert result.other_groups_at_least is more


# ---------------------------------------------------------------- recipients that may be missing (one reader)


@pytest.mark.parametrize(("props", "missing"), [
    ({}, False),
    ({"toAddresses": [BOB] * MAIL_LIST_CUT_AT}, True),
    ({"ccAddresses": ["x@y.example"] * MAIL_LIST_CUT_AT}, True),
    ({"recipientDomains": ["y.example"] * MAIL_LIST_CUT_AT}, True),
])
def test_one_reader_says_a_mails_recipients_may_be_missing(props: dict[str, Any], missing: bool) -> None:
    assert record_fields.recipients_may_be_missing({**FULL_MAIL, **props}) is missing


@pytest.mark.parametrize("prop", ["toAddresses", "ccAddresses", "recipientDomains"])
def test_an_absent_recipient_list_may_be_missing_recipients(prop: str) -> None:
    assert record_fields.recipients_may_be_missing({k: v for k, v in FULL_MAIL.items() if k != prop}) is True


def test_the_partial_mark_is_read() -> None:
    assert record_fields.RECIPIENTS_PARTIAL_STORED is True
    assert record_fields.recipients_may_be_missing({**FULL_MAIL, "recipientsPartial": True}) is True
    # Absent beside a stored list reads as partial: a writer of the lists also writes the mark.
    unmarked = {k: v for k, v in FULL_MAIL.items() if k != "recipientsPartial"}
    assert record_fields.recipients_may_be_missing(unmarked) is True
    assert record_fields.recipients_may_be_missing({**FULL_MAIL, "recipientsPartial": False}) is False


@pytest.mark.parametrize(("name", "props"), [
    ("recipient_domain", {"toAddresses": [BOB] * MAIL_LIST_CUT_AT}),
    ("recipient_domain", {"ccAddresses": None}),
    ("recipient_address", {"recipientDomains": None}),
])
def test_no_hit_on_a_mail_that_may_miss_recipients_is_unknown_and_a_hit_is_a_hit(name: str, props: dict[str, Any]) -> None:
    row = _row("m", {k: v for k, v in {**FULL_MAIL, **props}.items() if v is not None})
    assert _verdict({"field": name, "in": ["nobody@nowhere.example" if name == "recipient_address" else "nowhere.example"]},
                    row) is None
    assert _verdict({"field": name, "in": [ASKED[name]]}, row) is True


def test_a_marked_mail_is_unknown_for_a_recipient_it_does_not_hold() -> None:
    marked, clean = _mail("m1", recipientsPartial=True), _mail("m2", recipientsPartial=False)
    for name, other in (("recipient_address", "nobody@nowhere.example"), ("recipient_domain", "nowhere.example")):
        assert _verdict({"field": name, "in": [other]}, marked) is None
        assert _verdict({"field": name, "in": [other]}, clean) is False
        assert _verdict({"field": name, "in": [ASKED[name]]}, marked) is True


def test_a_domain_grouping_says_at_least_only_with_a_mail_that_may_miss_recipients() -> None:
    grouped = q(group_by={"field": "recipient_domain"})
    assert engine._result(grouped, [_mail("m1")], approximate=False, app_names={}).other_groups_at_least is False
    cut_to = _mail("m2", toAddresses=[BOB] * MAIL_LIST_CUT_AT)
    assert engine._result(grouped, [_mail("m1"), cut_to], approximate=False, app_names={}).other_groups_at_least is True
    rows = [_mail("m1", recipientsPartial=False), _mail("m3", recipientsPartial=True)]
    assert engine._result(grouped, rows, approximate=False, app_names={}).other_groups_at_least is True
    assert engine._result(grouped, rows[:1], approximate=False, app_names={}).other_groups_at_least is False


@pytest.mark.parametrize("props", [{"toAddresses": None}, {"toAddresses": [BOB] * MAIL_LIST_CUT_AT}])
def test_an_empty_recipient_list_on_a_mail_that_may_miss_recipients_is_not_known_to_have_none(
        props: dict[str, Any]) -> None:
    row = _row("m", {k: v for k, v in {**FULL_MAIL, "recipientDomains": [], **props}.items() if v is not None})
    assert _verdict({"field": "recipient_domain", "missing": True}, row) is None
    assert _verdict({"field": "recipient_domain", "missing": False}, row) is None
    grouped = engine._result(q(group_by={"field": "recipient_domain"}), [row], approximate=False, app_names={})
    assert [g.label for g in grouped.unassigned] == ["unknown (recipient_domain not read)"]
    clean = _mail("c", toAddresses=[], ccAddresses=[], recipientDomains=[])
    assert _verdict({"field": "recipient_domain", "missing": True}, clean) is True


def test_each_half_of_a_thread_prunes_only_where_the_other_half_is_stored() -> None:
    entries = pushdown(q(where=[{"field": "thread", "in": ["mbx-1:T1"]}]))["mail"]
    assert [(e["properties"], e.get("held")) for e in entries] == [(["mailboxId"], ["threadId"]),
                                                                    (["threadId"], ["mailboxId"])]
    # A mail of another mailbox with no thread id composes no thread: unknown, so no store drops it.
    neo4j, arango, postgres = _store_misses(entries[0])
    assert "m.threadId IS NOT NULL AND m.threadId <> ''" in neo4j
    assert 'm.threadId != null AND m.threadId != ""' in arango
    assert "coalesce(m.doc->'threadId', 'null') <> 'null' AND m.doc->'threadId' <> '\"\"'" in postgres
    with pytest.raises(ValueError):
        pushed_mail_properties({"properties": ["mailboxId"], "held": ["bccAddresses"], "values": ["x"]})


def _store_misses(entry: dict[str, Any]) -> list[str]:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    return [Neo4jProvider._record_query_mail_miss(entry, "mail_0_0", {}),
            ArangoHTTPProvider._record_query_mail_miss(entry, "mail_0_0", {}), pg._mail_miss(Params(["org"]), entry)]


@pytest.mark.parametrize("entry", [{"properties": ["recipientDomains"], "values": ["nowhere.example"]},
                                   {"properties": ["toAddresses", "ccAddresses"], "values": ["a@b.example"]}])
def test_every_store_prunes_a_recipient_miss_only_where_no_recipient_may_be_missing(entry: dict[str, Any]) -> None:
    for text in _store_misses(entry):
        for prop in record_fields.MAIL_RECIPIENT_LISTS:
            assert text.count(prop) >= 2, (prop, text)  # held as a list, and not at the cut
    neo4j, arango, postgres = _store_misses(entry)
    assert "m.recipientsPartial = false" in neo4j and "m.recipientsPartial == false" in arango
    assert "m.doc->'recipientsPartial' = 'false'::jsonb" in postgres
    assert all("recipientsPartial" not in t for t in _store_misses({"properties": ["fromDomain"], "values": ["a.example"]}))


# ---------------------------------------------------------------- content_state for mail


def test_a_mail_draft_is_content_state_draft_and_a_sent_mail_is_current() -> None:
    assert field_value(_mail("d", isDraft=True), "content_state") == "draft"
    assert field_value(_mail("s"), "content_state") == "current"
    assert _verdict({"field": "content_state", "in": ["draft"]}, _mail("d", isDraft=True)) is True
    assert _verdict({"field": "content_state", "in": ["draft"]}, _mail("s")) is False


def test_a_mail_whose_draft_flag_is_not_stored_has_no_content_state_from_it() -> None:
    assert _verdict({"field": "content_state", "in": ["draft"]}, _without("u", "isDraft")) is None
    older = _row("g", dict(OLDER_GMAIL_MAIL), connector=Connectors.GOOGLE_MAIL.value)
    assert field_value(older, "content_state") is None
    assert _verdict({"field": "content_state", "in": ["draft"]}, older) is None


def test_a_gmail_draft_is_content_state_draft() -> None:
    gmail = _row("g", {**FULL_MAIL, "isDraft": True}, connector=Connectors.GOOGLE_MAIL.value)
    assert field_value(gmail, "content_state") == "draft"
    assert _verdict({"field": "content_state", "in": ["draft"]}, gmail) is True


@pytest.mark.parametrize("row", [
    _without("u", "isDraft"),
    _row("g", dict(OLDER_GMAIL_MAIL), connector=Connectors.GOOGLE_MAIL.value),
    _row("n", None),
], ids=["no-draft-flag", "older-gmail", "no-mail-part"])
def test_a_mail_whose_state_is_not_known_is_unknown_for_missing_either_way(row: dict[str, Any]) -> None:
    # Every mail is a draft or not at its source: no flag read is not "no state".
    assert _verdict({"field": "content_state", "missing": True}, row) is None
    assert _verdict({"field": "content_state", "missing": False}, row) is None


def test_a_mail_whose_state_is_known_carries_it_and_a_record_that_is_no_mail_lacks_it_as_a_fact() -> None:
    for row in (_mail("s"), _mail("d", isDraft=True)):
        assert _verdict({"field": "content_state", "missing": True}, row) is False
        assert _verdict({"field": "content_state", "missing": False}, row) is True
    page = _row("p", None, connector=Connectors.CONFLUENCE.value, record_type="CONFLUENCE_PAGE")
    assert _verdict({"field": "content_state", "missing": True}, page) is True


def test_grouping_by_content_state_puts_a_mail_not_read_with_the_unknown() -> None:
    rows = [_mail("s"), _mail("d", isDraft=True), _without("u", "isDraft"),
            _row("p", None, connector=Connectors.CONFLUENCE.value, record_type="CONFLUENCE_PAGE")]
    result = engine._result(q(group_by={"field": "content_state"}), rows, approximate=False, app_names={})
    assert sorted((g.key, g.count) for g in result.groups) == [("current", 1), ("draft", 1)]
    assert sorted((g.label, g.count) for g in result.unassigned) == [
        ("(no content_state)", 1), ("unknown (content_state not stored)", 1)]


def test_a_state_the_record_stores_wins_over_the_draft_flag() -> None:
    row = _mail("a", isDraft=True) | {"contentState": "archived"}
    assert field_value(row, "content_state") == "archived"


# ---------------------------------------------------------------- pushdown


def test_a_mail_condition_is_pushed_as_the_mail_key_and_scans_mail_only() -> None:
    pushed = pushdown(q(where=[{"field": "sender_domain", "in": ["Acme.com"]},
                               {"field": "recipient_address", "in": [BOB]},
                               {"field": "has_attachment", "in": ["false"]},
                               {"field": "thread", "in": ["mbx-1:T1", "mbx-2:T2"]}]))
    assert pushed == {
        "record_types": sorted(MAIL_TYPES),
        "mail": [
            {"properties": ["fromDomain"], "values": ["acme.com"]},
            {"properties": ["toAddresses", "ccAddresses"], "values": [BOB]},
            {"properties": ["hasAttachments"], "values": [False]},
            {"properties": ["mailboxId"], "values": ["mbx-1", "mbx-2"], "held": ["threadId"]},
            {"properties": ["threadId"], "values": ["T1", "T2"], "held": ["mailboxId"]},
        ],
    }


def test_an_any_of_of_mail_conditions_is_pushed_as_their_union() -> None:
    involving = {"any_of": [{"field": "sender_address", "in": [BOB]}, {"field": "recipient_address", "in": [BOB]}]}
    assert pushdown(q(where=[involving])) == {
        "record_types": sorted(MAIL_TYPES),
        "any_mail": [[{"properties": ["fromAddress"], "values": [BOB]},
                      {"properties": ["toAddresses", "ccAddresses"], "values": [BOB]}]],
    }


@pytest.mark.parametrize("where", [
    [{"not": {"field": "sender_domain", "in": ["acme.com"]}}],
    [{"field": "sender_domain", "missing": True}],
    [{"any_of": [{"field": "sender_domain", "in": ["acme.com"]}, {"field": "subject", "in": ["Plan"]}]}],
    [{"any_of": [{"field": "sender_domain", "in": ["acme.com"]}, {"field": "thread", "in": ["m:t"]}]}],
    [{"any_of": [{"field": "sender_domain", "in": ["acme.com"]}, {"field": "status", "in": ["OPEN"]}]}],
])
def test_a_negated_missing_or_mixed_mail_condition_prunes_nothing(where: list[dict[str, Any]]) -> None:
    pushed = pushdown(q(where=where))
    assert "mail" not in pushed and "any_mail" not in pushed and "lists" not in pushed


def test_a_named_record_type_is_the_askers_choice() -> None:
    pushed = pushdown(q(where=[{"field": "record_type", "in": ["MAIL"]}, {"field": "sender_domain", "in": ["acme.com"]}]))
    assert pushed["record_types"] == ["MAIL"]


def test_a_grouping_by_a_mail_field_scans_mail_only() -> None:
    assert pushdown(q(group_by={"field": "sender_domain"}))["record_types"] == sorted(MAIL_TYPES)


def _store_keeps(pushed: dict[str, Any], row: dict[str, Any]) -> bool:
    """What a store's prune keeps, by the rule the providers implement (``Pushdown.mail``)."""
    mail = row.get("mail")
    if not mail or row["connectorName"] in MAIL_FIELDS_NOT_ANSWERED:
        return True

    def miss(entry: dict[str, Any]) -> bool:
        props = pushed_mail_properties(entry)
        if any(mail.get(p) in (None, "") for p, is_list in props if not is_list):
            return False
        if any(mail.get(p) in (None, "") for p in entry.get("held") or ()):
            return False
        if any(is_list for _, is_list in props) and record_fields.recipients_may_be_missing(mail):
            return False
        return not any(bool(set(mail[p]) & set(entry["values"])) if is_list else mail[p] in entry["values"]
                       for p, is_list in props)

    return (all(not miss(e) for e in pushed.get("mail", []))
            and all(not all(miss(e) for e in branches) for branches in pushed.get("any_mail", [])))


_ROWS = [
    _mail("full"), _mail("other", fromAddress="zed@else.example", fromDomain="else.example", toAddresses=[ANN],
                         recipientDomains=["acme.com"], hasAttachments=False, mailboxId="mbx-2"),
    _without("bare", *PUSHED_MAIL_PROPERTIES),
    _mail("cut", toAddresses=[f"p{i}@x.example" for i in range(MAIL_LIST_CUT_AT)]),
    _row("gmail", {**FULL_MAIL, "fromDomain": "else.example"}, connector=Connectors.GOOGLE_MAIL.value),
    _row("older-gmail", dict(OLDER_GMAIL_MAIL), connector=Connectors.GOOGLE_MAIL_WORKSPACE.value),
    _row("no-part", None),
]


@pytest.mark.parametrize("where", [
    *([{"field": n, "in": [ASKED[n]]}] for n in NEW_FIELDS),
    *([{"field": n, "in": [v]}] for n, v in (("sender_domain", "else.example"), ("recipient_address", "zed@else.example"),
                                              ("has_attachment", "false"), ("thread", "mbx-2:AAQkThRead"))),
    [{"any_of": [{"field": "sender_address", "in": [BOB]}, {"field": "recipient_address", "in": [BOB]}]}],
    [{"any_of": [{"field": "sender_domain", "in": ["else.example"]}, {"field": "recipient_domain", "in": ["acme.com"]}]}],
])
def test_the_prune_drops_only_known_misses(where: list[dict[str, Any]]) -> None:
    query = q(where=where)
    pushed = pushdown(query)
    for row in _ROWS:
        verdict = evaluate_all(query.where, row).value
        if not _store_keeps(pushed, row):
            assert verdict is False, row["_key"]


# ---------------------------------------------------------------- statement shapes


def test_the_postgresql_prune_binds_every_value_and_reads_lists_as_lists() -> None:
    mark = "x'); DROP TABLE graph.nodes; --"
    p = Params(["org", None, None, None])
    sql = pg._mail_kept(p, [{"properties": ["toAddresses", "ccAddresses"], "values": [f"{mark}a"]},
                            {"properties": ["hasAttachments"], "values": [True]}])
    assert "DROP" not in sql
    assert any(f"{mark}a" in str(v) for v in p.values) and "[true]" in p.values
    assert sql.count("jsonb_typeof(m.doc->'toAddresses') = 'array'") >= 1
    assert f">= {MAIL_LIST_CUT_AT}" in sql
    # A record of a connector that answers no mail field stays, and a record with no Mail node stays.
    assert sql.startswith("(r.doc->>'connectorName' = ANY(") and " OR NOT EXISTS (" in sql
    # No aggregate or grouping: a per-record predicate only. The edge seek's ``ORDER BY ... OFFSET 0`` is a planner
    # fence (``_edge_exists``), not an order of the answer.
    assert not re.search(r"\b(count|sum|max|min)\s*\(|GROUP BY", sql, re.IGNORECASE)
    assert re.findall(r"ORDER BY [^)]*", sql) == ["ORDER BY e.from_id OFFSET 0"] * sql.count("ORDER BY")
    # Its own values from $5 on; $1 is the query's org, which the edge check scopes the joined node to.
    assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == {1, *range(5, len(p.values) + 1)}


def test_the_neo4j_and_arangodb_prunes_name_only_closed_properties() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    entry = {"properties": ["toAddresses", "fromDomain"], "values": ["x'}) OR true //"]}
    params: dict[str, Any] = {}
    cypher = Neo4jProvider._record_query_mail_miss(entry, "mail_0_0", params)
    assert "OR true" not in cypher and params["mail_0_0"] == entry["values"]
    assert "any(v IN m.toAddresses WHERE v IN $mail_0_0)" in cypher and "m.fromDomain IN $mail_0_0" in cypher
    assert "size(m.toAddresses) >= $mail_cut" in cypher
    bind: dict[str, Any] = {}
    aql = ArangoHTTPProvider._record_query_mail_miss(entry, "mail_0_0", bind)
    assert "OR true" not in aql and bind["mail_0_0"] == entry["values"]
    assert "m.toAddresses ANY IN @mail_0_0" in aql and "m.fromDomain IN @mail_0_0" in aql
    assert "IS_ARRAY(m.toAddresses)" in aql and "LENGTH(m.toAddresses) >= @mail_cut" in aql


def test_every_store_holds_a_blank_text_property_as_not_stored() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    entry = {"properties": ["threadId"], "values": ["t1"]}
    assert "m.threadId <> ''" in Neo4jProvider._record_query_mail_miss(entry, "mail_0_0", {})
    assert "m.threadId != \"\"" in ArangoHTTPProvider._record_query_mail_miss(entry, "mail_0_0", {})
    assert "m.doc->'threadId' <> '\"\"'" in pg._mail_miss(Params(["org"]), entry)
    # A boolean is never blank text.
    flag = {"properties": ["hasAttachments"], "values": [True]}
    assert "<> ''" not in Neo4jProvider._record_query_mail_miss(flag, "mail_0_0", {})
    assert '!= ""' not in ArangoHTTPProvider._record_query_mail_miss(flag, "mail_0_0", {})
    assert "'\"\"'" not in pg._mail_miss(Params(["org"]), flag)


@pytest.mark.parametrize("entry", [{"properties": ["fromDomain"], "values": ["acme.com"]},
                                   {"properties": ["hasAttachments"], "values": [True]}])
def test_the_cut_is_bound_only_where_a_list_is_read(entry: dict[str, Any]) -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    for build, mark in ((ArangoHTTPProvider._record_query_mail_miss, "@"), (Neo4jProvider._record_query_mail_miss, "$")):
        bound: dict[str, Any] = {}
        text = build(entry, "mail_0_0", bound)
        # ArangoDB refuses a query that binds a name it does not read.
        assert set(bound) == set(re.findall(rf"\{mark}(\w+)", text)), text
    listed: dict[str, Any] = {}
    ArangoHTTPProvider._record_query_mail_miss({"properties": ["toAddresses"], "values": ["a@b.c"]}, "mail_0_0", listed)
    assert listed["mail_cut"] == MAIL_LIST_CUT_AT


def test_every_store_reads_the_same_mail_part() -> None:
    from app.services.graph_db.arango import arango_http_provider
    from app.services.graph_db.neo4j import neo4j_provider

    wanted = set(pg._TYPED["mail"][1])
    assert wanted == set(record_index_projection._TYPE_FIELDS["mail"])
    read_beside = {"ccAddresses", "mailboxId", "isDraft", record_fields.RECIPIENTS_PARTIAL_PROPERTY}
    assert {f.property for f in FIELDS.values() if f.store is Store.MAIL} | read_beside == wanted
    for module in (neo4j_provider, arango_http_provider):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for prop in wanted:
            assert f"{prop}: ml.{prop}" in source, (module.__name__, prop)


# ---------------------------------------------------------------- what the model is shown


def test_the_base_text_lists_no_lazy_field_and_points_to_describe_mail() -> None:
    base = field_guide()
    for name in (*NEW_FIELDS, "subject"):
        assert not re.search(rf"\b{name}\b", base), name
        assert not re.search(rf"\b{name}\b", work_guide()), name
    assert LAZY_FIELDS_POINTER == ('Fields that only one record type has are not listed: pass describe=["MAIL"] (a record '
                                   "type) for mail's sender, recipient, subject, attachment and thread fields, and "
                                   'describe=["FILE"] for is_folder. Folders are FILE records too: a count or list of '
                                   'files adds {"field": "is_folder", "in": ["FALSE"]}.')
    assert LAZY_TYPES == MAIL_TYPES | {"FILE"}


def test_the_pointer_promises_only_fields_describe_mail_lists() -> None:
    named = re.search(r"for mail's (.+) fields, and", LAZY_FIELDS_POINTER).group(1).replace(" and ", ", ").split(", ")
    lazy = [n for n, f in FIELDS.items() if f.lazy and f.record_types and f.record_types <= MAIL_TYPES]
    # Every other lazy field is named in the pointer by its own name.
    assert all(n in LAZY_FIELDS_POINTER for n, f in FIELDS.items() if f.lazy and n not in lazy)
    assert all(any(word in n.split("_") for n in lazy) for word in named), named
    assert all(any(word in n.split("_") for word in named) for n in lazy), lazy


def test_describe_mail_lists_the_mail_fields_and_the_recipes_from_the_registry() -> None:
    query = q(where=[{"field": "record_type", "in": ["MAIL"]}], describe=["mail"])
    assert query.described_types == ["MAIL"] and query.attribute_lookups == []
    text = type_fields_guide("MAIL")
    for name in (*NEW_FIELDS, "subject"):
        assert f"- {name}:" in text
    assert "has_attachment: value (TRUE, FALSE)" in text
    assert "any_of of sender_address and recipient_address (Bcc is never matched)" in text
    assert "company name is not a domain" in text
    assert "stored before its connector wrote these fields is unknown" in text and "Gmail" not in text


def test_a_name_that_is_no_field_points_to_describe_mail() -> None:
    with pytest.raises(ValueError) as caught:
        canonical_field("sender")
    assert LAZY_FIELDS_POINTER in str(caught.value) and "sender_address" not in str(caught.value)


@pytest.mark.parametrize("asked", [{"group_by": {"field": "sender_address"}}, {"describe": ["recipient_address"]}])
def test_with_emails_hidden_no_answer_lists_addresses(asked: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIDE_EMAIL", "true")
    with pytest.raises(ValueError, match="addresses are not listed"):
        q(where=[{"field": "record_type", "in": ["MAIL"]}], **asked)
    # A typed address still filters, and a domain still groups.
    q(where=[{"field": "sender_address", "in": [ANN]}], group_by={"field": "sender_domain"})
    monkeypatch.setenv("HIDE_EMAIL", "false")
    q(where=[{"field": "record_type", "in": ["MAIL"]}], **asked)


def test_no_index_reader_or_dashboard_offers_a_mail_field() -> None:
    offered = {*dashboard_enums.FIXED_FIELDS, *dashboard_enums.FREE_FIELDS, *dashboard_enums.DATE_FIELDS,
               *dashboard_enums.NUMBER_FIELDS}
    for name in NEW_FIELDS:
        assert name in dashboard_enums.NOT_OFFERED and name not in offered
    app_root = Path(record_index_projection.__file__).resolve().parents[2]
    index_reads = re.compile(r"\b(KeywordIn|NumberRange|DateRange)\(")
    readers = [p for p in app_root.rglob("*.py")
               if index_reads.search(p.read_text(encoding="utf-8")) and "services/vector_db" not in str(p)]
    assert readers == []
