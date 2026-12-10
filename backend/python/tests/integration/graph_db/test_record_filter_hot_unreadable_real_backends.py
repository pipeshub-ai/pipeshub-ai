"""Against real servers (Neo4j 5.26 at its shipped memory defaults in CI's container, ArangoDB 3.12): a person with
10 050 records the reader cannot read, beside a readable namesake, answers under the people filter exactly as the world
without those records, and the entity candidate scan never runs. Cases in ``record_filter_hot_unreadable_support``."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import record_filter_hot_unreadable_support as hot
from tests.integration.graph_db.title_store_support import open_store

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.mark.parametrize("kind", ["neo4j", "arango"])
async def test_a_person_with_many_unreadable_records_answers_as_the_deleted_world(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTENT_DOCUMENT_DATES", "true")
    async with open_store(kind, monkeypatch) as store:
        problems, full = await hot.probe_store(store, monkeypatch)
    print(f"{kind} hot={hot.HOT}", {n: {k: (v.get("outcome") or v.get("status")) for k, v in r.items()} for n, r in full.items()})
    assert not problems, f"{len(problems)} problems; first: {problems[:3]}"
