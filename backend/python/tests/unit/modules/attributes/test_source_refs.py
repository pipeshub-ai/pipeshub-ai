"""PERSON and REFERENCE values have one stored form each, built and read only by ``source_refs``."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.modules.attributes import source_refs
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
)
from app.modules.attributes.resolver import (
    ResolvedState,
    canonical_claim_value,
    resolve,
)

APP = Path(__file__).resolve().parents[4] / "app"
#: Where attribute values are written, read or shown. Other folders use ``u:`` / ``e:`` / ``x:`` for their own ids (the
#: permission scope tokens, graph view edge ids), which are another namespace and are never compared with these.
VALUE_PATHS = ("modules/attributes", "modules/record_index", "modules/retrieval", "connectors/core/attributes",
               "connectors/sources", "agents/actions/knowledge_graph")
_PREFIXES = ("u:", "e:", "x:")
#: Strings that share a prefix and are no attribute value: a digest part of a walk policy.
NOT_VALUES = {"connectors/sources/gitlab/walk_state.py"}


def test_an_account_a_record_and_an_address_each_have_one_form() -> None:
    assert source_refs.account("5f1c-AB") == "u:5f1c-AB"
    assert source_refs.record("PAGE-9") == "x:PAGE-9"
    assert source_refs.address("Ann <Ann@Example.COM>") == "e:ann@example.com"
    assert source_refs.address("not an address") is None
    # The id is kept exactly: it is compared with the graph's copy by equality.
    assert source_refs.parse("u:5f1c-AB") == source_refs.SourceRef(source_refs.RefKind.ACCOUNT, "5f1c-AB")
    assert source_refs.parse("x:a:b") == source_refs.SourceRef(source_refs.RefKind.RECORD, "a:b")


@pytest.mark.parametrize("bad", ["", " ", " id", "id "])
def test_a_blank_id_or_one_with_outer_blanks_has_no_form(bad: str) -> None:
    with pytest.raises(source_refs.InvalidRef):
        source_refs.account(bad)
    with pytest.raises(source_refs.InvalidRef):
        source_refs.record(bad)


@pytest.mark.parametrize("value", ["5f1c", "u:", "g:team", "e:Ann@Example.com", "e:nobody", "q:1", {"$unreadable": "cut"},
                                   7, None])
def test_anything_else_is_no_form(value: object) -> None:
    assert source_refs.parse(value) is None


def _person(cardinality: Cardinality = Cardinality.MANY) -> AttributeDefinition:
    return AttributeDefinition(key="c1/people", label="People", type=AttributeType.PERSON, connector_name="NOTION",
                               connector_id="c1", cardinality=cardinality)


def test_a_person_value_is_one_only_in_its_form_and_a_bare_id_is_unknown_never_a_value() -> None:
    person = _person()
    assert canonical_claim_value(person, ["u:a", "e:ann@example.com"]) == frozenset({"u:a", "e:ann@example.com"})
    assert canonical_claim_value(person, ["u:a", "x:page"]) is None
    assert resolve(person, connector_value=["u:a", "a-bare-id"]).state is ResolvedState.UNKNOWN
    reference = AttributeDefinition(key="c1/rel", label="Related", type=AttributeType.REFERENCE,
                                    connector_name="NOTION", connector_id="c1", cardinality=Cardinality.MANY)
    assert canonical_claim_value(reference, ["x:p1", "x:p2"]) == frozenset({"x:p1", "x:p2"})
    assert canonical_claim_value(reference, ["u:a"]) is None


def test_a_bot_account_is_stored_as_given() -> None:
    """Whether an account is a person is decided when asked, never when stored."""
    assert source_refs.account("bot-7") == "u:bot-7"
    assert resolve(_person(), connector_value=["u:bot-7"]).value == frozenset({"u:bot-7"})


def _hand_built(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(_PREFIXES):
            found.add(node.lineno)
        elif isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant) \
                and str(node.values[0].value).startswith(_PREFIXES):
            found.add(node.lineno)
    return sorted(found)


def test_no_code_builds_or_splits_a_form_by_hand() -> None:
    own = APP / "modules/attributes/source_refs.py"
    offenders = {}
    for folder in VALUE_PATHS:
        for path in sorted((APP / folder).rglob("*.py")):
            if path == own or str(path.relative_to(APP)) in NOT_VALUES:
                continue
            if lines := _hand_built(path):
                offenders[str(path.relative_to(APP))] = lines
    assert offenders == {}, f"build and read u:/e:/x: values with app.modules.attributes.source_refs: {offenders}"


def test_the_guard_sees_a_hand_built_form(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text('a = f"u:{sid}"\nb = value.startswith("x:")\nc = "e:" + address\n', encoding="utf-8")
    assert _hand_built(sample) == [1, 2, 3]
