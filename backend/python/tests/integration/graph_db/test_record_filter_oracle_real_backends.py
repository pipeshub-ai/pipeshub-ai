"""Against real servers (Neo4j 5.26, ArangoDB 3.12): record-level filtered search equals the deleted-world answer and the
reference model, on generated worlds where hidden records crowd the readable ones. Cases in
``record_filter_oracle_support``; PostgreSQL in ``postgres/test_record_filter_oracle.py``.

The deleted-world equality and the model are asserted on the record-filter engine (the only path under people), with
the store's indexes ready and building (the engine then walks the reader's readable set itself); the model states the
engine's rules (its "too broad" counts readable matches only)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import record_filter_oracle_support as oracle
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


@pytest.mark.parametrize("indexes", ["ready", "building"])
@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_record_filters_equal_the_deleted_world(
    store: GraphStore, spec: oracle.Spec, indexes: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await oracle.assert_oracle(store, spec, indexes, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_every_kind_alone_and_anded_equals_the_deleted_world_and_the_model(
    store: GraphStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine with kinds from the registry and the test-only membership kind (``tests.support.membership_kind``),
    alone and ANDed: the world, its deleted twin and the model agree."""
    await oracle.assert_kinds(store, spec, monkeypatch)


@pytest.mark.parametrize("combo", oracle.SINGLE_KIND_COMBOS, ids=lambda c: c.name)
@pytest.mark.parametrize("spec", [oracle.SPECS[0], oracle.SPECS[3]], ids=lambda s: s.name)
async def test_every_kind_keeps_the_kind_contract(
    store: GraphStore, spec: oracle.Spec, combo: oracle.KindCombo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I1-I4 for every kind of the registry and the test-only membership kind (``oracle.KIND_COMBOS``). Neo4j reads
    each range in windows of ``RECORD_FILTER_NEO4J_WINDOW`` (at least the page size), so the page bound is held at a
    window of the page size here."""
    monkeypatch.setenv("RECORD_FILTER_NEO4J_WINDOW", "5")
    await oracle.assert_kind_contract(store, spec, combo)
