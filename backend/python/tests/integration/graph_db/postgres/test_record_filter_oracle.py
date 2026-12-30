"""PostgreSQL: record-level filtered search equals the deleted-world answer and the reference model (cases in
``record_filter_oracle_support``). Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_oracle_support as oracle
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


@pytest.mark.parametrize("indexes", ["ready", "building"])
@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_record_filters_equal_the_deleted_world(
    store: PgStore, spec: oracle.Spec, indexes: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await oracle.assert_oracle(store, spec, indexes, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_every_kind_alone_and_anded_equals_the_deleted_world_and_the_model(
    store: PgStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine with kinds from the registry and the test-only membership kind (``tests.support.membership_kind``),
    alone and ANDed: the world, its deleted twin and the model agree."""
    await oracle.assert_kinds(store, spec, monkeypatch)


@pytest.mark.parametrize("combo", oracle.SINGLE_KIND_COMBOS, ids=lambda c: c.name)
@pytest.mark.parametrize("spec", [oracle.SPECS[0], oracle.SPECS[3]], ids=lambda s: s.name)
async def test_every_kind_keeps_the_kind_contract(store: PgStore, spec: oracle.Spec, combo: oracle.KindCombo) -> None:
    """I1-I4 for every kind of the registry and the test-only membership kind (``oracle.KIND_COMBOS``)."""
    await oracle.assert_kind_contract(store, spec, combo)
