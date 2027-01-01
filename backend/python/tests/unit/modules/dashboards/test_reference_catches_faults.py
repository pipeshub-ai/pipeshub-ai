"""The reference for tiles (``record_query_reference/tiles.py``) notices each way a tile can show a person the wrong
thing. The faults of ``planted_faults.py`` are planted, one at a time, in a step of a stand-in that answers tiles through
the record query; each must be named within 200 generated worlds, and the stand-in with no fault must be called right in
all of them.

The stand-in is test code: no fault touches the product.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.modules.dashboards import stand_in as s
from tests.unit.modules.dashboards.planted_faults import FAULTS, wrong_names
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

WORLDS = 200


@pytest.mark.parametrize("chunk", range(WORLDS // 50))
async def test_a_tile_answered_without_a_fault_is_called_right_in_every_world(chunk: int) -> None:
    for seed in range(chunk * 50, chunk * 50 + 50):
        assert await s.differences(s.Steps(), seed) == [], seed


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_planted_fault_is_named_within_two_hundred_worlds(fault: str) -> None:
    steps, name = FAULTS[fault]
    for seed in range(WORLDS):
        if any(name in found for _, _, found, _, _ in await s.differences(steps, seed)):
            return
    pytest.fail(f"no world of {WORLDS} shows that {fault}")


@pytest.mark.parametrize("by", t.GROUPINGS)
async def test_a_wrong_name_on_a_bar_is_noticed_wherever_there_is_a_bar(by: str) -> None:
    """The keys and the counts are right, so only the comparison of the bars can say it. Past the first 200 worlds it reads
    on until five tiles have had bars: a grouping the generator seldom pairs with a condition every ticket says gets few."""
    with_bars = 0
    for seed in range(WORLDS * 5):
        if seed >= WORLDS and with_bars >= 5:
            break
        case = t.generate_case(seed)
        if case.tile.by != by:
            continue
        noticed = {(request.asker, want) for _, request, _, _, want in await s.differences(wrong_names(), seed)}
        for request in case.requests:
            want = t.expected(case.records, case.tile, request)
            if want.groups:
                with_bars += 1
                assert any(asker == request.asker and seen.groups == want.groups for asker, seen in noticed), (seed, request)
    assert with_bars >= 5


GROUPS = tuple((f"L{n:02}", f"L{n:02}", 30 - n) for n in range(30))
FOUND = tuple(f"r{n}" for n in range(40))


@pytest.mark.parametrize(("reason", "in_any_order"), [("at_least", True), (None, False), ("source_unsettled", False)])
def test_only_a_count_that_did_not_finish_may_show_any_of_its_bars_and_rows(reason: str | None, in_any_order: bool) -> None:
    """It does not know which are the largest or the first, so another choice of the found ones is as right; an invented one,
    a wrong count or a missing one is not."""
    def called_right(kind: str, right: dict[str, object], shown: dict[str, object]) -> bool:
        said = t.Shown("partial" if reason else "ok", reason, value=465.0, total=465)
        return t.WRONG_RESULT not in t.findings(
            replace(said, **shown), replace(said, **right), [], t.Tile(kind, by="labels"), t.Request(w.ADMIN))

    bars, rows = {"groups": GROUPS}, {"rows": FOUND if in_any_order else FOUND[:25]}
    assert called_right(t.BAR, bars, {"groups": GROUPS[:20]})
    assert called_right(t.BAR, bars, {"groups": GROUPS[:20][::-1]}) is in_any_order
    assert called_right(t.BAR, bars, {"groups": GROUPS[10:]}) is in_any_order
    assert not called_right(t.BAR, bars, {"groups": GROUPS[:19]})
    assert not called_right(t.BAR, bars, {"groups": (("L00", "L00", 29), *GROUPS[1:20])})
    assert called_right(t.TABLE, rows, {"rows": FOUND[:25]})
    assert called_right(t.TABLE, rows, {"rows": FOUND[:25][::-1]}) is in_any_order
    assert called_right(t.TABLE, rows, {"rows": FOUND[15:]}) is in_any_order
    assert not called_right(t.TABLE, rows, {"rows": FOUND[:24]})
    assert not called_right(t.TABLE, rows, {"rows": ("gone", *FOUND[:24])})


REFERENCE = """
import sys
from tests.unit.modules.retrieval.record_query_reference import tiles, world
{more}
for seed in range(20):
    case = tiles.generate_case(seed)
    for request in case.requests:
        tiles.expected(case.records, case.tile, request)
print([name for name in sys.modules if name.split(".")[0] == "app"])
"""


@pytest.mark.parametrize(("more", "loads_the_application"), [
    ("", False), ("from tests.unit.modules.retrieval.record_query_reference import memory_store", True),
], ids=["as it is", "with a helper that imports it"])
def test_the_reference_loads_nothing_of_the_application(more: str, loads_the_application: bool) -> None:
    """Asked of a new process, so an import through a helper or at run time is seen too."""
    done = subprocess.run([sys.executable, "-c", REFERENCE.format(more=more)], cwd=Path(t.__file__).parents[5],
                          capture_output=True, text=True, timeout=50, check=False)
    assert done.returncode == 0, done.stderr
    assert (done.stdout.strip().splitlines()[-1] != "[]") is loads_the_application, done.stdout
