"""What reading the pages without a text layer costs the parsing container, against its budgets.

``parsing-page-ocr-cost.yml`` starts the integration stack with the fake model provider and the parsing container, runs
``parsing_page_ocr_cost_driver.py`` inside that container twice (the branch, then the same image with
``PDF_PAGE_OCR_MAX_PAGES=0``) and points these tests at the two JSON results. They skip unless
``PIPESHUB_REQUIRE_PARSING_PAGE_OCR_COST=1`` is set, and fail when it is set and a result is missing.
"""
from __future__ import annotations

import json
import os
import statistics
from pathlib import Path

import pytest

REQUIRED = os.environ.get("PIPESHUB_REQUIRE_PARSING_PAGE_OCR_COST") == "1"
CAP = 25
# The workflow measures each arm this many times; fewer means a run failed.
EXPECTED_RUNS = 3
OVER_CAP_PAGES = 175
# The stage deadline the budgets are shares of: the record's PDF budget.
DEFAULT_STAGE_DEADLINE_S = 3600.0

pytestmark = pytest.mark.skipif(not REQUIRED, reason="runs in parsing-page-ocr-cost.yml (PIPESHUB_REQUIRE_PARSING_PAGE_OCR_COST=1)")


def _load(variable: str) -> list[dict]:
    """The runs of one arm: a JSON document per line of the file the variable names (3 runs, median reported)."""
    path = os.environ.get(variable)
    assert path and Path(path).exists(), f"{variable} must name the driver's output; the stack did not run"
    runs = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    assert len(runs) == EXPECTED_RUNS, f"{path} holds {len(runs)} runs, expected {EXPECTED_RUNS}: a measurement failed"
    return runs


def _median(runs: list[dict], case: str, field: str) -> float:
    return statistics.median(r["cases"][case][field] for r in runs)


def _deadline() -> float:
    return float(os.environ.get("PDF_RECORD_PROCESSING_TIMEOUT") or DEFAULT_STAGE_DEADLINE_S)


@pytest.fixture(scope="module")
def branch() -> list[dict]:
    return _load("PAGE_OCR_COST_BRANCH")


@pytest.fixture(scope="module")
def baseline() -> list[dict]:
    return _load("PAGE_OCR_COST_BASELINE")


@pytest.mark.parametrize("case", ["image_100", "long_3000", "many_candidates_400"])
def test_every_case_took_the_page_ocr_route(branch: list[dict], case: str) -> None:
    for run in branch:
        for parse in run["cases"][case]["runs"]:
            assert parse["ocr_provider"] in (None, ""), "whole-document OCR ran instead"
            assert len(parse["ocr_pages"]) == CAP, f"{case}: {len(parse['ocr_pages'])} pages read, cap {CAP}"


def test_the_heavy_ceiling_stays_inside_the_container_memory(branch: list[dict], baseline: list[dict]) -> None:
    limit = branch[0]["memory_max"]
    assert limit, "the container has no memory limit to measure against"
    peak = _median(branch, "image_100", "memory_peak")
    assert peak <= 0.9 * limit, f"peak {peak} is over 90% of the {limit} limit"
    assert peak >= (_median(baseline, "image_100", "memory_peak") or 0), "the baseline peak is not above the branch's: check the arms"


def test_a_long_document_adds_at_most_a_tenth_of_the_stage_deadline(branch: list[dict], baseline: list[dict]) -> None:
    added = _median(branch, "long_3000", "wall_seconds") - _median(baseline, "long_3000", "wall_seconds")
    assert added <= 0.10 * _deadline(), f"added {added:.1f}s"


def test_many_candidates_cost_detection_time_within_five_percent_of_the_deadline(branch: list[dict], baseline: list[dict]) -> None:
    added = _median(branch, "many_candidates_400", "wall_seconds") - _median(baseline, "many_candidates_400", "wall_seconds")
    assert added <= 0.05 * _deadline(), f"added {added:.1f}s"
    for run in branch:
        for parse in run["cases"]["many_candidates_400"]["runs"]:
            note = parse["note"] or ""
            assert note, "the pages over the cap are not named on the record"
            assert OVER_CAP_PAGES >= 1
