"""scripts/verify.sh runs tests/integration with the same --ignore list as the CI job, so a local run does not fail
on the suites that need a service (they fail on purpose without one) and a new ignore is made in both places."""

from __future__ import annotations

import re

from tests.cohesion.support import REPO_ROOT

IGNORE = re.compile(r"--ignore=(tests/integration/\S+?)(?:\s|\\|$)")


def ignores_after(text: str, anchor: str) -> set[str]:
    """The --ignore targets of the command that starts at `anchor` and continues on backslash lines."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if anchor in line and not line.lstrip().startswith("#"))
    block = [lines[start]]
    while block[-1].rstrip().endswith("\\"):
        block.append(lines[start + len(block)])
    return set(IGNORE.findall("\n".join(block)))


def test_the_extractor_reads_a_continued_command_and_skips_comments() -> None:
    text = "# pytest tests/integration \\\n#   --ignore=tests/integration/x\n  pytest tests/integration \\\n  --ignore=tests/integration/a \\\n  --ignore=tests/integration/b/c.py \\\n  -v\n"
    assert ignores_after(text, "pytest tests/integration") == {"tests/integration/a", "tests/integration/b/c.py"}


def test_verify_sh_ignores_what_the_ci_integration_job_ignores() -> None:
    verify = ignores_after((REPO_ROOT / "scripts" / "verify.sh").read_text(), "pytest tests/integration")
    ci = ignores_after((REPO_ROOT / ".github" / "workflows" / "unit-test.yml").read_text(), "tests/integration \\")
    assert verify
    assert verify == ci, f"only in verify.sh: {sorted(verify - ci)}; only in CI: {sorted(ci - verify)}"


SKIP_PRECHECK = re.compile(r"exists (scripts/\w+)\.py\b.*?\[\[ ! -e (scripts/[\w.]+) \]\]")


def test_a_skip_marker_is_named_after_the_guard_it_skips() -> None:
    """A tree opts out of a guard with `<guard script>.skip` next to it, so the marker's name says what it turns off."""
    found = SKIP_PRECHECK.findall((REPO_ROOT / "scripts" / "verify.sh").read_text())
    assert found, "verify.sh has no guard step with a skip marker"
    for script, marker in found:
        assert marker == f"{script}.skip", f"{marker} skips {script}.py; name it {script}.skip"
