"""Record fields follow folder visibility, on Neo4j and ArangoDB, with records written by the connector write path.

The worlds and cases are in ``record_parent_twins.py`` (PostgreSQL: ``graph_db/postgres/test_record_parent_twins_pg.py``).
Records are written and read through the class production builds (``app.edition_services``).
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

import app.edition_config  # noqa: F401  (binds the seams before the routers load)

from ..write_path_support import ORG, _seed_org
from . import record_parent_twins as twins

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
async def stores(backend) -> AsyncIterator[tuple[object, object]]:
    """(writer, reader) on the backend's one connection: the connector write path writes through the base class (as
    the processor harness does), routes read through the class production builds (``app.edition_services``)."""
    from app import edition_services

    base = type(backend.provider)
    production = getattr(edition_services, base.__name__)
    await _seed_org(backend)
    backend.provider.__class__ = production
    try:
        yield SimpleNamespace(provider=_AsBase(backend.provider, base, production), name=backend.name), backend.provider
    finally:
        backend.provider.__class__ = base


class _AsBase:
    """The provider with each awaited call made through ``base``, then back to ``production``."""

    def __init__(self, provider: object, base: type, production: type) -> None:
        self._p, self._base, self._edition = provider, base, production

    def __getattr__(self, name: str) -> object:
        attr = getattr(self._p, name)
        if not callable(attr):
            return attr
        if not inspect.iscoroutinefunction(attr):
            # A plain method stays plain: GraphDataStore calls opens_explicit_transaction and is_transient_error
            # without awaiting them, and a coroutine there would read as false.
            def call_now(*args: object, **kwargs: object) -> object:
                self._p.__class__ = self._base
                try:
                    return getattr(self._p, name)(*args, **kwargs)
                finally:
                    self._p.__class__ = self._edition
            return call_now

        async def call(*args: object, **kwargs: object) -> object:
            self._p.__class__ = self._base
            try:
                return await getattr(self._p, name)(*args, **kwargs)
            finally:
                self._p.__class__ = self._edition
        return call


SHAPES = sorted(twins.SHAPES)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_file_only_reader_is_told_the_same_whatever_the_hidden_folder_is_named(stores, shape: str) -> None:
    await twins.case_name_twins(*stores, ORG, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_reader_is_told_the_same_with_or_without_a_hidden_folder_above(stores, shape: str) -> None:
    await twins.case_existence_twins(*stores, ORG, shape)


@pytest.mark.hidden_ancestor_placement
@pytest.mark.xfail(strict=True, raises=twins.PlacementMismatch, reason="the Knowledge Hub placement walk still treats a hidden folder as deleted")
@pytest.mark.parametrize("shape", ["onedrive", "sharepoint"])
async def test_the_knowledge_hub_lists_the_same_with_or_without_a_hidden_folder_above(stores, shape: str) -> None:
    await twins.case_existence_twins_knowledge_hub(*stores, ORG, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_reader_of_every_folder_keeps_every_parent(stores, shape: str) -> None:
    await twins.case_full_reader(*stores, ORG, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_link_the_file_hides_is_listed_for_nobody(stores, shape: str) -> None:
    await twins.case_hidden_link_is_not_listed(*stores, ORG, shape)


async def test_an_access_check_that_cannot_answer_names_no_parent(stores) -> None:
    await twins.case_fail_closed(*stores, ORG, "box")


def _hub_cases() -> list:
    """Every spec and shape, the cases where the Knowledge Hub's placement still differs declared exactly."""
    out = []
    for spec in sorted(twins.SPECS):
        for shape in SHAPES:
            marks = [pytest.mark.hidden_ancestor_placement,
                     pytest.mark.xfail(strict=True, raises=twins.PlacementMismatch,
                                       reason="the Knowledge Hub placement walk still treats a hidden folder as deleted")
                     ] if (spec[:2], shape) in twins.HUB_PLACEMENT_DIFFERS else []
            out.append(pytest.param(spec, shape, marks=marks, id=f"{spec[:2]}-{shape}"))
    return out


MIDNIGHT = 1_798_416_000_000      # 2026-12-28, UTC


def _listed(updated_ms: int | None, name: str = "a.txt") -> str:
    """The product's own listing line of a record last updated then."""
    from app.agents.actions.knowledge_graph.ops.entity_records import record_line

    record = {"_key": "r1", "recordType": "FILE", "recordName": name, "updatedAtTimestamp": updated_ms}
    return record_line(record, SimpleNamespace(app_names={}), None, "https://app.test")


def test_worlds_built_either_side_of_midnight_compare_equal() -> None:
    """A listing shows the day a record was last updated; a missing day still differs."""
    before, after, undated = (_listed(updated) for updated in (MIDNIGHT - 1_000, MIDNIGHT + 1_000, None))
    assert before != after, "the listing shows no day: the case proves nothing"
    world = twins.World("org", "conn", "drive")
    assert world.neutral(before) == world.neutral(after) != world.neutral(undated)


@pytest.mark.parametrize("told", [
    lambda day: {"path": f"Ops/{day}/report.pdf"}, lambda day: {"webUrl": f"https://drive.test/{day}/a.txt"},
    lambda day: {"entity": _listed(MIDNIGHT, name=f"{day} notes.txt")},
], ids=["path", "link", "name"])
def test_a_day_outside_the_update_field_still_differs(told: Callable[[str], dict[str, str]]) -> None:
    world = twins.World("org", "conn", "drive")
    assert world.neutral(told("2026-12-27")) != world.neutral(told("2026-12-28"))


@pytest.mark.parametrize("spec", sorted(twins.SPECS))
@pytest.mark.parametrize("shape", SHAPES)
async def test_spec_worlds_tell_the_reader_the_same_with_or_without_their_hidden_folders(stores, shape: str, spec: str) -> None:
    await twins.case_spec_twins(*stores, ORG, shape, spec)


@pytest.mark.parametrize(("spec", "shape"), _hub_cases())
async def test_spec_worlds_list_the_same_knowledge_hub_rows(stores, spec: str, shape: str) -> None:
    await twins.case_spec_twins(*stores, ORG, shape, spec, hub=True)


# A write never stores a parser's default source name, and the link follows the record's app.
@pytest.mark.parametrize("via", ["processor", "batch_upsert"])
@pytest.mark.parametrize("name", [None, "NEW_CONNECTOR"])
async def test_a_parsed_record_written_back_keeps_the_stored_source_name(stores, name: object, via: str) -> None:
    await twins.case_write_back_keeps_the_source_name(*stores, ORG, name, via)


@pytest.mark.parametrize("shape", ["onedrive", "sharepoint", "box"])
async def test_a_source_name_that_is_not_the_apps_keeps_no_link(stores, shape: str) -> None:
    await twins.case_a_source_name_that_is_not_the_apps_keeps_no_link(*stores, ORG, shape)


async def test_a_record_group_written_back_keeps_a_missing_source_name(stores) -> None:
    await twins.case_group_write_back_keeps_the_source_name(*stores, ORG)


def test_the_adapter_keeps_a_plain_method_plain_and_restores_the_class() -> None:
    """No store needed: the adapter's own contract, which every case above leans on."""

    class Base:
        def is_transient_error(self, error: object) -> bool:
            return type(self) is Base

        async def read(self) -> str:
            return type(self).__name__

    class Production(Base):
        pass

    provider = Production()
    adapted = _AsBase(provider, Base, Production)
    assert adapted.is_transient_error(None) is True, "called through the base class, and not a coroutine"
    assert type(provider) is Production
    import asyncio

    assert asyncio.run(adapted.read()) == "Base"
    assert type(provider) is Production


# The census: no surface that answers record documents names a container the reader cannot open.
@pytest.mark.parametrize("shape", [*SHAPES, *sorted(twins.EXTRA_SHAPES)])
async def test_no_surface_names_a_container_the_reader_cannot_open(stores, shape: str) -> None:
    await twins.case_census(*stores, ORG, shape)
