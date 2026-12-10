"""The unit-test workflow's LibreOffice step pins each suite's case count to what pytest collects.

A pin that trails its suite fails the modules job even when every case passes: test_chat_ppt gained two
profile-cleanup cases and its pin stayed at six.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys

import pytest
import yaml

from tests.cohesion.support import PYTHON_ROOT, REPO_ROOT

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "unit-test.yml"
STEP = "LibreOffice conversion suite ran in full"
# -q on top of the ini's -q prints "path: count"; a plain -q run prints one "path::case" line per case.
CASE = re.compile(r"^(tests/\S+\.py)(?:: (\d+)$|::)", re.M)


def _pins() -> dict[str, int]:
    steps = next(job["steps"] for job in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
                 if any(s.get("name") == STEP for s in job.get("steps", [])))
    words = shlex.split(next(s["run"] for s in steps if s.get("name") == STEP).replace("\\\n", " "))
    pins = (words[i + 1].rsplit("=", 1) for i, w in enumerate(words) if w == "--expect-suite")
    return {suite: int(count) for suite, count in pins}


# Collecting the two suites imports the parser stack, which takes most of the default 30 s on a cold runner.
@pytest.mark.timeout(120)
def test_each_libreoffice_suite_pin_matches_the_collected_cases() -> None:
    pins = _pins()
    assert pins, f"the {STEP!r} step pins its suites"
    files = [suite.replace(".", "/") + ".py" for suite in pins]
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *files],
        cwd=PYTHON_ROOT, capture_output=True, text=True, timeout=100, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    collected: dict[str, int] = {}
    for path, count in CASE.findall(out.stdout):
        suite = path.removesuffix(".py").replace("/", ".")
        collected[suite] = collected.get(suite, 0) + (int(count) if count else 1)
    assert collected == pins, f"pinned {pins}, collected {collected}"
