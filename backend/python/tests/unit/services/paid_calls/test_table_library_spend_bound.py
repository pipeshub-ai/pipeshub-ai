"""What the real table library spends per table under an adversarial model.

The library's loops (batching, the split of a poor row batch, the retry budget) stay in the pod, so the pod, not core, decides
how many calls a table makes. Core's ceilings are the second line. This test runs the real library against a model that
answers badly in every way it can (incomplete, unparsable, cut off, failing, random) for generated tables of 1 to 1,200 rows,
as a grid and as row dicts, and bounds what one table spends. The bounds are the basis of the table ceilings.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re

import pytest

from app.modules.parsers.excel.prompt_template import (
    KeyedRowDescription,
    KeyedRowDescriptions,
    TableEnrichment,
    TableSummaryHeaders,
)
from app.services.paid_cache.keys import KIND_TABLE_ROWS
from app.utils import streaming
from app.utils import table_enrichment as te
from app.utils.concurrency import table_row_batch_size

KEY = re.compile(r"^(?:Row \d+ )?\[([A-Z2-7]{4})\]: ", re.M)
LOG = logging.getLogger("p5")
POLICIES = ("full", "drop", "none", "cut", "error", "random")
SEEDS = (20261219, 20261220, 20261221)


class Meter:
    """Stands where ``cached_model_call`` is: counts the library's calls and answers as ``policy`` says."""

    def __init__(self, policy: str, rng: random.Random) -> None:
        self.policy = policy
        self.rng = rng
        self.calls = {"first": 0, "summary": 0, "rows": 0}
        self.row_sum = 0

    async def __call__(self, kind, *, llm, template, rendered, params=None, call=None, encode=None, decode=None,  # noqa: ANN204
                       cacheable=None, config_service=None):
        rng = self.rng
        keys = KEY.findall(rendered)
        flow = (params or {}).get("flow")
        policy = self.policy if self.policy != "random" else rng.choice(["full", "drop", "none", "cut", "error", "full", "drop"])

        def descriptions() -> list[KeyedRowDescription]:
            if policy == "full":
                kept = keys
            elif policy == "drop":
                kept = [k for k in keys if rng.random() < 0.5]
            else:
                kept = []
            return [KeyedRowDescription(key=k, description="d") for k in kept]

        if kind == KIND_TABLE_ROWS:
            self.calls["rows"] += 1
            self.row_sum += len(keys)
            if policy == "cut":
                raise streaming.TruncatedReplyError("cut")
            if policy == "error":
                raise RuntimeError("provider 500")
            return None if policy == "none" else KeyedRowDescriptions(descriptions=descriptions())
        if flow == te._FLOW_COMBINED:
            self.calls["first"] += 1
            if policy == "error":
                raise RuntimeError("provider 500")
            if policy in ("none", "cut"):
                return None
            return TableEnrichment(
                summary=rng.choice(["s", ""]), headers=rng.choice([["a"], []]), header_row_count=rng.choice([0, 1]),
                descriptions=descriptions(),
            )
        self.calls["summary"] += 1
        if policy == "error":
            raise RuntimeError("provider 500")
        return None if policy in ("none", "cut") else TableSummaryHeaders(summary="s", headers=["a"], header_row_count=0)


async def one_grid(meter: Meter, rows: int, cols: int, known: int | None) -> None:
    rng = meter.rng
    grid = [[f"h{c}" for c in range(cols)]] + [[f"{rng.random():.6f}" for _ in range(cols)] for _ in range(rows)]
    await te.enrich_table_grid(object(), grid, logger=LOG, known_header_row_count=known)


async def one_dicts(meter: Meter, rows: int, cols: int) -> None:
    """The CSV and Excel shape: batches of ``table_row_batch_size`` sharing one ``RetryBudget``."""
    rng = meter.rng
    data = [{f"c{c}": f"{rng.random():.6f}" for c in range(cols)} for _ in range(rows)]
    size = table_row_batch_size()
    batches = [data[i : i + size] for i in range(0, len(data), size)]
    budget = te.RetryBudget.for_batches(len(batches))
    await asyncio.gather(*(te.describe_row_dicts(object(), batch, "s", LOG, budget=budget) for batch in batches))


@pytest.mark.parametrize("seed", SEEDS)
async def test_one_table_spends_within_the_basis_of_the_ceilings(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    rng = random.Random(seed)
    batch = table_row_batch_size()
    worst_ratio = 0.0
    tables = 0
    for policy in POLICIES:
        for _ in range(12):
            rows = rng.choice([1, 2, 5, 9, 10, 11, 19, 20, 49, 50, 51, 99, 100, 101, 250, 999, 1000, rng.randint(1, 1200)])
            cols = rng.randint(1, 5)
            for shape in ("grid", "dicts"):
                meter = Meter(policy, rng)
                monkeypatch.setattr(te, "cached_model_call", meter)
                if shape == "grid":
                    await one_grid(meter, rows, cols, rng.choice([None, 0, 1]))
                else:
                    await one_dicts(meter, rows, cols)
                tables += 1
                nominal = math.ceil(rows / batch)
                where = f"seed={seed} policy={policy} shape={shape} rows={rows} calls={meter.calls}"
                assert meter.calls["first"] <= 1 and meter.calls["summary"] <= 1, where
                assert meter.calls["rows"] <= 2 * nominal + 4, where
                assert meter.row_sum <= 3 * rows, where
                worst_ratio = max(worst_ratio, meter.row_sum / rows)
    assert tables == len(POLICIES) * 12 * 2
    assert worst_ratio <= 3.0
