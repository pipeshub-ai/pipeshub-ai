"""Gate evaluators for the embedding-throughput harness. Each returns a verdict with a reason code, never a bare boolean.

Reason codes: ``under_target`` (the provider-side accepted rate is below the target share of the binding limit),
``throttled`` (the provider answered 429 to at least ``max_429_pct`` of the requests offered in the window),
``failed_records`` (a record failed), ``over_limit_60s`` / ``over_limit_10s`` (the load *offered* to the provider in some
window was above the limit), ``query_throttled`` (a query was answered 429), ``unexpected_pass`` and ``unexpected_reason``
(the expected-failure check below).

The measured window is the middle 80% of the run (``window.lo_frac`` .. ``window.hi_frac`` of the duration), the same
window for rates and for 429s. Offered load counts every request received, 429s included.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from tests.perf.indexing_throughput import fake_provider as fp

BUDGETS_PATH = Path(__file__).with_name("budgets.json")


def budgets() -> dict[str, Any]:
    return json.loads(BUDGETS_PATH.read_text())


def middle_window(duration_s: float, b: dict[str, Any] | None = None) -> tuple[int, int]:
    w = (b or budgets())["window"]
    return int(duration_s * w["lo_frac"]), int(duration_s * w["hi_frac"])


def window_totals(timeline: dict[int, list[int]], lo: int, hi: int) -> dict[str, int]:
    """Sum the timeline columns over seconds ``lo <= s < hi``."""
    out = dict.fromkeys(fp.COLUMN_NAMES, 0)
    for s, row in timeline.items():
        if lo <= s < hi:
            for i, name in enumerate(fp.COLUMN_NAMES):
                out[name] += row[i]
    return out


def _verdict(reasons: list[str], numbers: dict[str, Any]) -> dict[str, Any]:
    return {"verdict": "FAIL" if reasons else "PASS", "reasons": reasons, "numbers": numbers}


def evaluate_t1(row: dict[str, Any], b: dict[str, Any] | None = None) -> dict[str, Any]:
    """The three numbers of a throughput row together: >= target % of the binding limit, 429s < limit, 0 failed records (middle 80%).

    ``row`` is a scenario result (see ``driver.run_scenario``): ``timeline`` {second: [columns]}, ``duration_s``, ``rpm``,
    ``tpm`` and ``records_failed``.
    """
    b = b or budgets()
    t1 = b["t1"]
    lo, hi = middle_window(row["duration_s"], b)
    secs = max(1, hi - lo)
    tl = {int(k): v for k, v in row["timeline"].items()}
    w = window_totals(tl, lo, hi)
    accepted_req = w["offered_requests"] - w["limited_requests"]
    rpm = accepted_req * 60 / secs
    tpm = w["accepted_tokens"] * 60 / secs
    pct = 100 * max(rpm / row["rpm"], tpm / row["tpm"])
    rate_429 = 100 * w["limited_requests"] / w["offered_requests"] if w["offered_requests"] else 0.0
    reasons: list[str] = []
    floor = t1.get("min_pct_by_case", {}).get(row.get("case"), t1["min_pct_of_limit"])
    if pct < floor:
        reasons.append("under_target")
    if rate_429 >= t1["max_429_pct"]:
        reasons.append("throttled")
    if row["records_failed"] > t1["max_failed_records"]:
        reasons.append("failed_records")
    return _verdict(reasons, {
        "window_s": [lo, hi], "pct_binding_limit": round(pct, 1), "rate_429_pct": round(rate_429, 2),
        "records_failed": row["records_failed"], "achieved_rpm": round(rpm), "achieved_tpm": round(tpm),
        "offered_requests": w["offered_requests"], "limited_requests": w["limited_requests"],
    })


def evaluate_window(row: dict[str, Any], b: dict[str, Any] | None = None) -> dict[str, Any]:
    """Never over the limit: the load offered in every 60 s window is at most ``max_ratio_60s`` x the limit (RPM and TPM).

    The 10 s windows are reported, and judged only when the scenario says so (``check_10s``).
    """
    b = b or budgets()
    ratio = b["never_over"]["max_ratio_60s"]
    tl = {int(k): v for k, v in row["timeline"].items()}
    off_req = {s: r[fp.OFF_REQ] for s, r in tl.items() if r[fp.OFF_REQ]}
    off_tok = {s: r[fp.OFF_TOK] for s, r in tl.items() if r[fp.OFF_TOK]}
    req60, tok60 = fp.window_max(off_req, 60), fp.window_max(off_tok, 60)
    req10, tok10 = fp.window_max(off_req, 10), fp.window_max(off_tok, 10)
    reasons: list[str] = []
    if req60 > ratio * row["rpm"] or tok60 > ratio * row["tpm"]:
        reasons.append("over_limit_60s")
    if row.get("check_10s") and (req10 > ratio * row["rpm"] / 6 or tok10 > ratio * row["tpm"] / 6):
        reasons.append("over_limit_10s")
    return _verdict(reasons, {
        "offered_requests_60s": req60, "offered_tokens_60s": tok60, "offered_requests_10s": req10, "offered_tokens_10s": tok10,
        "ratio_requests_60s": round(req60 / row["rpm"], 3), "ratio_tokens_60s": round(tok60 / row["tpm"], 3),
    })


def evaluate_search(row: dict[str, Any], b: dict[str, Any] | None = None) -> dict[str, Any]:
    """Search headroom: no query was answered 429, and (once the query p95 baseline is measured) query p95 <= 1.1 x that baseline."""
    b = b or budgets()
    reasons: list[str] = []
    if row["query_limited"] > 0:
        reasons.append("query_throttled")
    base = b["baselines"].get("query_p95_ms")
    p95 = row.get("query_p95_ms")
    if base is not None and p95 is not None and p95 > b["search"]["max_p95_ratio"] * base:
        reasons.append("query_slow")
    return _verdict(reasons, {"query_limited": row["query_limited"], "query_p95_ms": p95, "query_p95_baseline_ms": base})


def limiter_in_tree() -> bool:
    """Whether this tree has the embedding rate limiter (the harness file is the same in trees with and without it)."""
    return importlib.util.find_spec("app.services.llm_gateway.embed_rate") is not None


def expected_failures(b: dict[str, Any] | None = None) -> dict[str, Any]:
    """The rows that must FAIL here: those of ``budgets.json`` while the tree has no limiter, none once it has one."""
    return {} if limiter_in_tree() else (b or budgets())["expected_fail_before_limiter"]


def check_expected_fail(case_id: str, verdict: dict[str, Any], b: dict[str, Any] | None = None,
                        window: dict[str, Any] | None = None) -> list[str]:
    """Problems with a result that must be a FAIL on today's code, as ``reason: text`` lines (empty when it is as expected).

    The row must FAIL; every reason it gives must be one the row is allowed to give (``allowed`` is wider than ``any_of`` on purpose, see ``expected_fail_note`` in ``budgets.json``); and at least one must be one the row is
    expected to give. In a tree with the limiter the row is a required PASS instead (``expected_failures``).
    """
    b = b or budgets()
    spec = b["expected_fail_before_limiter"][case_id]
    reasons = verdict["reasons"]
    problems: list[str] = []
    if verdict["verdict"] != "FAIL":
        problems.append(f"unexpected_pass: {case_id} passed ({verdict['numbers']}); it is expected to fail with one of {spec['any_of']}")
        return problems
    stray = [r for r in reasons if r not in spec["allowed"]]
    if stray:
        problems.append(f"unexpected_reason: {case_id} failed with {stray}, allowed {spec['allowed']}")
    stray_window = [r for r in (window or {}).get("reasons", []) if r not in spec["allowed"]]
    if stray_window:
        problems.append(f"unexpected_reason: {case_id} window gate reported {stray_window}, allowed {spec['allowed']}")
    if not set(reasons) & set(spec["any_of"]):
        problems.append(f"unexpected_reason: {case_id} failed with {reasons}, expected at least one of {spec['any_of']}")
    return problems
