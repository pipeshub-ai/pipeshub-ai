"""``codeVectorScope`` over generated worlds (a fresh seed per run, printed; set ``CODE_VECTOR_SCOPE_SEED`` to replay one) through the real ``search_with_filters`` and the
fake store that evaluates the real FilterExpression (fixtures from the slice's own test module).

Properties, for every world, on the container path and the record-id path, with and without tool record ids:
  P1 summary results are a subset of default results (only narrows)
  P2 no code-unit point (a point of a code record with a unitKind) is returned under summary
  P3 nothing outside the readable set is returned, either setting
  P4 every point of a non-code record (whatever its blockType, or none) and every code summary point the default returns is also returned under summary (limit above corpus size)
  P5 default (None) and "units" return identical ids and identical filters
"""
from __future__ import annotations

import os
import random
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from tests.unit.modules.retrieval.test_code_vector_scope import (
    _every_search_asked_for_containers,  # noqa: F401  (autouse: each arm must reach the route it names)
    _point,
    _service,
    _Store,
)
from tests.unit.modules.retrieval.test_narrow_access_fallback import (
    APPS,
    ORG,
    _Access,
    _graph,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

# The container arm needs the container filter on: the imported helpers do not bring the other module's marks with them.
pytestmark = pytest.mark.usefixtures("container_filter_on")
SEED = int(os.environ.get("CODE_VECTOR_SCOPE_SEED") or random.SystemRandom().randrange(1 << 30))
print(f"CODE_VECTOR_SCOPE_SEED={SEED}")
NON_CODE_TYPES = ["text", "table_row", "image", "table", "sql_table", "sql_view", "record_summary", None]      # None: written before block types


def _world(rng: random.Random) -> tuple[list, dict[str, bool], set[str], list[str] | None]:
    points, kinds, n = [], {}, 0
    vrids = [f"r{i}" for i in range(rng.randint(3, 9))]
    for v in vrids:
        is_code = rng.random() < 0.5
        kinds[v] = is_code
        if is_code:
            for _ in range(rng.randint(0, 6)):
                n += 1
                points.append(_point(v, "unit", n, rng.random(), block_type=None))
            if rng.random() < 0.8:       # a code file may have no summary (extraction off or failed)
                n += 1
                points.append(_point(v, "summary", n, rng.random(), block_type="record_summary"))
        else:
            for _ in range(rng.randint(1, 5)):
                n += 1
                points.append(_point(v, "blk", n, rng.random(), block_type=rng.choice(NON_CODE_TYPES)))
    points.sort(key=lambda p: -p.score)
    readable = {v for v in vrids if rng.random() < 0.6}
    tool = sorted(rng.sample(vrids, rng.randint(1, len(vrids)))) if rng.random() < 0.4 else None
    return points, kinds, readable, tool


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("SEARCH_NARROW_ACCESS_FALLBACK", "FUSION_RECORD_CUT", "HIGH_ACCURACY_MODE"):
        monkeypatch.delenv(name, raising=False)
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        yield
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()


async def _ids(points, readable, scope, containers, tool) -> tuple[list[str], _Store]:
    store = _Store(points=list(points))
    service = _service(store, _graph(_Access(readable=set(readable), enumerated=set(readable))), containers=containers)
    extra: dict[str, Any] = {"code_vector_scope": scope} if scope is not None else {}
    if tool is not None:
        extra["virtual_record_ids_from_tool"] = tool
    r = await service.search_with_filters(["q"], "alice", ORG, limit=500, **extra)
    return [h["metadata"]["point_id"] for h in r.get("searchResults", [])], store


@pytest.mark.asyncio
@pytest.mark.parametrize("world", range(25))
@pytest.mark.parametrize("containers", [True, False], ids=["container", "record-id"])
async def test_generated_world(world: int, containers: bool) -> None:
    rng = random.Random(SEED * 1000 + world)
    points, kinds, readable, tool = _world(rng)
    by_id = {p.id: p for p in points}
    none_ids, none_store = await _ids(points, readable, None, containers, tool)
    units_ids, units_store = await _ids(points, readable, "units", containers, tool)
    sum_ids, _ = await _ids(points, readable, "summary", containers, tool)
    ctx = f"seed={SEED} world={world} tool={tool} readable={sorted(readable)}"
    assert none_ids == units_ids, ctx                                                                   # P5
    assert [r.filter for r in none_store.requests] == [r.filter for r in units_store.requests], ctx      # P5
    assert set(sum_ids) <= set(none_ids), ctx                                                           # P1
    for i in sum_ids:                                                                                    # P2
        m = by_id[i].payload["metadata"]
        assert not (kinds[m["virtualRecordId"]] and "unitKind" in m), ctx
    allowed = readable if tool is None else readable & set(tool)
    for ids in (none_ids, sum_ids):                                                                      # P3
        assert {by_id[i].payload["metadata"]["virtualRecordId"] for i in ids} <= allowed, ctx
    keep = {i for i in none_ids if "unitKind" not in by_id[i].payload["metadata"]}                       # P4
    assert keep <= set(sum_ids), ctx
    _ = APPS
