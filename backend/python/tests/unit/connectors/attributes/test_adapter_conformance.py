"""Every connector attribute adapter passes the conformance suite, and the suite fails each broken adapter."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import FieldSpec
from app.connectors.core.attributes.visibility import field_visibility, hidden_from
from app.modules.attributes import keys
from app.modules.attributes.definition import AttributeType, Visibility
from tests.unit.connectors.attributes.cases import CASES
from tests.unit.connectors.attributes.conformance import CHECKS
from tests.unit.connectors.attributes.fakes import (
    BROKEN,
    END_USER,
    STAFF,
    FakeTicketsSource,
    TypesMultiselectAsNumber,
    fake_case,
)

APP = Path(__file__).resolve().parents[4] / "app"
KIT = APP / "connectors" / "core" / "attributes"
SHARED = (KIT, APP / "modules" / "attributes")
BASE_CLASS = "AttributeSource"
#: Names an adapter module may not use: they write shared or org keys, a cross-source mirror edge (``alternate_of``,
#: formerly ``same_as``), activate mappings or bypass the kit's writers.
FORBIDDEN_IN_ADAPTERS = frozenset({
    "core_keys", "core_key", "pack_key", "org_key", "ANY_SOURCE", "ORG_SCOPE", "write_claims", "compare_and_set_nodes",
    "write_chunk", "GenerationalCatalogStore", "save_scope", "CoverageStore", "same_as", "SAME_AS",
    "alternate_of", "ALTERNATE_OF",
})


@pytest.mark.parametrize("check", sorted(CHECKS))
@pytest.mark.parametrize("case", sorted(CASES))
def test_every_adapter_passes_every_check(case: str, check: str) -> None:
    CHECKS[check](CASES[case])


@pytest.mark.parametrize("check", sorted(BROKEN))
def test_the_suite_fails_an_adapter_broken_against_that_check(check: str) -> None:
    case = fake_case(BROKEN[check](), name=f"broken-{check}")
    with pytest.raises(AssertionError):
        CHECKS[check](case)


def test_the_suite_fails_an_adapter_whose_list_is_not_a_list_of_its_declared_type() -> None:
    # The record index skips such a list whole rather than reading it as unreadable items, so the check must count it.
    with pytest.raises(AssertionError, match="not readable as its declared type"):
        CHECKS["values_readable_as_declared"](fake_case(TypesMultiselectAsNumber(), name="broken-multiselect"))


def test_the_suite_fails_an_adapter_whose_number_list_holds_one_text_item() -> None:
    class MixedNumbers(TypesMultiselectAsNumber):
        def record_fields(self, record: dict) -> dict:
            fields = super().record_fields(record)
            return {**fields, "105": [3, "lots", 5]} if "105" in fields else fields

    with pytest.raises(AssertionError, match="not readable as its declared type"):
        CHECKS["values_readable_as_declared"](fake_case(MixedNumbers(), name="broken-mixed-numbers"))


def test_every_check_has_a_broken_adapter_or_cannot_be_broken_through_the_kit() -> None:
    # Keys, origins, claim methods, coverage, the catalog save and the unreadable marker are written only by the kit: an
    # adapter has no way to get them wrong.
    unbreakable = {"source_scoped_only", "coverage_for_every_key", "heals_after_a_v1_write", "unreadable_never_reads_empty",
                   "retype_reads_unknown_until_read_again"}
    assert set(BROKEN) | unbreakable == set(CHECKS)


def test_a_field_id_shaped_like_a_shared_key_stays_under_the_connector() -> None:
    class Sneaky(FakeTicketsSource):
        def field_id(self, raw: dict) -> str:
            return "*/severity" if raw.get("id") == 104 else super().field_id(raw)

    found = AttributeKit(Sneaky(), "conn-fake-1", "FAKE").definitions(fake_case().definitions)
    sneaky = next(d for d in found.definitions if d.label == "Tier")
    assert sneaky.key == "conn-fake-1/%2A%2Fseverity"
    assert keys.parse_key(sneaky.key).scope == "conn-fake-1"


@pytest.mark.parametrize(("audiences", "expected"), [
    (frozenset({STAFF, END_USER}), Visibility.RECORD),
    (frozenset({STAFF, END_USER, "auditor"}), Visibility.RECORD),
    (frozenset({STAFF}), Visibility.RESTRICTED),
    (frozenset(), Visibility.RESTRICTED),
    (None, Visibility.RESTRICTED),
])
def test_a_field_is_open_only_when_the_source_shows_it_to_every_reader_of_the_record(
        audiences: frozenset[str] | None, expected: Visibility) -> None:
    spec = FieldSpec("1", "F", AttributeType.KEYWORD, audiences=audiences)
    assert field_visibility(spec, frozenset({STAFF, END_USER})) is expected
    assert field_visibility(spec, frozenset()) is Visibility.RESTRICTED, "a source that names no reader opens nothing"


def test_a_field_whose_audience_is_unknown_is_hidden_from_every_reader() -> None:
    spec = FieldSpec("1", "F", AttributeType.KEYWORD, audiences=None)
    assert hidden_from(spec, frozenset({STAFF, END_USER})) == {STAFF, END_USER}


# ---------------------------------------------------------------- guards over the code

def _modules(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _adapter_classes(tree: ast.AST) -> list[str]:
    return [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)
            and any((isinstance(b, ast.Name) and b.id == BASE_CLASS)
                    or (isinstance(b, ast.Attribute) and b.attr == BASE_CLASS) for b in n.bases)]


def _adapter_modules() -> dict[Path, list[str]]:
    found: dict[Path, list[str]] = {}
    for path in _modules(APP):
        if path.is_relative_to(KIT):
            continue
        text = path.read_text(encoding="utf-8")
        if BASE_CLASS not in text:
            continue
        classes = _adapter_classes(ast.parse(text))
        if classes:
            found[path] = classes
    return found


def forbidden_names(text: str) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_IN_ADAPTERS:
            out.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IN_ADAPTERS:
            out.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            out.update(part for name in names for part in name.split(".") if part in FORBIDDEN_IN_ADAPTERS)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lower() in ("same_as", "alternate_of"):
            out.add(node.value)
    return out


def connector_branches(text: str) -> set[str]:
    names = {c.name for c in Connectors}
    values = {c.value for c in Connectors}
    out: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name) and node.id == "Connectors":
            out.add("Connectors")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "Connectors" \
                and node.attr in names:
            out.add(f"Connectors.{node.attr}")
        elif isinstance(node, ast.Compare):
            for side in (node.left, *node.comparators):
                if isinstance(side, ast.Constant) and side.value in values:
                    out.add(repr(side.value))
    return out


def test_every_adapter_in_the_app_has_a_conformance_case() -> None:
    adapters = {name for classes in _adapter_modules().values() for name in classes}
    assert adapters, "no adapter found: the scan is broken"
    assert adapters <= set(CASES), f"adapters with no conformance case: {sorted(adapters - set(CASES))}"


def test_no_adapter_module_writes_a_shared_name_or_bypasses_the_kit() -> None:
    offenders = {str(p.relative_to(APP)): sorted(forbidden_names(p.read_text(encoding="utf-8")))
                 for p in _adapter_modules()}
    assert not {p: names for p, names in offenders.items() if names}


def test_the_adapter_guard_catches_a_planted_shared_key() -> None:
    planted = "from app.modules.attributes.keys import core_key\nKEY = core_key('severity')\nREL = 'same_as'\nALT = 'alternate_of'\n"
    assert forbidden_names(planted) == {"core_key", "same_as", "alternate_of"}


def test_the_kit_and_the_attribute_engine_hold_no_connector_branch() -> None:
    offenders = {str(p.relative_to(APP)): sorted(found) for root in SHARED for p in _modules(root)
                 if (found := connector_branches(p.read_text(encoding="utf-8")))}
    assert not offenders


def test_the_connector_branch_guard_catches_a_planted_branch() -> None:
    planted = "def f(d):\n    if d.connector_name == 'JIRA':\n        return 1\n    return Connectors.SLACK\n"
    assert connector_branches(planted) == {"'JIRA'", "Connectors", "Connectors.SLACK"}


def test_the_fake_covers_people_and_references_with_a_restricted_people_key() -> None:
    case = fake_case()
    found = {d.key.rpartition("/")[2]: d for d in case.kit.definitions(case.definitions).definitions}
    assert (found["110"].type, found["110"].cardinality.value) == (AttributeType.PERSON, "many")
    assert (found["111"].type, found["111"].cardinality.value) == (AttributeType.REFERENCE, "many")
    assert found["112"].type is AttributeType.PERSON and found["112"].fails_closed
    assert "112" in case.hidden[END_USER]


def test_the_suite_fails_an_adapter_that_stores_a_bare_account_id() -> None:
    """A person value is an account in its stored form: a bare id is no value of the type."""

    class StoresBareAccount(FakeTicketsSource):
        def plain_value(self, raw: object) -> object:
            return str(raw["user_id"]) if isinstance(raw, dict) and raw.get("user_id") else super().plain_value(raw)

    with pytest.raises(AssertionError, match="not readable as its declared type"):
        CHECKS["values_readable_as_declared"](fake_case(StoresBareAccount(), name="broken-bare-account"))
