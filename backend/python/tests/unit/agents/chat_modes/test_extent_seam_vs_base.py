"""Opt-in gate run: does this tree change today's whole-read turn against a base commit? The generated Private-mode
turns of `extent_worlds.py` run with no judge on the base commit's code (read from git, in a process of its own) and
on this tree's, and must leave exactly the same state, goal, mapper refs, answer-label ledger, images, history reseeds
and log lines. This tree's negative controls must differ from the base. The base's per-branch counts are printed.

It runs only when `PIPESHUB_EXTENT_DIFF_BASE` names the base commit, and skips with that reason otherwise: CI does
not pin a commit, because every later change to placement, refs, the ledger or the logs would fail it. Run it for any
change that touches the whole-read path, from `backend/python`:

    git fetch --no-tags --depth=1 https://github.com/pipeshub-ai/pipeshub-ai.git <base sha>   # a shallow checkout
    PIPESHUB_EXTENT_DIFF_BASE=<base sha> pytest tests/unit/agents/chat_modes/test_extent_seam_vs_base.py -s

The CI test that judges change nothing on this tree's own code is `test_extent_seam_differential.py`.
"""

from __future__ import annotations

import collections
import io
import os
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from tests.unit.agents.chat_modes import extent_worlds as worlds

BASE_ENV = "PIPESHUB_EXTENT_DIFF_BASE"
PYTHON_ROOT = Path(__file__).resolve().parents[4]
REPO = PYTHON_ROOT.parents[1]
# The packages the application imports from its own tree.
PACKAGES = ("backend/python/app", "backend/python/harness_core", "backend/python/harness_engines")
CONTROLS = ("control:drop_no_target_log", "control:shrink_history")

pytestmark = [
    pytest.mark.timeout(300),
    pytest.mark.skipif(
        not os.environ.get(BASE_ENV),
        reason=f"opt-in gate run: set {BASE_ENV}=<base commit sha> to compare this tree's turns with that commit's "
        "(how: this module's docstring)",
    ),
]


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict[str, Any]]]:
    base = os.environ[BASE_ENV]
    root = tmp_path_factory.mktemp("extent_vs_base")
    try:
        archive = subprocess.run(
            ["git", "-C", str(REPO), "archive", "--format=tar", base, *PACKAGES],
            capture_output=True, check=True, timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.fail(f"{base} is not readable here ({type(exc).__name__}): git fetch it first (see the module docstring)")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(root / "base", filter="data")
    process = worlds.start(root / "base" / "backend" / "python", root / "base_turns", ("none",))
    try:
        branch = worlds.run_modes(PYTHON_ROOT, root / "branch", ("none", *CONTROLS))
        worlds.finish(process)
    finally:
        if process.poll() is None:
            process.kill()
    return {"base": worlds.read(root / "base_turns", "none"), **branch}


def test_no_judges_change_todays_turn(runs: dict[str, list[dict[str, Any]]], capsys: pytest.CaptureFixture[str]) -> None:
    counts = collections.Counter(t["branch"] for t in runs["base"])
    counts["reseeded_read"] = sum(worlds.reseeded_read(t) for t in runs["base"])
    with capsys.disabled():
        print(f"\nbase {os.environ[BASE_ENV]}: {len(runs['base'])} worlds, per branch {dict(sorted(counts.items()))}")
    assert worlds.differences(runs["base"], runs["none"]) == []


@pytest.mark.parametrize("control", CONTROLS)
def test_the_comparison_sees_a_changed_turn(runs: dict[str, list[dict[str, Any]]], control: str) -> None:
    assert len(worlds.differences(runs["base"], runs[control])) > 0
