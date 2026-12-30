"""Document v2 and the record's resolved values, built from one resolution per key (``record_index.projection``)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from app.config.constants.arangodb import Connectors
from app.modules.attributes.claims import MAX_STORED_VALUES, Unreadable, unreadable
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
    Visibility,
)
from app.modules.attributes.governance import Verdict, VerdictAction
from app.modules.attributes.keys import is_well_formed
from app.modules.attributes.values_pass import (
    MAX_VALUE_PASSES,
    chunk_token,
    key_is_unknown,
)
from app.modules.record_index.projection import project_record
from app.services.graph_db import attr_rev
from app.services.vector_db.record_index import ATTRIBUTE_PART_FIELDS, fence_of, kw_term
from harness_core.contracts.canonical_json import canonical_sha256

ORG, CONN = "org-1", "conn-a"


def _def(field_id: str, t: AttributeType = AttributeType.KEYWORD, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key=f"{CONN}/{field_id}", label=field_id, type=t, connector_name="JIRA",
                               connector_id=CONN, **kw)


TEAM = _def("team", values_chunk=1)
POINTS = _def("points", AttributeType.NUMBER, values_chunk=1,
              claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION))
DUE = _def("due", AttributeType.DATE, values_chunk=2)
SECRET = _def("salary", AttributeType.NUMBER, values_chunk=1, visibility=Visibility.RESTRICTED)
ROW_ONLY = _def("hidden", values_chunk=1, row_only=True)
NOTES = _def("notes", AttributeType.TEXT, values_chunk=1)
LABELS = _def("labels", values_chunk=1, cardinality=Cardinality.MANY)
RISK = _def("risk", claim_methods=(ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION))
DEFS = {d.key: d for d in (TEAM, POINTS, DUE, SECRET, ROW_ONLY, NOTES, LABELS, RISK)}


def _node(**claims: Any) -> dict[str, Any]:  # noqa: ANN401
    node = {"_key": "r1", "orgId": ORG, "connectorId": CONN, "attrRev": 7, "sourceVersion": 100,
            "valuesAsOf": json.dumps({"1": 100, "2": 100}), "contentRev": "c1"}
    for name in ("sourceAttributes", "extractedAttributes", "valuesAsOf"):
        if name in claims:
            node[name] = json.dumps(claims.pop(name))
    return node | claims


def _row(**over: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"_key": "r1", "recordType": "TICKET", "connectorName": "JIRA", "connectorId": CONN, "recordGroupId": "g1",
            "createdAt": 1_700_000_000_000, "updatedAt": None, "ticket": {"status": "Open", "priority": "High"},
            "virtualRecordId": "v1", "contentRev": "c1", "indexingStatus": "COMPLETED"} | over


def _project(node: dict[str, Any], row: dict[str, Any] | None = None, **kw: Any):  # noqa: ANN202, ANN401
    return project_record(node, _row() if row is None else row, org_id=ORG, connector_id=CONN, proj_epoch=kw.pop("epoch", 0),
                          definitions=kw.pop("definitions", DEFS), **kw)


def test_the_document_and_the_resolved_values_come_from_one_resolution() -> None:
    p = _project(_node(sourceAttributes={TEAM.key: "Core", POINTS.key: 5, DUE.key: "2027-03-31", LABELS.key: ["b", "a"]}))
    attrs = p.document.attributes
    assert set(attrs) == set(ATTRIBUTE_PART_FIELDS)
    assert attrs["fence"] == fence_of(0, 7) and attrs["attrRev"] == 7 and attrs["tombstone"] is False
    attr_terms = {t for t in attrs["attr_kw"] if t.startswith(f"{CONN}/")}
    assert attr_terms == {f"{TEAM.key}=Core", f"{LABELS.key}=a", f"{LABELS.key}=b"}
    assert sorted(p.rv.values["rv_kw"]) == sorted(attr_terms), "rv holds the same attribute values as the document"
    assert attrs["attr_num"] == [{"k": POINTS.key, "v": 5}] and p.rv.values["rv_nk"] == [POINTS.key]
    assert p.rv.values["rv_nv"] == [5] and p.rv.values["rv_dk"] == [DUE.key]
    assert attrs["attr_present"] == sorted([TEAM.key, POINTS.key, DUE.key, LABELS.key])
    assert p.rv.fence == attrs["fence"] and p.rv.attr_rev == 7 and p.rv.key == "r1"
    assert set(p.rv.values) == set(attr_rev.RESOLVED_VALUE_PROPERTIES) - {"rvFence", "rvHash"}


def test_core_fields_are_in_the_document_and_not_in_the_resolved_values() -> None:
    p = _project(_node())
    assert any(t.startswith("status=") for t in p.document.attributes["attr_kw"])
    assert not any(t.startswith("status=") for t in p.rv.values["rv_kw"])
    assert p.document.attributes["virtualRecordId"] == "v1" and p.document.attributes["textIndexed"] is True
    assert p.document.attributes["recordGroupId"] == "g1"


def test_a_row_only_value_is_never_written_and_a_restricted_one_is() -> None:
    p = _project(_node(sourceAttributes={ROW_ONLY.key: "x", SECRET.key: 90_000, NOTES.key: "free text"}))
    every = json.dumps(p.document.attributes) + json.dumps(p.rv.values)
    assert ROW_ONLY.key not in every and NOTES.key not in every
    assert {"k": SECRET.key, "v": 90_000} in p.document.attributes["attr_num"]
    assert SECRET.key in p.rv.values["rv_nk"]


def test_a_stale_chunk_makes_its_keys_unknown_and_leaves_other_chunks_alone() -> None:
    node = _node(sourceAttributes={TEAM.key: "Core", DUE.key: "2027-03-31"}, valuesAsOf={"1": 90, "2": 100})
    p = _project(node)
    assert TEAM.key in p.document.attributes["attr_unknown"] and TEAM.key not in p.document.attributes["attr_present"]
    assert not any(t.startswith(TEAM.key) for t in p.document.attributes["attr_kw"])
    assert DUE.key in p.document.attributes["attr_present"] and p.rv.values["rv_unknown"] == [TEAM.key, chunk_token(1)]


def test_extracted_corrected_and_draft_keys_are_marked() -> None:
    extracted = {"x@1": {RISK.key: [{"v": "high", "c": 0.9, "x": "x@1", "r": "auto", "cr": "c1"}],
                         POINTS.key: [{"v": 3, "c": 0.9, "x": "x@1", "r": "draft", "cr": "c1"}]}}
    verdict = Verdict(ORG, "r1", RISK.key, VerdictAction.CORRECT, "low", "u1", 1)
    plain = _project(_node(extractedAttributes=extracted))
    assert plain.document.attributes["attr_extracted"] == [RISK.key]
    assert POINTS.key in plain.document.attributes["attr_draft"]
    fixed = _project(_node(extractedAttributes=extracted), verdicts=(verdict,))
    assert fixed.document.attributes["attr_corrected"] == [RISK.key]
    assert f"{RISK.key}=low" in fixed.document.attributes["attr_kw"]


def test_the_hashes_are_stable_and_follow_the_content() -> None:
    a = _project(_node(sourceAttributes={TEAM.key: "Core"}))
    b = _project(_node(sourceAttributes={TEAM.key: "Core"}))
    c = _project(_node(sourceAttributes={TEAM.key: "Edge"}))
    assert a.document.doc_hash == b.document.doc_hash != c.document.doc_hash
    assert a.rv.rv_hash == b.rv.rv_hash != c.rv.rv_hash
    later = _project(_node(sourceAttributes={TEAM.key: "Core"}), epoch=1)
    assert later.document.fence > a.document.fence and later.document.doc_hash == a.document.doc_hash


def test_the_hashes_are_canonical_digests_of_what_they_cover() -> None:
    p = _project(_node(sourceAttributes={TEAM.key: "Équipe", POINTS.key: 5}))
    covered = {k: v for k, v in p.document.attributes.items() if k not in ("fence", "attrRev", "projEpoch", "doc_hash")}
    assert p.document.doc_hash == canonical_sha256(covered)[:32]
    assert p.rv.rv_hash == canonical_sha256(p.rv.values)[:32]


def test_a_date_past_two_to_the_53_is_unreadable_and_the_record_still_projects() -> None:
    p = _project(_node(sourceAttributes={DUE.key: 2**53 + 1, TEAM.key: "Core"}), _row(createdAt=2**60 + 1))
    assert p.rv.values["rv_dv"] == []
    assert all(abs(e["v"]) <= 2**53 for e in p.document.attributes["attr_date"])
    assert p.notes.unreadable_values == 2 and p.document.doc_hash


def test_a_value_too_large_for_a_float_is_unknown_and_the_record_still_projects() -> None:
    p = _project(_node(sourceAttributes={DUE.key: 10**400, POINTS.key: 10**400, TEAM.key: "Core"}))
    assert p.rv.values["rv_dv"] == [] and p.rv.values["rv_nv"] == []
    assert {DUE.key, POINTS.key} <= set(p.document.attributes["attr_unknown"]) and p.document.doc_hash


def test_a_definition_flipped_to_row_only_changes_the_hash_at_the_same_fence() -> None:
    node = _node(sourceAttributes={TEAM.key: "Core"})
    before = _project(node)
    after = _project(node, definitions=DEFS | {TEAM.key: replace(TEAM, row_only=True)})
    assert before.document.fence == after.document.fence and before.document.doc_hash != after.document.doc_hash
    assert TEAM.key not in json.dumps(after.document.attributes) + json.dumps(after.rv.values)


def test_a_record_with_no_attr_rev_projects_at_zero() -> None:
    node = _node(sourceAttributes={TEAM.key: "Core"})
    del node["attrRev"]
    p = _project(node)
    assert p.document.fence == fence_of(0, 0) and p.rv.attr_rev == 0


def test_a_record_that_is_not_live_projects_as_a_tombstone_at_its_own_fence() -> None:
    p = project_record(_node(sourceAttributes={TEAM.key: "Core"}), None, org_id=ORG, connector_id=CONN, proj_epoch=0,
                       definitions=DEFS)
    assert p.document.attributes["tombstone"] is True and p.document.fence == fence_of(0, 7)
    assert p.document.attributes["attr_kw"] == [] and p.rv is None


def test_an_unknown_key_is_counted_not_written() -> None:
    p = _project(_node(sourceAttributes={f"{CONN}/nobody": "x"}))
    assert p.notes.unknown_attributes == 1 and f"{CONN}/nobody" not in json.dumps(p.document.attributes)


# ---- a stale chunk's unclaimed keys ---------------------------------------------------------------------------------


def _unknown(p: Any) -> list[str]:  # noqa: ANN401
    assert p.document.attributes["attr_unknown"] == p.rv.values["rv_unknown"]
    return p.rv.values["rv_unknown"]


def test_an_unclaimed_key_of_a_stale_chunk_is_unknown() -> None:
    # The source left the field empty when chunk 1 was read at version 90 (so no claim), and the record has changed since.
    p = _project(_node(sourceAttributes={}, valuesAsOf={"1": 90, "2": 100}))
    assert TEAM.key not in p.document.attributes["attr_present"]
    assert key_is_unknown(_unknown(p), TEAM, present=p.document.attributes["attr_present"])
    assert not key_is_unknown(_unknown(p), DUE, present=p.document.attributes["attr_present"])


def test_a_current_chunk_keeps_absence() -> None:
    p = _project(_node(sourceAttributes={}))
    assert _unknown(p) == []
    assert not key_is_unknown(_unknown(p), TEAM)


def test_a_chunk_with_only_row_only_or_text_keys_adds_no_token() -> None:
    hidden, notes = _def("h2", values_chunk=3, row_only=True), _def("n2", AttributeType.TEXT, values_chunk=3)
    p = _project(_node(sourceAttributes={}, valuesAsOf={"1": 100, "2": 100, "3": 50}),
                 definitions=DEFS | {hidden.key: hidden, notes.key: notes})
    assert _unknown(p) == []


def test_a_stored_only_key_is_in_no_document_whether_it_has_a_value_or_not() -> None:
    region = replace(_def("region", values_chunk=3), connector_name=Connectors.CUSTOM_SOURCE.value)
    assert region.stored_only and not region.askable
    for claims in ({region.key: "emea-word"}, {}):
        p = _project(_node(sourceAttributes=claims, valuesAsOf={"1": 100, "2": 100, "3": 50}), definitions=DEFS | {region.key: region})
        written = json.dumps([p.document.attributes, p.rv.values])
        assert _unknown(p) == [] and region.key not in written and "emea-word" not in written


def test_a_record_with_no_source_version_adds_no_token() -> None:
    node = _node(sourceAttributes={}, valuesAsOf={"1": 90})
    del node["sourceVersion"]
    assert _unknown(_project(node)) == []


def test_a_record_holds_at_most_one_token_per_chunk() -> None:
    many = {d.key: d for d in (_def(f"f{i}", values_chunk=1 + i % MAX_VALUE_PASSES) for i in range(40))}
    p = _project(_node(sourceAttributes={}, valuesAsOf={}), definitions=many)
    assert _unknown(p) == [chunk_token(c) for c in range(1, MAX_VALUE_PASSES + 1)]


def test_another_connectors_chunk_adds_no_token() -> None:
    other = AttributeDefinition(key="conn-b/team", label="team", type=AttributeType.KEYWORD, connector_name="JIRA",
                                connector_id="conn-b", values_chunk=3)
    p = _project(_node(sourceAttributes={}, valuesAsOf={"1": 100, "2": 100}), definitions=DEFS | {other.key: other})
    assert _unknown(p) == []


def test_a_chunk_token_is_not_a_key() -> None:
    assert not any(is_well_formed(chunk_token(c)) for c in range(1, MAX_VALUE_PASSES + 1))
    assert not key_is_unknown([chunk_token(1)], replace(TEAM, values_chunk=0)), "a key with no chunk is never unknown by a token"


def test_a_chunk_token_speaks_only_for_a_source_claimed_key_with_no_value() -> None:
    extracted_only = _def("summary_tag", values_chunk=1, claim_methods=(ClaimMethod.EXTRACTED,))
    stale = [chunk_token(1)]
    assert key_is_unknown(stale, TEAM)
    assert not key_is_unknown(stale, extracted_only), "an extraction-only key is resolved on its own"
    assert not key_is_unknown(stale, POINTS, present=[POINTS.key]), "a key the record holds a value for is not unknown"
    assert key_is_unknown([POINTS.key], POINTS, present=[POINTS.key]), "a key listed as unknown is unknown"


def test_a_chunk_with_no_source_claimed_key_adds_no_token() -> None:
    extracted_only = _def("summary_tag", values_chunk=3, claim_methods=(ClaimMethod.EXTRACTED,))
    p = _project(_node(sourceAttributes={}, valuesAsOf={"1": 100, "2": 100, "3": 50}),
                 definitions=DEFS | {extracted_only.key: extracted_only})
    assert _unknown(p) == []


def test_a_value_not_read_whole_is_unknown_in_the_document_and_the_resolved_values_never_part_of_it() -> None:
    long_list = [f"l{i}" for i in range(MAX_STORED_VALUES + 1)]
    p = _project(_node(sourceAttributes={TEAM.key: unreadable(Unreadable.GROUP), LABELS.key: long_list,
                                         POINTS.key: unreadable(Unreadable.READ_FAILED)}))
    part = p.document.attributes
    for key in (TEAM.key, LABELS.key, POINTS.key):
        assert key in part["attr_unknown"] and key not in part["attr_present"], key
        assert key in p.rv.values["rv_unknown"], key
    assert not [t for t in part["attr_kw"] if t.startswith(kw_term(LABELS.key, ""))]  # not the first 100 as if all
    assert p.notes.values_cut == 0
    whole = _project(_node(sourceAttributes={LABELS.key: long_list[:MAX_STORED_VALUES]}))
    assert LABELS.key in whole.document.attributes["attr_present"]


def _mail_row(subject: str, connector: str = Connectors.OUTLOOK.value) -> dict[str, Any]:
    return _row(recordType="MAIL", connectorName=connector, ticket=None, mail={"subject": subject})


def _subject_terms(subject: str, connector: str = Connectors.OUTLOOK.value) -> list[str]:
    return [t for t in _project(_node(), _mail_row(subject, connector)).document.attributes["attr_kw"]
            if t.startswith("subject=")]


def test_a_mail_subject_is_projected_and_a_placeholder_for_none_is_not() -> None:
    # The evaluator reads a placeholder as no subject; the document must not hold a term it would deny.
    assert _subject_terms("Quarterly Budget Review") == [kw_term("subject", "quarterly budget review")]
    for placeholder in ("No Subject", "(No Subject)", " no subject ", ""):
        assert _subject_terms(placeholder) == [], placeholder


def test_a_gmail_mail_projects_no_subject() -> None:
    for connector in (Connectors.GOOGLE_MAIL.value, Connectors.GOOGLE_MAIL_WORKSPACE.value):
        assert _subject_terms("Quarterly Budget Review", connector) == [], connector


def test_the_projector_reads_every_type_node_property_the_record_query_row_reads() -> None:
    # A property the row reads and the projector does not is a field the index holds as none while the scan has a value.
    from app.modules.record_index.projection import _TYPE_FIELDS, TYPE_ROWS
    from app.services.graph_db.postgres.record_query import _TYPED

    assert {part for _, part in TYPE_ROWS.values()} == set(_TYPED)
    for part, (_, row_to_stored) in _TYPED.items():
        assert _TYPE_FIELDS[part] == {stored: row for row, stored in row_to_stored.items()}, part
