"""Hidden folders deep in a chain change nothing a reader is told, on Neo4j and ArangoDB, with records written by
the connector write path. The worlds and cases are in ``record_depth_twins.py`` (PostgreSQL:
``graph_db/postgres/test_record_depth_twins_pg.py``)."""

from __future__ import annotations

import pytest

import app.edition_config  # noqa: F401  (binds the seams before the routers load)

from ..write_path_support import ORG
from . import record_depth_twins as depth
from .test_record_parent_twins import stores  # noqa: F401  (the fixture)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.mark.parametrize("case", sorted(depth.CASES))
@pytest.mark.parametrize("shape", ["box", "onedrive"])
async def test_a_reader_is_told_the_same_with_or_without_private_folders_deep_in_the_chain(stores, shape: str, case: str) -> None:  # noqa: F811
    await depth.case_depth_twins(*stores, ORG, shape, case)


@pytest.mark.parametrize("case", sorted(depth.DIRECT_PARENT))
@pytest.mark.parametrize("shape", ["box"])
async def test_a_private_parent_right_above_the_file_changes_no_parent_id(stores, shape: str, case: str) -> None:  # noqa: F811
    await depth.case_depth_twins(*stores, ORG, shape, case)


async def test_a_deep_chain_without_private_folders_shows_the_nearest_readable_folders(stores) -> None:  # noqa: F811
    await depth.case_deep_chain_without_private_folders(*stores, ORG)
