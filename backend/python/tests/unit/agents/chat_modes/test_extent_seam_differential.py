"""Judges that change nothing change nothing, on this tree's code: generated Private-mode turns (`extent_worlds.py`)
run with no judge and with every judge mix (judges that keep, abstain on a timeout, an error, a busy model or a
CancelledError of their own, answer what is not a verdict or a verdict for the other kind of turn, or answer in shadow
only), and each mix must leave exactly the no-judge turn: state, goal, mapper refs, answer-label ledger, images,
history reseeds and log lines (the extent line aside). This guards the seam's decision step, which must write nothing,
and the rule that only an applied, applicable verdict changes a turn.

Negative controls are turns broken on purpose (a dropped log line, a shrunk history, a decision that writes): each
must differ from the no-judge turn, or the comparison proves nothing. The worlds must reach every branch of the
whole-read path, the history reseed and the judges' candidates at least `MIN_PER_BRANCH` times on this tree, and a
read that does not fit must show what an ordinary turn shows.

Whether a change alters today's turn against an earlier commit is the opt-in gate run in `test_extent_seam_vs_base.py`.
"""

from __future__ import annotations

import collections
from pathlib import Path
from typing import Any

import pytest

from tests.unit.agents.chat_modes import extent_worlds as worlds

PYTHON_ROOT = Path(__file__).resolve().parents[4]
BRANCHES = ("no_target", "not_fit", "not_in_part", "read", "read_fails")
MIN_PER_BRANCH = 20
CONTROLS = ("control:drop_no_target_log", "control:shrink_history", "control:leaky_decision")
MODES = ("none", "ordinary", *worlds.JUDGE_MIXES, *CONTROLS)

pytestmark = pytest.mark.timeout(300)


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict[str, Any]]]:
    return worlds.run_modes(PYTHON_ROOT, tmp_path_factory.mktemp("extent_differential") / "branch", MODES)


def test_every_branch_of_the_whole_read_is_reached(runs: dict[str, list[dict[str, Any]]]) -> None:
    counts = collections.Counter(t["branch"] for t in runs["none"])
    counts["reseeded_read"] = sum(worlds.reseeded_read(t) for t in runs["none"])
    assert all(counts[branch] >= MIN_PER_BRANCH for branch in (*BRANCHES, "reseeded_read")), counts


def test_the_worlds_carry_notices_and_later_turns() -> None:
    specs = [worlds.world(seed) for seed in worlds.SEEDS]
    notices = collections.Counter(spec["notice"] for spec in specs)
    assert all(notices[name] >= 20 for name in ("filter_notice", "failure_notice", "incomplete_notice")), notices
    assert sum(spec["earlier_turn"] and spec["needs_whole"] for spec in specs) >= 20


def test_a_read_that_does_not_fit_shows_the_ordinary_evidence(runs: dict[str, list[dict[str, Any]]]) -> None:
    """A whole-document turn whose read does not fit shows the passages, refs and results an ordinary turn shows."""
    def shown(turn: dict[str, Any]) -> tuple[Any, ...]:
        state = turn["turn"]["state"]
        return state["private_evidence"], state["citation_ref_mapper"], state["final_results"]

    ordinary = {t["seed"]: t for t in runs["ordinary"]}
    not_fit = [t for t in runs["none"] if t["branch"] == "not_fit"]
    assert len(not_fit) >= MIN_PER_BRANCH
    assert [t["seed"] for t in not_fit if shown(t) != shown(ordinary[t["seed"]])] == []


@pytest.mark.parametrize("mix", worlds.JUDGE_MIXES)
def test_abstaining_judges_change_nothing(runs: dict[str, list[dict[str, Any]]], mix: str) -> None:
    """Judges enabled (one applied, two shadow) that keep the decision, abstain, answer what is not a verdict or a
    verdict for the other kind of turn, or (in shadow only) the verdict that would apply: the turn is the no-judge
    turn; only the extent line is added."""
    assert worlds.differences(runs["none"], runs[mix]) == []
    kinds = collections.Counter(kind for t in runs[mix] for kind in t["judged"])
    assert kinds["decided"] >= MIN_PER_BRANCH and kinds["candidate"] >= MIN_PER_BRANCH, kinds


@pytest.mark.parametrize("control", CONTROLS)
def test_the_differential_sees_a_changed_turn(runs: dict[str, list[dict[str, Any]]], control: str) -> None:
    """Negative controls: a turn that drops its no-target log line, shrinks the history before the seam, or decides
    through today's placement on a shallow copy of the state (which reaches the live ledger)."""
    assert len(worlds.differences(runs["none"], runs[control])) > 0
