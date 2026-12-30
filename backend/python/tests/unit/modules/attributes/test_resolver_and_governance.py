"""Survivorship (connector > correction > extracted) and verdicts on extracted values."""

from __future__ import annotations

import asyncio

import pytest

from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
)
from app.modules.attributes.governance import (
    GovernanceUnavailable,
    InMemoryGovernanceStore,
    InvalidVerdict,
    NoGovernanceStore,
    Verdict,
    VerdictAction,
    check_verdict,
)
from app.modules.attributes.resolver import (
    ExtractedClaim,
    Resolution,
    ResolvedState,
    Review,
    parse_extracted_claims,
    resolve,
)

ALL = (ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION)
STARTED = AttributeDefinition(key="*/started_at", label="Started at", type=AttributeType.DATE, connector_name="", connector_id="*",
                          origin="pack:core", claim_methods=ALL)
TEAM = AttributeDefinition(key="*/team", label="Team", type=AttributeType.KEYWORD, connector_name="", connector_id="*",
                           origin="pack:core", claim_methods=ALL)
SOURCE_ONLY = AttributeDefinition(key="jira-1/cf", label="CF", type=AttributeType.KEYWORD, connector_name="JIRA",
                                  connector_id="jira-1")
REV = "9f2c41d07ab3e655"


def _claim(value: object, c: float = 0.9, x: str = "deadline@3", r: Review = Review.AUTO, cr: str = REV,
           t: int = 0) -> ExtractedClaim:
    return ExtractedClaim(value=value, confidence=c, extractor=x, review=r, content_rev=cr, observed_at=t)


def _verdict(action: VerdictAction, value: object, key: str = "*/team", cr: str = "") -> Verdict:
    return Verdict("org", "r1", key, action, value, "u1", 1, content_rev=cr)


def test_the_source_value_wins_and_a_differing_extraction_is_a_reported_conflict() -> None:
    got = resolve(TEAM, connector_value=" Payments ", extracted=[_claim("Billing")], content_rev=REV)
    assert got == Resolution(ResolvedState.VALUE, "Payments", ClaimMethod.CONNECTOR, conflict=True)
    assert not resolve(TEAM, connector_value="Billing", extracted=[_claim("Billing ")], content_rev=REV).conflict


def test_a_correction_never_overrides_the_source_but_wins_over_extraction() -> None:
    fix = _verdict(VerdictAction.CORRECT, "Platform")
    assert resolve(TEAM, connector_value="Payments", verdicts=[fix]).value == "Payments"
    got = resolve(TEAM, extracted=[_claim("Billing")], verdicts=[fix], content_rev=REV)
    assert (got.value, got.method, got.conflict) == ("Platform", ClaimMethod.CORRECTION, True)


def test_the_best_auto_claim_wins_by_confidence_then_version_then_time() -> None:
    claims = [_claim("A", 0.8), _claim("B", 0.9, "deadline@2"), _claim("C", 0.9, "deadline@3", t=1),
              _claim("D", 0.9, "deadline@3", t=2)]
    assert resolve(TEAM, extracted=claims, content_rev=REV).value == "D"


def test_a_rejected_value_never_wins_from_that_content_or_any_when_unscoped() -> None:
    claims = [_claim("Billing", 0.95), _claim("Ops", 0.6)]
    assert resolve(TEAM, extracted=claims, verdicts=[_verdict(VerdictAction.REJECT, "billing ".strip().title())],
                   content_rev=REV).value == "Ops"
    assert resolve(TEAM, extracted=claims, verdicts=[_verdict(VerdictAction.REJECT, "Billing", cr="old")],
                   content_rev=REV).value == "Billing"
    assert resolve(TEAM, extracted=claims, verdicts=[_verdict(VerdictAction.REJECT, "Billing", cr=REV)],
                   content_rev=REV).value == "Ops"


def test_drafts_and_out_of_date_claims_make_the_key_unknown_not_absent() -> None:
    got = resolve(TEAM, extracted=[_claim("A", r=Review.DRAFT), _claim("B", cr="stale")], content_rev=REV)
    assert got == Resolution(ResolvedState.UNKNOWN, draft=True)
    assert resolve(TEAM, content_rev=REV).state is ResolvedState.ABSENT


def test_a_stale_source_value_is_unknown_and_never_falls_back_to_extraction() -> None:
    got = resolve(TEAM, connector_value="Payments", connector_stale=True, extracted=[_claim("Billing")], content_rev=REV)
    assert (got.state, got.method) == (ResolvedState.UNKNOWN, ClaimMethod.CONNECTOR)


def test_a_source_only_key_ignores_extraction_and_values_compare_by_type() -> None:
    assert resolve(SOURCE_ONLY, extracted=[_claim("x")], content_rev=REV).state is ResolvedState.ABSENT
    assert resolve(STARTED, extracted=[_claim("2027-03-31")], content_rev=REV).value == 1806451200000
    many = AttributeDefinition(key="*/product", label="P", type=AttributeType.KEYWORD, connector_name="",
                               connector_id="*", origin="pack:core", claim_methods=ALL, cardinality=Cardinality.MANY)
    assert resolve(many, connector_value=["a", " a", "b"]).value == frozenset({"a", "b"})


def test_claims_parse_from_the_stored_shape_and_a_malformed_one_is_skipped() -> None:
    stored = {"deadline": {"*/started_at": [{"v": "2027-03-31", "c": 0.94, "x": "deadline@3", "m": "m", "r": "auto",
                                      "cr": REV}, {"c": 1.0}, {"v": "x", "c": "high"}], "_g": {"g": "d"}},
              "other": "junk"}
    claims = parse_extracted_claims(stored, "*/started_at")
    assert [c.value for c in claims] == ["2027-03-31"] and claims[0].extractor_version == 3
    assert parse_extracted_claims(None, "*/started_at") == []


@pytest.mark.parametrize(("definition", "verdict", "reason"), [
    (SOURCE_ONLY, _verdict(VerdictAction.REJECT, "x", key="jira-1/cf"), "only an extracted value"),
    (TEAM, _verdict(VerdictAction.REJECT, "x", key="*/other"), "another key"),
    (TEAM, _verdict(VerdictAction.CORRECT, None), "names a value"),
    (TEAM, _verdict(VerdictAction.CORRECT, "x", cr=REV), "every content revision"),
])
def test_a_verdict_the_key_cannot_take_is_refused(definition: AttributeDefinition, verdict: Verdict,
                                                  reason: str) -> None:
    with pytest.raises(InvalidVerdict, match=reason):
        check_verdict(verdict, definition)


def test_the_reference_store_replaces_a_correction_and_keeps_each_rejection() -> None:
    store = InMemoryGovernanceStore()

    async def run() -> None:
        await store.put_verdict(_verdict(VerdictAction.CORRECT, "A"))
        await store.put_verdict(_verdict(VerdictAction.CORRECT, "B"))
        await store.put_verdict(_verdict(VerdictAction.REJECT, "X"))
        await store.put_verdict(_verdict(VerdictAction.REJECT, "Y"))
        held = (await store.verdicts("org", ["r1", "r2"]))
        assert set(held) == {"r1"}
        assert [(v.action, v.value) for v in held["r1"]] == [
            (VerdictAction.CORRECT, "B"), (VerdictAction.REJECT, "X"), (VerdictAction.REJECT, "Y")]
        assert await store.withdraw("org", "r1", "*/team", VerdictAction.REJECT, "X")
        assert not await store.withdraw("org", "r1", "*/team", VerdictAction.REJECT, "X")
        assert await store.verdicts("other-org", ["r1"]) == {}

    asyncio.run(run())


def test_the_default_store_reads_nothing_and_refuses_a_write_rather_than_lose_it() -> None:
    store = NoGovernanceStore()
    assert asyncio.run(store.verdicts("org", ["r1"])) == {}
    with pytest.raises(GovernanceUnavailable):
        asyncio.run(store.put_verdict(_verdict(VerdictAction.REJECT, "x")))


@pytest.mark.parametrize("bad", [{"c": float("nan")}, {"c": float("inf")}, {"c": 10**309}, {"t": float("inf")}])
def test_a_claim_with_a_non_finite_or_overflowing_number_is_skipped_and_the_rest_still_parse(bad: dict) -> None:
    claims = parse_extracted_claims({"ex": {"k": [{"v": "bad", **bad}, {"v": "good", "c": 0.9}]}}, "k")
    assert [c.value for c in claims] == ["good"]


def _rejection(rev: str, value: str = "v") -> Verdict:
    return Verdict("o", "s", "k", VerdictAction.REJECT, value, "a", 1, content_rev=rev)


def test_a_rejection_scoped_to_a_content_revision_can_be_withdrawn() -> None:
    store = InMemoryGovernanceStore()
    for rev in ("rev1", "rev2", ""):
        asyncio.run(store.put_verdict(_rejection(rev)))
    asyncio.run(store.put_verdict(_rejection("rev1", "other")))
    assert asyncio.run(store.withdraw("o", "s", "k", VerdictAction.REJECT, "v", content_rev="rev1"))
    held = asyncio.run(store.verdicts("o", ["s"]))["s"]
    assert sorted((v.value, v.content_rev) for v in held) == [("other", "rev1"), ("v", ""), ("v", "rev2")]
    assert asyncio.run(store.withdraw("o", "s", "k", VerdictAction.REJECT, "v"))
    assert [(v.value, v.content_rev) for v in asyncio.run(store.verdicts("o", ["s"]))["s"]] == [("other", "rev1")]
    assert not asyncio.run(store.withdraw("o", "s", "k", VerdictAction.REJECT, "v"))
