"""On PostgreSQL: what a sync and a reindex note at once for a SharePoint library, both stays.

The Neo4j and ArangoDB cases are ``../test_sharepoint_owed_rights_real_backends.py``.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.sharepoint_owed_rights_contract import (
    assert_a_note_between_a_read_and_its_write_stays,
    assert_nothing_noted_at_once_is_lost,
)

from .pg_support import new_org

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider


pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


async def test_nothing_noted_at_once_is_lost(
    pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager],
) -> None:
    org = new_org()
    with org_ctx(org):
        await assert_nothing_noted_at_once_is_lost(pg_provider, org)


async def test_a_note_between_a_read_and_its_write_stays(
    pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager],
) -> None:
    org = new_org()
    with org_ctx(org):
        await assert_a_note_between_a_read_and_its_write_stays(pg_provider, org)
