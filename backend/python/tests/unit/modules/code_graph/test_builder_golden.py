"""The edges of every build equal the ones recorded from the builder before this change.

``fixtures/golden_digests.json`` holds, per family and seed, the number of edges and a digest of every edge's key,
confidence, resolution, line and context, taken from base 44e9aa0d0 (the last commit without the bounded build) over the
generated worlds of ``partition_worlds``. The overloads and Go-vote worlds are left out: this change fixes what base
wrote for them (``test_chromium_overloads``, ``test_go_module_vote``). A change to an edge any repo today gets is a
silent change to any repo's graph; this test says so, for the in-process build and for the bounded one.
The go worlds were re-recorded when Go imports became IMPORTS_FROM edges (CG11 slice 2: 3 -> 5 edges each).
The java worlds 7700, 7701 and 7702 were re-recorded when a JVM file came to see its own package (CG11 slice 3:
10 -> 12, 9 -> 10, 10 -> 12, alongside the Kotlin type table): in 7700 and 7702 a Kotlin `s.go()` typed by
`val s = Svc()` (`Svc` imported from another package, its `go` unique in the repo: receiver-type, INFERRED), and in
all three `Helper.help -> Base.util` in the same package under another source root, INFERRED as it crosses modules.
The go worlds were re-recorded again when a Go local took its callee's declared result type (CG38: 5 -> 6 each):
`s := store.New(); s.Get()` is `Store.Get` (receiver-type, INFERRED).
"""
import hashlib
import json
import pathlib
import random

import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import GENERATORS, edge_rows, project, whole_build

GOLDEN = json.loads((pathlib.Path(__file__).parent / "fixtures" / "golden_digests.json").read_text())
CASES = sorted(GOLDEN)


def digest(rows: dict) -> tuple[int, str]:
    norm = sorted((a, b, r, str(m)) for (a, b, r), m in rows.items())
    return len(rows), hashlib.blake2b(json.dumps(norm).encode(), digest_size=8).hexdigest()


async def _world(case: str) -> FakeGraphProvider:
    family, seed = case.split(":")
    graph = FakeGraphProvider()
    await project(graph, GENERATORS[family](random.Random(int(seed))))
    return graph


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_the_in_process_build_writes_the_edges_base_wrote(case: str) -> None:
    graph = await _world(case)
    assert digest(await whole_build(graph)) == (GOLDEN[case]["edges"], GOLDEN[case]["digest"])


class _Headroom:
    def available(self) -> int:
        return 30_000


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_the_bounded_build_writes_the_edges_base_wrote(case: str, tmp_path, monkeypatch) -> None:
    graph = await _world(case)
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)          # not in process
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
        facts_source=graph, budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1), directory=str(tmp_path))
    assert digest(edge_rows(graph)) == (GOLDEN[case]["edges"], GOLDEN[case]["digest"])
