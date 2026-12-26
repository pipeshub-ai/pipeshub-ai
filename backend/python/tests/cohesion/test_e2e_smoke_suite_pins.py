"""Every ``--expect-suite`` pin in the e2e smoke workflow matches the number of tests its Playwright spec defines.

``assert_no_skips.py --expect-suite`` wants exactly that many cases, so a pin left behind when a spec gains a test
turns the lane red even when every test passes.
"""

from __future__ import annotations

import re

from tests.cohesion.support import REPO_ROOT

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "e2e-smoke.yml"
E2E_ROOT = REPO_ROOT / "frontend" / "tests" / "e2e"
TEST_CALL = re.compile(r"^\s*test\(", re.M)
PIN = re.compile(r"""--expect-suite\s+(['"])([^'"]+)=(\d+)\1""")


def _pins() -> list[tuple[str, int]]:
    return [(m[2], int(m[3])) for m in PIN.finditer(WORKFLOW.read_text(encoding="utf-8"))]


def test_every_pin_counts_the_tests_its_spec_defines() -> None:
    pins = _pins()
    assert pins, "the e2e smoke workflow pins no suite"
    wrong = []
    for suite, count in pins:
        spec = E2E_ROOT / suite
        assert spec.is_file(), f"{suite} is pinned but is not a spec under frontend/tests/e2e"
        defined = len(TEST_CALL.findall(spec.read_text(encoding="utf-8")))
        if defined != count:
            wrong.append(f"{suite}: pinned {count}, defines {defined}")
    assert not wrong, wrong
