"""The unscoped mapping read on a real PostgreSQL graph store: a system scope reaches the store's own refusal of a cross-org read, a scope bound to an
org or none is refused by the org check,. Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import logging

import pytest

from app.core.org_context import (
    MissingOrgContext,
    OrgMismatch,
    SystemContextNotAllowed,
    for_org,
    system,
)

from .pg_support import StandInProvider, new_org

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def enforce_org_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusals are the enforce mode's (the default of a deployment); a suite may run in shadow mode, which logs and goes on."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")


@pytest.fixture
def provider(pg_db) -> StandInProvider:
    return StandInProvider(logging.getLogger("x"), pg_db)


async def test_a_system_scope_reaches_the_stores_own_refusal_of_a_cross_org_read(provider) -> None:
    with system("orphan_mapping_unscoped"), pytest.raises(SystemContextNotAllowed):
        await provider.get_virtual_record_mappings_page(None, "", 5)


async def test_an_unscoped_read_is_refused_outside_a_system_scope(provider) -> None:
    with pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)
    with for_org(new_org(), job="t"), pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)


async def test_an_explicit_org_is_not_let_through_by_the_system_scope(provider) -> None:
    with system("orphan_mapping_unscoped"), pytest.raises((MissingOrgContext, OrgMismatch, SystemContextNotAllowed)):
        await provider.get_virtual_record_mappings_page(new_org(), "", 5)

