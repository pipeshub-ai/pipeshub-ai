"""The domain-pack contract (``app.modules.record_index.packs``): versioned registration, aliases and loading."""

from __future__ import annotations

import ast
import inspect
import logging
import sys
import types
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from app.modules.record_index import packs
from app.modules.record_index.catalog import (
    ANY_SOURCE,
    AttributeDefinition,
    AttributeType,
)
from app.modules.record_index.packs import (
    DOMAIN_PACK_CONTRACT_VERSION,
    SUPPORTED_CONTRACT_MAJORS,
    IncompatiblePack,
    KindRule,
    PackRegistry,
)
from app.modules.retrieval import record_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence


class _Resolver:
    async def resolve(self, record_ids: Sequence[str], graph: object) -> set[str]:
        return set(record_ids)


@dataclass
class _Pack:
    name: str = "legal"
    contract_version: str = DOMAIN_PACK_CONTRACT_VERSION
    relations: dict[str, _Resolver] | None = None
    fields: dict[str, str] = field(default_factory=dict)
    types: dict[str, str] = field(default_factory=dict)
    asked: list[tuple[str, str, str]] = field(default_factory=list)

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        return [AttributeDefinition(key="*/matter_phase", label="Matter phase", type=AttributeType.KEYWORD,
                                    connector_name="", connector_id=ANY_SOURCE, origin=f"pack:{self.name}")]

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        self.asked.append((org_id, connector_name, connector_id))
        return [KindRule("matter", record_types={"CASE"})] if connector_name == "SALESFORCE" else []

    def resolvers(self) -> Mapping[str, _Resolver]:
        return self.relations if self.relations is not None else {f"{self.name}.matter_of": _Resolver()}

    def field_aliases(self) -> dict[str, str]:
        return self.fields

    def record_type_aliases(self) -> dict[str, str]:
        return self.types


def test_a_pack_contributes_attributes_kinds_and_relations() -> None:
    registry = PackRegistry()
    pack = _Pack()
    registry.register(pack)
    assert [a.key for a in registry.attributes("org")] == ["*/matter_phase"]
    assert registry.kinds("org-1", "SALESFORCE", "sf-1") == [KindRule("matter", record_types={"CASE"})]
    assert registry.kinds("org-1", "JIRA", "jira-1") == []
    assert pack.asked[-2:] == [("org-1", "SALESFORCE", "sf-1"), ("org-1", "JIRA", "jira-1")]
    assert registry.resolver("legal.matter_of") is not None and registry.resolver("nope") is None


def test_two_packs_cannot_share_a_name_and_a_relation_is_named_by_its_pack() -> None:
    registry = PackRegistry()
    registry.register(_Pack())
    with pytest.raises(IncompatiblePack, match="already registered"):
        registry.register(_Pack())
    with pytest.raises(IncompatiblePack, match="is not named 'sales.<relation>'"):
        registry.register(_Pack(name="sales", relations={"legal.matter_of": _Resolver()}))


def test_something_that_is_not_a_pack_is_refused() -> None:
    with pytest.raises(IncompatiblePack, match="does not implement"):
        PackRegistry().register(object())  # type: ignore[arg-type]


class _Raising(_Pack):
    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        if org_id == "contract-check":
            return []
        raise RuntimeError("pack bug")


def test_a_pack_that_raises_while_answering_contributes_nothing_and_the_others_still_answer(caplog) -> None:
    registry = PackRegistry()
    registry.register(_Raising(name="broken"))
    registry.register(_Pack(name="sales"))
    with caplog.at_level(logging.ERROR, logger=packs.__name__):
        assert registry.kinds("org-1", "SALESFORCE", "sf-1") == [KindRule("matter", record_types={"CASE"})]
    assert "domain pack broken: kinds() failed (RuntimeError)" in caplog.text
    assert "pack bug" not in caplog.text


class _RaisingResolvers(_Pack):
    def resolvers(self) -> Mapping[str, _Resolver]:
        raise RuntimeError("pack bug")


def test_a_pack_whose_resolvers_raise_is_refused_not_raised() -> None:
    with pytest.raises(IncompatiblePack, match=r"resolvers\(\) raised RuntimeError"):
        PackRegistry().register(_RaisingResolvers(name="broken"))


def test_a_registered_pack_whose_resolvers_start_raising_resolves_nothing_and_the_others_still_do(caplog) -> None:
    flaky = _Pack(name="flaky", relations={"flaky.part_of": _Resolver()})
    registry = PackRegistry()
    registry.register(flaky)
    registry.register(_Pack(name="sales"))
    flaky.resolvers = lambda: (_ for _ in ()).throw(RuntimeError("pack bug"))  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger=packs.__name__):
        assert registry.resolver("flaky.part_of") is None
        assert registry.resolver("sales.matter_of") is not None
    assert "domain pack flaky: resolvers() failed (RuntimeError)" in caplog.text


# --- Versions: a fixed table per release, never a date ------------------------------------------------------------


def test_the_supported_majors_are_pinned() -> None:
    assert dict(SUPPORTED_CONTRACT_MAJORS) == {"1": "current"}
    assert DOMAIN_PACK_CONTRACT_VERSION.split(".")[0] in SUPPORTED_CONTRACT_MAJORS


def test_the_table_cannot_be_changed_at_run_time() -> None:
    with pytest.raises(TypeError):
        SUPPORTED_CONTRACT_MAJORS["0"] = "deprecated"  # type: ignore[index]


TABLE = {"2": "current", "1": "deprecated"}


def test_a_current_major_loads_silently(caplog) -> None:
    registry = PackRegistry(supported_majors=TABLE)
    with caplog.at_level(logging.WARNING, logger=packs.__name__):
        registry.register(_Pack(contract_version="2.3"))
    assert [p.name for p in registry.packs()] == ["legal"]
    assert caplog.records == []


def test_a_deprecated_major_loads_with_one_warning_naming_the_pack_and_version(caplog) -> None:
    registry = PackRegistry(supported_majors=TABLE)
    with caplog.at_level(logging.WARNING, logger=packs.__name__):
        registry.register(_Pack(contract_version="1.4"))
        registry.kinds("org", "SALESFORCE", "sf-1")
    assert [p.name for p in registry.packs()] == ["legal"]
    assert [r.getMessage() for r in caplog.records] == [
        "domain pack legal targets contract 1.4, deprecated; support ends 12 months after contract 2.0 shipped, "
        "see docs/domain-packs.md"]


@pytest.mark.parametrize("version", ["3.0", "0.9"])
def test_a_major_outside_the_table_is_refused_naming_the_version_and_the_supported_majors(version: str) -> None:
    with pytest.raises(IncompatiblePack, match=rf"targets contract {version}, .*\(majors 1, 2\)"):
        PackRegistry(supported_majors=TABLE).register(_Pack(contract_version=version))


@pytest.mark.parametrize("version", ["1", "one", "1.0.0", ""])
def test_a_version_that_is_not_major_minor_is_refused(version: str) -> None:
    with pytest.raises(IncompatiblePack, match="is not major.minor"):
        PackRegistry().register(_Pack(contract_version=version))


def test_the_contract_reads_no_clock() -> None:
    tree = ast.parse(inspect.getsource(packs))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not imported & {"datetime", "time", "calendar", "zoneinfo"}


# --- Aliases: the core wins, and a shared alias is dropped for both --------------------------------------------------


def test_a_pack_alias_of_a_core_field_and_record_type_is_used() -> None:
    registry = PackRegistry()
    registry.register(_Pack(fields={"urgency": "priority"}, types={"MATTER": "CASE"}))
    assert registry.field_aliases() == {"urgency": "priority"}
    assert registry.record_type_aliases() == {"MATTER": "CASE"}


def test_an_alias_to_something_that_is_not_core_refuses_the_pack() -> None:
    with pytest.raises(IncompatiblePack, match="'points' to 'story_points', which is not a core field"):
        PackRegistry().register(_Pack(fields={"points": "story_points"}))
    with pytest.raises(IncompatiblePack, match="'MATTER' to 'MATTER_FILE', which is not a core record type"):
        PackRegistry().register(_Pack(types={"MATTER": "MATTER_FILE"}))


def test_an_alias_that_is_a_core_name_is_ignored_with_one_warning_and_the_pack_loads(caplog) -> None:
    registry = PackRegistry()
    with caplog.at_level(logging.WARNING, logger=packs.__name__):
        registry.register(_Pack(fields={"status": "priority", "urgency": "priority"}, types={"TICKET": "CASE"}))
        for _ in range(3):
            assert registry.field_aliases() == {"urgency": "priority"}
            assert registry.record_type_aliases() == {}
    assert [p.name for p in registry.packs()] == ["legal"]
    assert [r.getMessage() for r in caplog.records] == [
        "domain pack alias 'status' from legal is a core name; the core's meaning is kept and the alias ignored",
        "domain pack alias 'TICKET' from legal is a core name; the core's meaning is kept and the alias ignored",
    ]


def test_a_core_alias_added_by_a_later_release_wins_and_the_pack_stays_loaded(monkeypatch, caplog) -> None:
    registry = PackRegistry()
    registry.register(_Pack(fields={"urgency": "priority"}, types={"MATTER": "CASE"}))
    assert registry.field_aliases() == {"urgency": "priority"}
    monkeypatch.setattr(record_fields, "FIELD_ALIASES", {"urgency": "priority"})
    monkeypatch.setattr(record_fields, "RECORD_TYPE_ALIASES", {"MATTER": "CASE"})
    with caplog.at_level(logging.WARNING, logger=packs.__name__):
        assert registry.field_aliases() == {}
        assert registry.record_type_aliases() == {}
    assert [p.name for p in registry.packs()] == ["legal"]
    assert len(caplog.records) == 2


def test_an_alias_two_packs_claim_is_ignored_for_both_whatever_the_load_order(caplog) -> None:
    for order in (("legal", "sales"), ("sales", "legal")):
        caplog.clear()
        registry = PackRegistry()
        with caplog.at_level(logging.WARNING, logger=packs.__name__):
            for name in order:
                registry.register(_Pack(name=name, fields={"urgency": "priority", f"{name}_due": "due"}))
            aliases = registry.field_aliases()
        assert aliases == {"legal_due": "due", "sales_due": "due"}
        assert [p.name for p in registry.packs()] == list(order)
        assert [r.getMessage() for r in caplog.records] == [
            "domain pack alias 'urgency' is claimed by legal, sales; it is ignored for all of them"]


def test_a_pack_without_alias_members_has_none() -> None:
    class _Plain:
        name = "plain"
        contract_version = DOMAIN_PACK_CONTRACT_VERSION

        def attributes(self, org_id: str) -> list[object]:
            return []

        def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[object]:
            return []

        def resolvers(self) -> dict[str, object]:
            return {}

    registry = PackRegistry()
    registry.register(_Plain())  # type: ignore[arg-type]
    assert registry.field_aliases() == {} and registry.record_type_aliases() == {}


# --- Loading through the extension hook ---------------------------------------------------------------------------


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[object], None]]:
    from app import edition_config

    def set_hook(value: object) -> None:
        monkeypatch.setattr(edition_config, "domain_packs", value, raising=False)

    packs.reset_pack_registry()
    yield set_hook
    packs.reset_pack_registry()


def test_without_an_extension_hook_no_pack_is_loaded(hook) -> None:
    hook(None)
    assert packs.load_packs().packs() == []


def test_a_callable_hook_loads_its_packs_and_a_refused_one_is_left_out(hook) -> None:
    hook(lambda: [_Pack(contract_version="9.0"), _Pack(name="sales")])
    assert [p.name for p in packs.load_packs().packs()] == ["sales"]


def test_one_pack_that_raises_while_it_is_checked_never_takes_the_others_down(hook) -> None:
    class _NameRaises(_Pack):
        @property
        def name(self) -> str:  # type: ignore[override]
            raise RuntimeError("pack bug")

        @name.setter
        def name(self, value: str) -> None:
            pass

    hook(lambda: [_RaisingResolvers(name="broken"), _NameRaises(), _Pack(name="sales")])
    assert [p.name for p in packs.pack_registry().packs()] == ["sales"]


def test_a_module_attr_hook_is_imported_only_when_packs_load(hook, monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("_pack_hook_for_test")
    calls: list[int] = []

    def offered() -> list[_Pack]:
        calls.append(1)
        return [_Pack(name="sales")]

    module.packs = offered  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_pack_hook_for_test", module)
    hook("_pack_hook_for_test:packs")
    assert calls == []
    assert [p.name for p in packs.pack_registry().packs()] == ["sales"]
    assert [p.name for p in packs.pack_registry().packs()] == ["sales"]
    assert calls == [1], "the registry is loaded once and reused"
    packs.reset_pack_registry()
    packs.pack_registry()
    assert calls == [1, 1]


@pytest.mark.parametrize("value", ["no_colon", "_missing_module_for_test:packs", ":packs", 42])
def test_a_hook_that_cannot_be_read_loads_no_pack_and_says_so(hook, value: object, caplog) -> None:
    hook(value)
    with caplog.at_level(logging.ERROR, logger=packs.__name__):
        assert packs.load_packs().packs() == []
    assert "domain packs not loaded: the domain_packs hook failed" in caplog.text


def test_the_hook_module_imports_nothing_from_the_record_index_at_module_level() -> None:
    from app import edition_config

    tree = ast.parse(inspect.getsource(edition_config))
    top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    names = {n.module for n in top if isinstance(n, ast.ImportFrom) and n.module}
    names |= {a.name for n in top if isinstance(n, ast.Import) for a in n.names}
    assert not {m for m in names if m.startswith("app.modules.record_index")}
