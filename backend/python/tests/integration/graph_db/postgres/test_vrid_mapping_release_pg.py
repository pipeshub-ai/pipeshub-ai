"""The release of an abandoned virtual record on PostgreSQL: every read and write is filed under the bound org (cases in ``../vrid_mapping_release_cases.py``)."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import vrid_mapping_release_cases as cases

pytestmark = pytest.mark.integration


@pytest.fixture
def bind(org_ctx):  # noqa: ANN001, ANN201
    return org_ctx


async def test_an_abandoned_mapping_row_is_removed(pg_provider, bind) -> None:  # noqa: ANN001
    await cases.an_abandoned_mapping_row_is_removed(pg_provider, bind)


async def test_removing_by_a_key_field_is_refused(pg_provider, bind) -> None:  # noqa: ANN001
    await cases.removing_by_a_key_field_is_refused(pg_provider, bind)


async def test_release_of_an_abandoned_copy_leaves_nothing(pg_provider, bind, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    await cases.the_release_of_an_abandoned_copy_leaves_nothing(pg_provider, bind, monkeypatch)


async def test_a_failed_purge_leaves_a_tombstone(pg_provider, bind) -> None:  # noqa: ANN001
    await cases.a_failed_purge_leaves_a_tombstone(pg_provider, bind)


async def test_a_tombstone_written_under_one_org_is_absent_under_another(pg_provider, bind) -> None:  # noqa: ANN001
    await cases.a_tombstone_written_under_one_org_is_absent_under_another(pg_provider, bind)
