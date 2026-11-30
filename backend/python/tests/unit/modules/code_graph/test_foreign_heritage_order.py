"""QA-G43-30: an edge that several files' facts write (a Rust type's heritage, written from each of its impls) carries the
metadata of the first fact in the whole build's order, in a bounded build too.

`impl Show for Item` sits in several files, each naming the one edge Item -IMPLEMENTS-> Show with its own line. Whichever fact is
first fixes the edge's line and resolution; a bounded build resolves the files unit by unit and used to keep the last unit's.
"""
from __future__ import annotations

import pytest

from .partition_worlds import (
    FakeGraphProvider,
    prepass_build,
    project,
    whole_build,
)


def _world(shapes: list[int]) -> dict[str, str]:
    files = {"lib/src/lib.rs": "pub mod show;\npub mod item;\n" + "".join(f"pub mod m{n};\n" for n in range(len(shapes))),
             "lib/src/show.rs": "pub trait Show { fn show(&self); }\n",
             "lib/src/item.rs": "pub struct Item {}\n"}
    for n, pad in enumerate(shapes):
        files[f"lib/src/m{n}.rs"] = "use crate::show::Show;\nuse crate::item::Item;\n" + "\n" * pad + "impl Show for Item { fn show(&self) {} }\n"
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize("shapes", [[0, 3, 7, 11, 19, 23], [30, 2, 14, 5, 9, 1], [4, 8, 15, 16, 23, 42], [1, 1, 2, 3, 5, 8]])
@pytest.mark.parametrize("unit", [1, 2])
async def test_a_bounded_build_keeps_the_first_facts_edge_metadata_like_the_whole_build(shapes, unit, tmp_path) -> None:
    files = _world(shapes)
    whole_graph = FakeGraphProvider()
    await project(whole_graph, files)
    want = await whole_build(whole_graph)
    graph = FakeGraphProvider()
    await project(graph, files)
    got = await prepass_build(graph, unit, unit, str(tmp_path))
    assert any(key[2] == "IMPLEMENTS" for key in want), "the world must write the heritage edge"
    assert got == want
