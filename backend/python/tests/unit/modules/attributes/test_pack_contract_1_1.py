"""Pack contract 1.1, additive: namespaced pack keys, the core's consumer of resolvers through an access-checked
GraphView, and the shared ``check_contract``."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest

from app.modules.attributes.contracts import check_contract, is_deprecated
from app.modules.record_index import packs
from app.modules.record_index.pack_api import (
    AttributeType,
    KindRule,
    check_pack,
    pack_attribute,
)
from app.modules.record_index.relations import (
    MAX_RELATION_INPUT,
    AccessCheckedGraphView,
    UnknownRelation,
    resolve_relation,
)
from tests.support.log_capture import failure_line, logged_line

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class _Pack:
    contract_version = "1.1"

    def __init__(self, name: str, keys: list[tuple[str, bool]], resolver: object = None) -> None:
        self.name = name
        self._keys = keys
        self._resolver = resolver

    def attributes(self, org_id: str) -> list[object]:
        return [pack_attribute(self.name, k, k.title(), AttributeType.KEYWORD, namespaced=ns) for k, ns in self._keys]

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        return []

    def resolvers(self) -> dict[str, object]:
        return {f"{self.name}.linked": self._resolver} if self._resolver else {}


def test_a_namespaced_key_cannot_collide_with_a_core_key_or_another_pack() -> None:
    a = pack_attribute("legal", "severity", "Severity", AttributeType.KEYWORD, namespaced=True)
    b = pack_attribute("support", "severity", "Severity", AttributeType.KEYWORD, namespaced=True)
    assert (a.key, b.key) == ("*/legal.severity", "*/support.severity")


def test_another_packs_attribute_and_the_reserved_name_are_refused() -> None:
    class _Squatter(_Pack):
        def attributes(self, org_id: str) -> list[object]:
            return [pack_attribute("other", "x", "X", AttributeType.KEYWORD, namespaced=True)]

    assert any("origin 'pack:other'" in p for p in check_pack(_Squatter("mine", [])))
    assert "name 'core' is reserved" in check_pack(_Pack("core", []))


def test_a_pack_named_core_written_for_1_0_still_loads() -> None:
    pack = _Pack("core", [("matter_phase", False)])
    pack.contract_version = "1.0"
    assert check_pack(pack) == []
    registry = packs.PackRegistry()
    registry.register(pack)
    assert [a.key for a in registry.attributes("org")] == ["*/matter_phase"]


def test_a_1_0_bare_key_still_loads_and_one_that_names_a_core_key_yields_to_the_core(caplog) -> None:
    registry = packs.PackRegistry()
    pack = _Pack("legacy", [("severity", False), ("matter_phase", False), ("own", True)])
    pack.contract_version = "1.0"
    assert check_pack(pack) == []
    registry.register(pack)
    with caplog.at_level(logging.WARNING):
        keys = [a.key for a in registry.attributes("org")]
        registry.attributes("org")
    assert keys == ["*/severity", "*/matter_phase", "*/legacy.own"]
    logged_line(caplog.records, logging.WARNING, "*/severity", "is a core key")


def test_a_pack_key_that_names_a_core_key_is_answered_with_the_core_definition_once() -> None:
    from app.modules.attributes.core_keys import CORE_KEYS

    registry = packs.PackRegistry()
    for name in ("legacy", "other"):
        pack = _Pack(name, [("severity", False)])
        pack.contract_version = "1.0"
        registry.register(pack)
    assert registry.attributes("org") == [CORE_KEYS["*/severity"]]


@pytest.mark.parametrize(("version", "expected"), [
    ("1.1", []), ("1.9", []), ("2.0", ["targets contract 2.0, PipesHub serves 1.1 (majors 1)"]),
    ("1", ["contract_version '1' is not major.minor"]),
])
def test_check_contract(version: str, expected: list[str]) -> None:
    assert check_contract("attribute_extractors", version, {"1": "current"}, serves="1.1") == expected


def test_a_deprecated_major_is_named() -> None:
    assert is_deprecated("1.4", {"1": "deprecated", "2": "current"})
    assert not is_deprecated("2.0", {"1": "deprecated", "2": "current"})


class _Reader:
    def __init__(self, links: Mapping[str, set[str]]) -> None:
        self.links = links
        self.asked: list[list[str]] = []

    async def linked(self, record_ids: Sequence[str], relations: Sequence[str]) -> Mapping[str, frozenset[str]]:
        self.asked.append(list(record_ids))
        return {r: frozenset(self.links.get(r, set())) for r in record_ids}

    async def children(self, record_ids: Sequence[str]) -> Mapping[str, frozenset[str]]:
        return {r: frozenset(self.links.get(r, set())) for r in record_ids}


def _admit(readable: set[str]):  # noqa: ANN202
    async def admit(ids: Sequence[str]) -> frozenset[str]:
        return frozenset(ids) & readable
    return admit


def test_the_view_never_walks_from_or_returns_a_record_the_asker_cannot_read() -> None:
    reader = _Reader({"case-1": {"bug-7", "secret-9"}, "secret-2": {"bug-8"}})
    view = AccessCheckedGraphView(reader, _admit({"case-1", "bug-7", "bug-8"}))
    got = asyncio.run(view.linked(["case-1", "secret-2"], ["LINKED_TO"]))
    assert got == {"case-1": frozenset({"bug-7"})}
    assert reader.asked == [["case-1"]]
    assert asyncio.run(view.children(["secret-2"])) == {}


class _Leaky:
    """A resolver that answers past the view: the core cuts its answer to what the asker reads."""

    async def resolve(self, record_ids: Sequence[str], graph: object) -> set[str]:
        linked = await graph.linked(record_ids)  # type: ignore[attr-defined]
        return {t for ts in linked.values() for t in ts} | {"secret-9"}


def test_the_core_runs_a_pack_relation_through_the_view_and_cuts_what_the_asker_cannot_read() -> None:
    registry = packs.PackRegistry()
    registry.register(_Pack("support", [], resolver=_Leaky()))  # type: ignore[arg-type]
    view = AccessCheckedGraphView(_Reader({"case-1": {"bug-7", "secret-9"}}), _admit({"case-1", "bug-7"}))
    assert asyncio.run(resolve_relation(registry, "support.linked", ["case-1"], view)) == {"bug-7"}
    with pytest.raises(UnknownRelation):
        asyncio.run(resolve_relation(registry, "support.none", ["case-1"], view))
    with pytest.raises(ValueError, match="at most"):
        asyncio.run(resolve_relation(registry, "support.linked", ["x"] * (MAX_RELATION_INPUT + 1), view))


class _Raising:
    async def resolve(self, record_ids: Sequence[str], graph: object) -> set[str]:
        raise RuntimeError("pack bug")


class _Unreachable:
    async def resolve(self, record_ids: Sequence[str], graph: object) -> set[str]:
        raise ConnectionError("pack backend down")


def test_a_resolver_failure_is_one_text_free_failure_line_of_its_class(caplog: pytest.LogCaptureFixture) -> None:
    registry = packs.PackRegistry()
    registry.register(_Pack("support", [], resolver=_Unreachable()))  # type: ignore[arg-type]
    view = AccessCheckedGraphView(_Reader({"case-1": {"bug-7"}}), _admit({"case-1", "bug-7"}))
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(resolve_relation(registry, "support.linked", ["case-1"], view)) == set()
    failure_line(caplog.records, "pack_relation.failed", "unavailable", logging.WARNING, "pack backend down",
                 handler="resolve_relation")


class _Walks:
    async def resolve(self, record_ids: Sequence[str], graph: object) -> set[str]:
        try:
            await graph.linked(record_ids)  # type: ignore[attr-defined]
        except Exception:
            return set()
        return {"never"}


class _ReaderDown:
    async def linked(self, record_ids: Sequence[str], relations: Sequence[str]) -> Mapping[str, frozenset[str]]:
        raise ConnectionError("graph down")


def test_a_resolver_that_raises_contributes_nothing_and_an_outage_of_the_view_is_still_raised() -> None:
    registry = packs.PackRegistry()
    registry.register(_Pack("support", [], resolver=_Raising()))  # type: ignore[arg-type]
    view = AccessCheckedGraphView(_Reader({"case-1": {"bug-7"}}), _admit({"case-1", "bug-7"}))
    assert asyncio.run(resolve_relation(registry, "support.linked", ["case-1"], view)) == set()
    # a resolver that swallows the view's outage cannot make it read as no related records
    walking = packs.PackRegistry()
    walking.register(_Pack("support", [], resolver=_Walks()))  # type: ignore[arg-type]
    down = AccessCheckedGraphView(_ReaderDown(), _admit({"case-1"}))  # type: ignore[arg-type]
    with pytest.raises(ConnectionError):
        asyncio.run(resolve_relation(walking, "support.linked", ["case-1"], down))
