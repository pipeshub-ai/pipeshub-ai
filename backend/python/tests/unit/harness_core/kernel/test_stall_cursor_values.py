"""The repeat rule of the stall guard compares results without the value of a long opaque cursor.

A listing prints a new cursor for the same page each time, so the same page asked for again is no progress. Any other
difference between two results of the same call is, a short cursor included.
"""

from __future__ import annotations

import json
import random
import string

import pytest

from harness_core.kernel.core.messages import TextPart
from harness_core.kernel.core.stall import (
    STALL_REPEAT_ROUNDS,
    RoundCall,
    StallState,
    next_stall,
    stalled,
)

_CHARACTERS = string.ascii_letters + string.digits + "-_"


def _sealed(seed: int, length: int = 48) -> str:
    return "".join(random.Random(seed).choices(_CHARACTERS, k=length))


def _stops_after(results: list[object]) -> int | None:
    """The round the guard stops at when one call, with the same arguments, returns these results in turn."""
    state = StallState()
    for done, result in enumerate(results, 1):
        state = next_stall(state, [RoundCall("find", "same arguments", False, result)])
        if stalled(state):
            return done
    return None


_PAGES = {
    "printed call": lambda n: f'- r1\nMore records may exist: find(id="t1", cursor="{_sealed(n)}")',
    "JSON": lambda n: json.dumps({"records": ["r1"], "nextCursor": _sealed(n)}),
    "JSON inside JSON": lambda n: json.dumps({"text": json.dumps({"next_cursor": _sealed(n)})}),
    "text part": lambda n: [TextPart(text=f'- r1 cursor="{_sealed(n)}"')],
    "place of a walk, dated": lambda n: f'cursor="s{_sealed(n, 50 + n)}~0123456789"',
}


@pytest.mark.parametrize("page", _PAGES.values(), ids=_PAGES)
def test_the_same_page_with_another_long_cursor_is_no_progress(page) -> None:
    assert page(1) != page(2)
    assert _stops_after([page(n) for n in range(12)]) == STALL_REPEAT_ROUNDS


@pytest.mark.parametrize(("one", "other"), [
    ("listed r1", "listed r2"),
    ('{"done": 1, "total": 9}', '{"done": 2, "total": 9}'),
    ('{"lines": [], "nextCursor": "1200"}', '{"lines": [], "nextCursor": "1300"}'),
    ('{"step": "running", "cursor": "page-2"}', '{"step": "running", "cursor": "page-3"}'),
    ('cursor="1700000000:rec1"', 'cursor="1700000001:rec2"'),
    ('{"next_cursor": "dXNlcjpVMDYxTkZUVDI="}', '{"next_cursor": "dXNlcjpVMEc5V0ZYTlo="}'),
    ('const cursor = "left";', 'const cursor = "right";'),
    (f'cursor="{_sealed(1)}", limit=2', f'cursor="{_sealed(1)}", limit=3'),
    (f'cursor="{_sealed(1)}"', "That was the last page."),
    (f'cursor="s{_sealed(1, 60)}~0123456789"', f'cursor="s{_sealed(1, 60)}~9876543210"'),
    (f'digest="{_sealed(1)}"', f'digest="{_sealed(2)}"'),
])
def test_any_other_difference_between_two_results_is_progress(one: str, other: str) -> None:
    assert _stops_after([one, other] * 6) is None
    assert _stops_after([one] * 6) == STALL_REPEAT_ROUNDS


def test_a_cursor_the_model_sends_counts() -> None:
    state = StallState()
    for n in range(12):
        state = next_stall(state, [RoundCall("find", f"with cursor {n}", False, f'nothing here yet, cursor="{_sealed(n)}"')])
    assert not stalled(state)
