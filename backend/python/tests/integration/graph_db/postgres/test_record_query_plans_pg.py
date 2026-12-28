"""Every read of the record query on PostgreSQL is by a key, whatever the statistics say (``docs/record-query.md``, "Stores"). A file of its own: it runs EXPLAIN, and the files that do share
a few shards of pg-runtime.yml (``scripts/pg_runtime_shards.py``). The answers are in ``test_record_query_pg.py``.

Needs a migrated database: PG_CORE_URL (a ``pipeshub_connectors_login`` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import random
import re
from typing import TYPE_CHECKING, Any

import pytest

from app.core.db import uow
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.pushdown import Pushdown, PushedFacts
from app.services.graph_db.postgres import record_query as pg
from tests.integration.graph_db.postgres.pg_support import copy_kg_of_org

from .test_record_query_pg import APPS, TYPES, Store, populate, questions, s  # noqa: F401 -- s is a fixture

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_every_read_is_by_a_key(s: Store, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Each statement a scan and a row read send, planned as it runs: no table is read whole, and a record is found by its id, never by a read of its organisation."""
    rng = random.Random(5)
    ids = await populate(s, rng, 300)
    sent: dict[str, tuple[str, tuple[Any, ...]]] = {}
    real = uow.Tx.fetch

    async def fetch(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
        if (tag := re.search(r"pipeshub:((?:graph|kg)\.\w*record_query\w*)", sql)) is not None:
            sent[f"{tag.group(1)} {len(args)} {abs(hash(sql))}"] = (sql, args)
        return await real(self, sql, *args)
    monkeypatch.setattr(uow.Tx, "fetch", fetch)
    for copied in (False, True):
        if copied:
            await copy_kg_of_org(s.db, s.org)
        for q in questions(rng, ids):
            await s.scan(q)
    await s.graph.get_record_query_candidates(s.org, connector_ids=list(APPS), scan_cap=100, pushdown=Pushdown(
        walk={"ids": ids[:3], "link_relations": ["RELATED"], "depth": 2, "record_types": list(TYPES), "link_direction": "any"}))
    facts = PushedFacts(people=["ann"], person_edges=["ASSIGNED_TO"], all_organizations=True, links=ids[:3], parents=True)
    await s.graph.get_record_query_rows(s.org, admitted=AdmittedIds.for_system_job(s.org, ids[:50]), pushdown=Pushdown(entities=[{"type": "topic", "id": "payroll"}], facts=facts))
    monkeypatch.setattr(uow.Tx, "fetch", real)
    tags = {t.split()[0] for t in sent}
    assert tags == {"graph.record_query_seed_edges", "graph.record_query_seed_people", "graph.record_query_seed_links", "graph.record_query_seed_undecided", "graph.record_query_seed_groups",
                    "graph.record_query_groups", "graph.record_query_in_org", "graph.record_query_by_ids", "graph.record_query_walk", "graph.get_record_query_rows", "kg.record_query_copied",
                    "kg.record_query_seed", "kg.record_query_waiting"}, tags
    for name, (sql, args) in sent.items():
        (raw,) = await s.graph._q(lambda tx, sql=sql, args=args: tx.fetch("EXPLAIN (FORMAT JSON) " + sql, *args), None, custom_plan=True, settings=pg._BY_KEY)
        reads = [n for n in _nodes(json.loads(raw[0])[0]["Plan"]) if n["Node Type"] in ("Seq Scan", "Bitmap Heap Scan", "Index Scan", "Index Only Scan")]
        assert bool(reads) is ("record_query_seed_groups" not in name), name      # the page of a container is a function's (graph_0044), which plans its own read
        for read in reads:
            bound = read.get("Index Cond", "")
            by_a_key = re.search(r"\b(?:id|from_id|to_id)(?:\)::text)? (?:=|>=|>) ", bound)
            # Bounded by an index of their own: the records not classified yet and, in the typed copy, a connector's records, an organisation's connectors and its waiting changes.
            own = "nodes_record_unclassified" in read.get("Index Name", "") or read.get("Relation Name", "").startswith(("records", "projection_state", "graph_changes", "node_keys"))
            assert read["Node Type"].startswith("Index") and (by_a_key or own), f"{name}\n{json.dumps(read, indent=1)}"


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)
