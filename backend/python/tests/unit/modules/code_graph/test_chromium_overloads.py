"""A slice of real Chromium that triggered a regression of the bounded build: overloaded methods must not multiply OVERRIDES edges."""
from pathlib import Path

import pytest

from app.modules.code_graph import symbol_index as si

from .conftest import FakeGraphProvider
from .partition_worlds import prepass_build, project, whole_build

FIXTURE = Path(__file__).parent / "fixtures" / "chromium_java_overloads"
FILES = {f"android_webview/java/{p.name}": p.read_text() for p in sorted(FIXTURE.glob("*.java"))}


@pytest.mark.asyncio
@pytest.mark.parametrize("spill", [False, True], ids=["memory", "spilled"])
async def test_overloads_write_the_edges_a_whole_build_writes(spill: bool, tmp_path) -> None:
    whole_graph = FakeGraphProvider()
    await project(whole_graph, FILES)
    want = await whole_build(whole_graph)
    graph = FakeGraphProvider()
    await project(graph, FILES)
    got = await prepass_build(graph, 1, 1, spill_dir=str(tmp_path) if spill else None)
    assert got == want
    assert any(k[2] == "OVERRIDES" for k in want), "the slice no longer produces the edges that exposed the bug"


@pytest.mark.asyncio
async def test_a_per_owner_list_that_keeps_every_overload_writes_extra_edges(monkeypatch) -> None:
    """Negative control: the first version of ``methods_by_owner`` (no collapse to the method ``method_index`` keeps)."""
    monkeypatch.setattr(si.MethodsByOwner, "of", lambda self, owner: self._plain.get(owner, []))
    whole_graph = FakeGraphProvider()
    await project(whole_graph, FILES)
    graph = FakeGraphProvider()
    await project(graph, FILES)
    monkeypatch.undo()
    want = await whole_build(whole_graph)
    monkeypatch.setattr(si.MethodsByOwner, "of", lambda self, owner: self._plain.get(owner, []))
    got = await prepass_build(graph, 1, 1)
    assert set(got) - set(want), "the old behaviour no longer differs on this input: the test cannot catch the regression"
