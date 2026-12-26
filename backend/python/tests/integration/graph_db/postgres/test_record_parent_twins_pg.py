"""Record fields follow folder visibility, on PostgreSQL, with records written by the connector write path.

The cases of ``graph_permissions/connectors/record_parent_twins.py`` (Neo4j and ArangoDB run them in
``graph_permissions/connectors/test_record_parent_twins.py``). Needs a migrated database in PG_CORE_URL.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

import app.edition_config  # noqa: F401  (binds the seams before the routers load)
from app.core.org_context import OrgContext, bind
from tests.integration.graph_permissions import write_path_support as wps
from tests.integration.graph_permissions.connectors import record_parent_twins as twins

from .pg_support import copy_kg_of_org

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
SHAPES = sorted(twins.SHAPES)


@pytest.fixture
def org(pg_db, monkeypatch: pytest.MonkeyPatch) -> str:
    org_id = uuid.uuid4().hex[:24]   # PostgreSQL checks the org id's format
    monkeypatch.setattr(wps, "ORG", org_id)
    return org_id


def _in(org: str) -> AbstractContextManager:
    """The org bound around the test body, as a request binds it (a fixture's context does not reach the test)."""
    return bind(OrgContext(org, None, "job", "job:test", "t"))


@pytest.fixture
async def stores(pg_provider, pg_service_provider, pg_db, org, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """(writer, reader): the base provider the connector write path writes with, and the production provider class
    routes read with. Each world is copied into kg after it is written, as the bootstrap leaves a connector."""
    writer = SimpleNamespace(provider=pg_provider, name="postgres")
    with _in(org):
        await wps._seed_org(writer)
    for name in ("build_world", "build_spec_world"):
        monkeypatch.setattr(twins, name, _then_copy_kg(getattr(twins, name), pg_db, org))
    return writer, pg_service_provider


def _then_copy_kg(build, pg_db, org: str):  # noqa: ANN202
    async def built(*args, **kwargs):  # noqa: ANN202
        world = await build(*args, **kwargs)
        await copy_kg_of_org(pg_db, org)
        return world
    return built


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_file_only_reader_is_told_the_same_whatever_the_hidden_folder_is_named(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_name_twins(*stores, org, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_reader_is_told_the_same_with_or_without_a_hidden_folder_above(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_existence_twins(*stores, org, shape)


@pytest.mark.hidden_ancestor_placement
@pytest.mark.xfail(strict=True, raises=twins.PlacementMismatch, reason="the Knowledge Hub placement walk still treats a hidden folder as deleted")
@pytest.mark.parametrize("shape", ["onedrive", "sharepoint"])
async def test_the_knowledge_hub_lists_the_same_with_or_without_a_hidden_folder_above(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_existence_twins_knowledge_hub(*stores, org, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_reader_of_every_folder_keeps_every_parent(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_full_reader(*stores, org, shape)


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_link_the_file_hides_is_listed_for_nobody(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_hidden_link_is_not_listed(*stores, org, shape)


async def test_an_access_check_that_cannot_answer_names_no_parent(stores, org) -> None:
    with _in(org):
        await twins.case_fail_closed(*stores, org, "box")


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


@pytest.mark.parametrize("spec", sorted(twins.SPECS))
@pytest.mark.parametrize("shape", SHAPES)
async def test_spec_worlds_tell_the_reader_the_same_with_or_without_their_hidden_folders(stores, org, shape: str, spec: str) -> None:
    with _in(org):
        await twins.case_spec_twins(*stores, org, shape, spec)


@pytest.mark.parametrize(("spec", "shape"), _hub_cases())
async def test_spec_worlds_list_the_same_knowledge_hub_rows(stores, org, spec: str, shape: str) -> None:
    with _in(org):
        await twins.case_spec_twins(*stores, org, shape, spec, hub=True)


# A write never stores a parser's default source name, and the link follows the record's app.
@pytest.mark.parametrize("via", ["processor", "batch_upsert"])
@pytest.mark.parametrize("name", [None, "NEW_CONNECTOR"])
async def test_a_parsed_record_written_back_keeps_the_stored_source_name(stores, org, name: object, via: str) -> None:
    with _in(org):
        await twins.case_write_back_keeps_the_source_name(*stores, org, name, via)


@pytest.mark.parametrize("shape", ["onedrive", "sharepoint", "box"])
async def test_a_source_name_that_is_not_the_apps_keeps_no_link(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_a_source_name_that_is_not_the_apps_keeps_no_link(*stores, org, shape)


async def test_a_record_group_written_back_keeps_a_missing_source_name(stores, org) -> None:
    with _in(org):
        await twins.case_group_write_back_keeps_the_source_name(*stores, org)


# The census: no surface that answers record documents names a container the reader cannot open.
@pytest.mark.parametrize("shape", [*SHAPES, *sorted(twins.EXTRA_SHAPES)])
async def test_no_surface_names_a_container_the_reader_cannot_open(stores, org, shape: str) -> None:
    with _in(org):
        await twins.case_census(*stores, org, shape)
