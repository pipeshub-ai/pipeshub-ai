"""The published domain-pack contract: its public surface, and the example pack meeting it."""

from __future__ import annotations

import ast
import asyncio
import inspect
from typing import TYPE_CHECKING

import pytest

from app.modules.record_index import pack_api, packs
from app.modules.record_index.pack_api import (
    ANY_SOURCE,
    DOMAIN_PACK_CONTRACT_VERSION,
    DomainPack,
    IncompatiblePack,
    KindRule,
    check_pack,
)
from examples.domain_packs import support_desk

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: The public surface. Changing it is a contract change: additive within a major, and recorded in docs/domain-packs.md.
PUBLIC_API = [
    "ANY_SOURCE", "DOMAIN_PACK_CONTRACT_VERSION", "AttributeDefinition", "AttributeType", "DomainPack", "GraphView",
    "IncompatiblePack", "KindRule", "RelationshipResolver", "Visibility", "check_pack", "pack_attribute",
]


def test_the_public_surface_is_exactly_what_is_published() -> None:
    assert sorted(pack_api.__all__) == sorted(PUBLIC_API)
    assert all(hasattr(pack_api, name) for name in pack_api.__all__)
    assert set(packs.__all__) == {"PackRegistry", "load_packs", "pack_registry", "reset_pack_registry"}


def test_the_example_pack_meets_the_contract() -> None:
    pack = support_desk.pack()
    assert isinstance(pack, DomainPack)
    assert check_pack(pack) == []
    registry = packs.PackRegistry()
    registry.register(pack)
    assert registry.packs() == [pack]
    assert registry.field_aliases() == {"urgency": "priority"}


def test_the_example_uses_only_the_public_api() -> None:
    tree = ast.parse(inspect.getsource(support_desk))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    app_modules = {m for m in imported if m.startswith("app")}
    assert app_modules == {"app.modules.record_index.pack_api"}
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "app.modules.record_index.pack_api"
             for a in n.names}
    assert names <= set(PUBLIC_API)


def test_the_example_attributes_and_kinds_read_as_the_core_expects() -> None:
    pack = support_desk.pack()
    keys = {a.key: a for a in pack.attributes("org")}
    assert set(keys) == {"*/first_response_hours", "*/escalation_level"}
    assert all(a.connector_id == ANY_SOURCE and a.origin == "pack:support_desk" for a in keys.values())
    assert pack.kinds("org", "ZENDESK", "z1") == [KindRule("support_case", record_types={"TICKET"})]
    assert pack.kinds("org", "SALESFORCE", "s1") == [KindRule("support_case", record_types={"CASE"})]
    assert pack.kinds("org", "SLACK", "s2") == []


class _View:
    """What the core hands a resolver: only records the asker may read."""

    def __init__(self, links: Mapping[str, set[str]], readable: set[str]) -> None:
        self._links, self._readable = links, readable

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str] = ()) -> dict[str, frozenset[str]]:
        return {r: frozenset(self._links.get(r, set()) & self._readable) for r in record_ids if r in self._readable}

    async def children(self, record_ids: Sequence[str]) -> dict[str, frozenset[str]]:
        return {}


def test_the_example_relation_reads_through_the_view_and_so_never_past_what_the_asker_reads() -> None:
    resolver = support_desk.pack().resolvers()["support_desk.escalated_to"]
    view = _View({"case-1": {"bug-7", "secret-9"}}, readable={"case-1", "bug-7"})
    assert asyncio.run(resolver.resolve(["case-1"], view)) == {"bug-7"}


class _Broken:
    name = "Bad Name"
    contract_version = "2.0"

    def attributes(self, org_id: str) -> list[object]:
        from app.modules.record_index.pack_api import AttributeDefinition, AttributeType

        return [AttributeDefinition(key="jira-1/x", label="X", type=AttributeType.NUMBER, connector_name="JIRA",
                                    connector_id="jira-1"), "nonsense"]

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[object]:
        return ["not a rule"]

    def resolvers(self) -> dict[str, object]:
        return {"other.relation": object()}

    def field_aliases(self) -> dict[object, str]:
        return {"Not Snake": "status", "points": "story_points"}

    def record_type_aliases(self) -> dict[str, str]:
        return {"ISSUE": "NOT_A_TYPE"}


def test_a_pack_that_breaks_the_contract_gets_every_reason() -> None:
    problems = check_pack(_Broken())
    joined = " | ".join(problems)
    for expected in ("targets contract 2.0", "not lower_snake_case", "scoped to 'jira-1'", "origin 'connector'",
                     "not AttributeDefinition", "not KindRule", "is not named", "not a RelationshipResolver",
                     "'Not Snake' is not lower_snake_case", "'story_points', which is not a core field",
                     "'NOT_A_TYPE', which is not a core record type"):
        assert expected in joined, expected
    with pytest.raises(IncompatiblePack, match="targets contract 2.0"):
        packs.PackRegistry().register(_Broken())  # type: ignore[arg-type]


class _OldKinds:
    """A pack written against the two-argument kinds of an earlier draft."""

    name = "old_kinds"
    contract_version = DOMAIN_PACK_CONTRACT_VERSION

    def attributes(self, org_id: str) -> list[object]:
        return []

    def kinds(self, connector_name: str, connector_id: str) -> list[object]:
        return []

    def resolvers(self) -> dict[str, object]:
        return {}


def test_kinds_is_asked_for_each_org_and_a_pack_without_the_org_argument_is_refused() -> None:
    assert check_pack(_OldKinds()) == [
        "kinds(org_id, connector_name, connector_id) raised TypeError: "
        "_OldKinds.kinds() takes 3 positional arguments but 4 were given"]


@pytest.mark.parametrize("version,ok", [(DOMAIN_PACK_CONTRACT_VERSION, True), ("1.7", True), ("2.0", False),
                                        ("1", False), ("one", False)])
def test_a_minor_version_is_accepted_and_another_major_refused(version: str, ok: bool) -> None:
    pack = support_desk.pack()
    pack.contract_version = version
    assert (check_pack(pack) == []) is ok
