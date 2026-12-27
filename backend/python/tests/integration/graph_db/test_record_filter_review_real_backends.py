"""Against real servers (Neo4j 5.26, ArangoDB 3.12): the record filter engine, under both drivers, equals an independent
model and the deleted world, and the search equals its deleted world, on the review's own worlds (groups, spaces,
Collections, a second connector, placeholders, internal, deleted and not-indexed copies, departments, upload dates,
other-org twins under the same virtual record ids, cross-org people edges). Cases in ``record_filter_review_support``;
PostgreSQL in ``postgres/test_record_filter_review.py``."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import record_filter_review_support as review
from tests.integration.graph_db.title_store_support import open_store

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.mark.parametrize("small", [False, True], ids=["default", "small_k"])
@pytest.mark.parametrize("kind", ["neo4j", "arango"])
async def test_the_engine_equals_the_model_and_the_deleted_world(kind: str, small: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    review.setup_env(small, monkeypatch)
    async with open_store(kind, monkeypatch) as store:
        problems, known, stats = await review.probe_store(store, review.SEEDS, small, monkeypatch)
    print(f"{kind} {stats} known differences: {len(known)}")
    assert stats["nonempty"] > 0
    assert not problems, f"{len(problems)} problems; first: {problems[:3]}"
