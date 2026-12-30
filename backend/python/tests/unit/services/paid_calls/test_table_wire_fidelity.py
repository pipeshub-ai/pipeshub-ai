"""A row batch's prompt survives the wire.

The pod sends each template variable as the exact string the template would interpolate, and the row keys it computed. Core
formats the site's template with them, so the prompt core renders, and with it the cache key, equals the prompt the pod would
have rendered. Keys recomputed in core after JSON would differ for a ``None`` or ``bool`` column title and for a tuple value:
the negative control below shows it.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from app.modules.parsers.excel.prompt_template import (
    KeyedRowDescription,
    KeyedRowDescriptions,
    keyed_row_text_prompt,
)
from app.services.paid_calls.interface import TablePurpose
from app.utils import table_enrichment as te
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)

SEEDS = (101, 202, 303)
BATCHES = 40


def value(rng: random.Random) -> Any:  # noqa: ANN401
    return rng.choice([
        lambda: rng.random(), lambda: float("nan"), lambda: float("inf"), lambda: -0.0, lambda: 10 ** rng.randint(0, 40),
        lambda: None, lambda: True, lambda: "x" * rng.randint(0, 400), lambda: "\ud800lone", lambda: "é \x00\t",
        lambda: [1, (2, 3)], lambda: (1, 2), lambda: {"n": 1.5}, lambda: 1e308 * 10, lambda: 12345678901234567890.0,
    ])()


def column(rng: random.Random) -> Any:  # noqa: ANN401
    return rng.choice([lambda: f"c{rng.randint(0, 5)}", lambda: rng.randint(0, 9), lambda: None, lambda: 1.5, lambda: True])()


def batches(seed: int) -> list[list[dict]]:
    rng = random.Random(seed)
    return [
        [{column(rng): value(rng) for _ in range(rng.randint(1, 5))} for _ in range(rng.randint(1, 12))] for _ in range(BATCHES)
    ]


def pod_variables(rows: list[dict]) -> dict[str, Any] | None:
    """What ``_call_row_batch`` builds in the pod; ``None`` when the batch cannot be sent in process either."""
    try:
        keys = te.row_keys(rows)
        text = te.format_rows_with_keys(rows, keys)
        text.encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError):
        return None
    return {"table_summary": "A table.", "row_count": len(rows), "keyed_rows_data": text, "keys": list(keys)}


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_prompt_core_renders_equals_the_prompt_the_pod_would_render(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    seen: list[str] = []

    def spy(schema: type, messages: list, _n: int) -> Any:  # noqa: ANN401
        if schema is KeyedRowDescriptions:
            seen.append("\n".join(str(getattr(m, "content", m)) for m in messages))
            return KeyedRowDescriptions(descriptions=[KeyedRowDescription(key=k, description="d") for k in _keys_of(messages)])
        return None

    install_provider(monkeypatch, Provider(behave=spy))
    remote = await open_remote()
    sent = 0
    with paid_cache(monkeypatch):
        for rows in batches(seed):
            given = pod_variables(rows)
            if given is None:
                continue
            expected = "\n".join(
                str(m.content) for m in keyed_row_text_prompt.format_messages(
                    table_summary=given["table_summary"], row_count=given["row_count"], keyed_rows_data=given["keyed_rows_data"],
                )
            )
            before = len(seen)
            await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, given)
            assert len(seen) == before + 1 and seen[-1] == expected
            sent += 1
    assert sent >= BATCHES // 4, f"too few generated batches were sendable ({sent}): the generator is not exercising the wire"


def _keys_of(messages: list) -> list[str]:
    from tests.support.table_model import keyed_rows

    return [k for k, _r in keyed_rows(messages)]


def test_negative_control_keys_recomputed_after_json_differ() -> None:
    """The reason the pod's keys travel with the call: a column title of ``None`` or a tuple value does not survive JSON, so
    keys recomputed in core would not be the pod's (and the answer would not align)."""
    rows = [{None: True, "b": (1, 2)}, {"a": [1, (2, 3)]}]
    pod_keys = te.row_keys(rows)
    after_json = json.loads(json.dumps({"rows": rows}))["rows"]
    assert te.row_keys(after_json) != pod_keys
