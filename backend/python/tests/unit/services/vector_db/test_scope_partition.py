"""The three sets one predicate builder makes of a scope filter: admitted by a stamp, hidden by a stamp, undecided. For every filter and
every point exactly one holds, the first is the plain filter, and a point the plain filter cannot read (a pending root, a blocked container) is
undecided, never hidden: hiding it would make a count short."""

from __future__ import annotations

from dataclasses import replace

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.vector_db import scope_expr as sx
from app.services.vector_db.filters import ScopeFilter

IDS = ("a", "b", "c", "d")
CONNECTORS = ("c1", "c2", "c3")
STAMPS = ("container", "union", "intersection", "override", "legacy", "other")
VERSION, GENERATION = 6, 3

ids = st.frozensets(st.sampled_from(IDS))
connectors = st.frozensets(st.sampled_from(CONNECTORS))


@st.composite
def filters(draw: st.DrawFn) -> ScopeFilter:
    return ScopeFilter(current=draw(connectors), open_apps=draw(connectors), readable_groups=draw(ids), readable_scopes=draw(ids),
                       excluded=draw(ids), version=VERSION, generation=draw(st.sampled_from((GENERATION, -1))), pending=draw(ids),
                       blocked=draw(connectors), defer=draw(st.booleans()))


@st.composite
def payloads(draw: st.DrawFn) -> dict:
    out: dict = {}
    for key, values in (("connectorIds", CONNECTORS), ("recordGroupIds", IDS), ("rootRecordGroupIds", IDS), ("pathIds", IDS), ("aclScope", IDS)):
        if draw(st.booleans()) or key == "connectorIds":
            out[key] = sorted(draw(st.frozensets(st.sampled_from(values))))
    if draw(st.integers(0, 4)):
        out["scopeStamp"] = draw(st.sampled_from(STAMPS))
    if draw(st.integers(0, 4)):
        out["scopeFieldsVersion"] = draw(st.sampled_from((VERSION, VERSION - 1, "6")))
    if draw(st.integers(0, 4)):
        out["scopeGeneration"] = draw(st.sampled_from((GENERATION, GENERATION + 1)))
    return out


@settings(max_examples=3000, deadline=None)
@given(filters(), payloads())
def test_the_three_sets_cover_every_point_exactly_once(flt: ScopeFilter, payload: dict) -> None:
    sets = [sx.evaluate(node, payload) for node in (sx.stamp_admits(flt), sx.stamp_hides(flt), sx.undecided(flt))]
    assert sum(sets) == 1, (sets, flt, payload)


@settings(max_examples=2000, deadline=None)
@given(filters(), payloads())
def test_the_admitted_set_is_the_plain_filter_and_the_query_is_admitted_or_undecided(flt: ScopeFilter, payload: dict) -> None:
    plain = replace(flt, defer=False)
    assert sx.evaluate(sx.stamp_admits(flt), payload) == sx.evaluate(sx.admits(plain), payload)
    assert sx.evaluate(sx.candidates(flt), payload) == (sx.evaluate(sx.stamp_admits(flt), payload) or sx.evaluate(sx.undecided(flt), payload))
    if not flt.trusts_nothing:      # the deferring filter's left-over points are a part of the undecided ones
        deferring = replace(flt, defer=True)
        if sx.evaluate(sx.admits(deferring), payload) and not sx.evaluate(sx.stamp_admits(flt), payload):
            assert sx.evaluate(sx.undecided(flt), payload)


def test_a_trusted_point_under_a_pending_root_or_in_a_blocked_container_is_undecided_not_hidden() -> None:
    flt = ScopeFilter(current=frozenset({"c1"}), readable_groups=frozenset({"a"}), version=VERSION, generation=GENERATION,
                      pending=frozenset({"p"}), blocked=frozenset({"c1"}))
    trusted = {"scopeFieldsVersion": VERSION, "scopeGeneration": GENERATION, "connectorIds": ["c1"]}
    container = {**trusted, "scopeStamp": "container", "recordGroupIds": ["zz"]}
    under_root = {**trusted, "scopeStamp": "union", "pathIds": ["p"], "aclScope": []}
    for point in (container, under_root):
        assert sx.evaluate(sx.undecided(flt), point)
        assert not sx.evaluate(sx.stamp_hides(flt), point)
    assert sx.evaluate(sx.stamp_hides(flt), {**trusted, "scopeStamp": "union", "pathIds": ["q"], "aclScope": []})


def test_a_filter_that_trusts_nothing_leaves_every_point_undecided() -> None:
    flt = ScopeFilter(current=frozenset({"c1"}), version=VERSION, generation=-1)
    assert sx.undecided(flt) == sx.TRUE and sx.stamp_admits(flt) == sx.FALSE and sx.stamp_hides(flt) == sx.FALSE
