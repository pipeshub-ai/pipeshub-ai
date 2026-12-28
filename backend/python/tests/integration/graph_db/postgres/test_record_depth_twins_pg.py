"""Hidden folders deep in a chain change nothing a reader is told, on PostgreSQL, with records written by the
connector write path. The cases of ``graph_permissions/connectors/record_depth_twins.py``; the fixtures are those of
``test_record_parent_twins_pg.py``. Needs a migrated database in PG_CORE_URL."""

from __future__ import annotations

import pytest

import app.edition_config  # noqa: F401  (binds the seams before the routers load)
from tests.integration.graph_permissions.connectors import record_depth_twins as depth

from .pg_support import copy_kg_of_org
from .test_record_parent_twins_pg import _in, org, stores  # noqa: F401  (the fixtures)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
def deep(stores, pg_db, org, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201, F811
    """``stores``, with each deep world copied into kg after it is written, as the bootstrap leaves a connector."""
    build = depth.build_deep_world

    async def built(*args, **kwargs):  # noqa: ANN202
        world = await build(*args, **kwargs)
        await copy_kg_of_org(pg_db, org)
        return world

    monkeypatch.setattr(depth, "build_deep_world", built)
    return stores


@pytest.mark.parametrize("case", sorted(depth.CASES))
@pytest.mark.parametrize("shape", ["box", "onedrive"])
async def test_a_reader_is_told_the_same_with_or_without_private_folders_deep_in_the_chain(deep, org, shape: str, case: str) -> None:  # noqa: F811
    with _in(org):
        await depth.case_depth_twins(*deep, org, shape, case)


@pytest.mark.parametrize("case", sorted(depth.DIRECT_PARENT))
@pytest.mark.parametrize("shape", ["box"])
async def test_a_private_parent_right_above_the_file_changes_no_parent_id(deep, org, shape: str, case: str) -> None:  # noqa: F811
    with _in(org):
        await depth.case_depth_twins(*deep, org, shape, case)


async def test_a_deep_chain_without_private_folders_shows_the_nearest_readable_folders(deep, org) -> None:  # noqa: F811
    with _in(org):
        await depth.case_deep_chain_without_private_folders(*deep, org)
