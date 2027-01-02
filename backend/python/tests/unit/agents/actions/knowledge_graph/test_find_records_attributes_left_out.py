"""``find_records`` on attributes when the store left a source out of what it says the asker reaches: a holder check ends
where the sources that were read end, a reply given without running the query says that a source was not read, and a key
only such a source may hold answers as one that does not exist. The count of records an attribute does not apply to, and
the line that a source was not read, stand in one answer without contradicting each other."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops.entity_filters import SOURCES_LEFT_OUT_NOTE
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.record_query import attribute_refs, engine, policy
from tests.unit.agents.actions.knowledge_graph import (
    test_find_records_person_reference as people,
)
from tests.unit.agents.actions.knowledge_graph.test_find_records_person_reference import (
    ALICE,
    ALICE_TWO,
    NOT_RESOLVED,
    OWNERS,
    RELATED,
    _find,
)
from tests.unit.modules.retrieval.test_record_query_attributes import (
    CONTEXT,
    JIRA,
    _row,
)

if TYPE_CHECKING:
    from collections.abc import Callable

FAR = "far-1"
GAPS = {"a source read record by record": {"by_record_app_ids": frozenset({FAR})}, "more, without saying which": {"left_out": True}}
ABSENT = f"{JIRA}/customfield_nothing"
# A check that never ends would read on until the question's deadline, which the fixed clock of these tests never reaches.
SCANS = 12

_jira_writes_values = people._jira_writes_values
world = people.world


@pytest.fixture(autouse=True)
def _checks_end(monkeypatch: pytest.MonkeyPatch) -> None:
    scan, seen = ra.run_record_query, []

    async def counted(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(1)
        assert len(seen) <= SCANS, "the holder check reads on though nothing is left to read"
        return await scan(*args, **kwargs)

    monkeypatch.setattr(ra, "run_record_query", counted)


@pytest.fixture(params=GAPS.values(), ids=GAPS)
def leave_out(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Makes the store leave a source out from here on."""
    return lambda: monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=replace(CONTEXT, **request.param)))


def _reads_only(monkeypatch: pytest.MonkeyPatch, *records: str) -> None:
    async def admitted(_provider: object, _context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in records)

    for module in (engine, access_module, attribute_refs):
        monkeypatch.setattr(module, "admitted_node_ids", admitted)


@pytest.mark.parametrize("several", [False, True])
async def test_a_name_that_runs_no_query_says_that_a_source_was_left_out(
    world: dict[str, Any], leave_out: Callable[[], None], several: bool,
) -> None:
    world["matches"]["Alice Able"] = [ALICE, ALICE_TWO] if several else []
    asked = {"where": [{"field": OWNERS.key, "in": ["Alice Able"]}]}
    whole = await _find(world, **asked)
    assert whole[0] and (whole[1].startswith("Several people match") if several else whole[1] == NOT_RESOLVED.format(name="Alice Able"))
    leave_out()
    assert await _find(world, **asked) == (True, f"{whole[1]}\n{SOURCES_LEFT_OUT_NOTE}")


@pytest.mark.parametrize("asked", [
    {"where": [{"field": "KEY", "in": ["Zed Nobody"]}]},
    {"where": [{"field": "KEY", "missing": False}]},
    {"group_by": {"field": "KEY"}},
    {"where": [{"field": "KEY", "from": 3}]},
    {"describe": ["KEY"]},
], ids=["a name", "a value", "a grouping", "a misuse", "a description"])
async def test_a_key_held_by_no_record_read_answers_as_one_that_does_not_exist_and_says_what_is_missing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, leave_out: Callable[[], None], asked: dict[str, Any],
) -> None:
    """Only r004 is readable, which holds no attribute: no reply may tell a key in the catalog from a missing one."""
    _reads_only(monkeypatch, "r004")
    leave_out()

    def naming(key: str, part: Any) -> Any:  # noqa: ANN401
        if isinstance(part, dict):
            return {k: naming(key, v) for k, v in part.items()}
        if isinstance(part, list):
            return [naming(key, v) for v in part]
        return key if part == "KEY" else part

    ok, nothing = await _find(world, **naming(ABSENT, asked))
    assert nothing.count(SOURCES_LEFT_OUT_NOTE if not ok else policy.SOURCES_LEFT_OUT) == 1, nothing
    if "describe" not in asked:  # a name that is no key is looked up as the name of one
        assert await _find(world, **naming(OWNERS.key, asked)) == (ok, nothing.replace(ABSENT, OWNERS.key))
    else:
        ok, said = await _find(world, **naming(OWNERS.key, asked))
        assert not ok and said.count(SOURCES_LEFT_OUT_NOTE) == 1 and OWNERS.label not in said, said


async def test_a_name_of_no_attribute_is_said_only_of_the_sources_read(
    world: dict[str, Any], leave_out: Callable[[], None],
) -> None:
    leave_out()
    ok, text = await _find(world, describe=["Shipping"], limit=0)
    assert ok and 'No attribute named like "Shipping" in the sources that could be read.' in text, text
    assert "on records you can open." not in text and policy.SOURCES_LEFT_OUT in text


async def test_a_summary_of_an_attribute_is_a_least_number_only_where_more_may_hold_one(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key is of one source, so another that was not read holds no value of it."""
    _, whole = await _find(world, describe=[OWNERS.key], limit=0)
    assert ": 3 records you can open hold a value" in whole, whole
    for gap, said in (({"by_record_app_ids": frozenset({FAR})}, ": 3 records"), ({"left_out": True}, ": at least 3 records")):
        monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=replace(CONTEXT, **gap)))
        ok, text = await _find(world, describe=[OWNERS.key], limit=0)
        assert ok and f"{said} you can open hold a value" in text, text


OUTSIDE = "Not matched, because the attribute does not apply to the record"
NOT_READ = "Not counted: records an attribute does not apply to"


@pytest.mark.parametrize("where", [
    [{"not": {"field": RELATED.key, "missing": False}}],
    [{"any_of": [{"field": RELATED.key, "missing": False}, {"field": OWNERS.key, "missing": False}]}],
], ids=["a negation", "one of two"])
async def test_the_records_an_attribute_does_not_apply_to_are_counted_beside_a_source_left_out(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, leave_out: Callable[[], None], where: list[dict[str, Any]],
) -> None:
    """Those records are of the sources that were read, so the same number is said; the total is a least number, and no line
    says that what was read is all there is."""
    world["provider"].rows.append(_row(5, None, connector="zd"))
    _reads_only(monkeypatch, "r001", "r002", "r003", "r004", "r005")
    _, whole = await _find(world, where=where, limit=0)
    leave_out()
    ok, text = await _find(world, where=where, limit=0)
    assert ok and policy.SOURCES_LEFT_OUT in text and policy.SOURCES_LEFT_OUT not in whole, text
    assert "(exact)" not in text

    def told(answer: str) -> list[str]:
        return [line for line in answer.splitlines() if line.startswith((OUTSIDE, NOT_READ))]

    assert told(whole) and told(text) == told(whole), (whole, text)


async def test_a_source_that_cannot_hold_the_key_leaves_nothing_out(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A condition that must hold reads the key's own source alone, so one of another source that was not read takes nothing
    from the count."""
    where = [{"field": OWNERS.key, "in": ["alice"]}]
    whole = await _find(world, where=where, limit=5)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=replace(CONTEXT, by_record_app_ids=frozenset({FAR}))))
    assert await _find(world, where=where, limit=5) == whole
