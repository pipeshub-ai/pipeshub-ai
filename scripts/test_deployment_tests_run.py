"""Every test script under deployment/ and scripts/ is run by some workflow.

A script nothing runs goes stale unseen: image_signature_test.sh kept expecting what install.sh no longer did.
A workflow runs one by naming it in a command (from the step's working-directory, if it has one), by `unittest discover`
over its folder, or through one of the runners in RUNNERS. A `paths:` filter, a comment, a step with `if: false`,
`bash -n` and `|| true` do not count. Loops are not read: name each script.

Run: python3 -m unittest discover -s scripts -p 'test_deployment_tests_run.py'
"""

from __future__ import annotations

import re
import subprocess
import unittest
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent

# Runner -> what it runs, each with the text in the runner that does it.
RUNNERS = {
    "scripts/run_script_tests.py": {"scripts/test_*.py": 'scripts.rglob("test_*.py")'},
    "deployment/helm/tests/check_chart.sh": {
        "deployment/helm/tests/test_*.py": "python3 ../tests/run_tests.py",
        "deployment/helm/tests/kind_setup_data_test.sh": "bash ../tests/kind_setup_data_test.sh",
    },
}

# The file a runner hands the finding to, and the line there that finds them.
FINDERS = {"deployment/helm/tests/run_tests.py": 'TESTS.glob("test_*.py")'}

# Not run by any workflow, and why. Do not add a test that needs no Docker.
NOT_RUN = {
    "deployment/docker-compose/tests/store_auth_test.sh": "needs Docker: it starts the real stores",
}

_PATH_ITEM = re.compile(r"""^\s*-\s+(['"]?)[^\s'"]+\1\s*$""")
_DISCOVER = re.compile(r"""unittest\s+discover\s+-s\s+(\S+)(?:\s+-v)?(?:\s+-p\s+(['"]?)([^\s'"]+)\2)?""")


def without_comment(line: str) -> str:
    """The line up to a `#` that starts a comment: one at the start of a word and outside quotes."""
    quote = ""
    for at, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            # A `'` inside a word is an apostrophe (a step's name), not the start of a string.
            quote = char if at == 0 or not line[at - 1].isalnum() else ""
        elif char == "#" and (at == 0 or line[at - 1].isspace()):
            return line[:at]
    return line


def commands(workflow: str) -> str:
    """The workflow without its comments and its list items that are only a path."""
    return "\n".join(
        without_comment(line) for line in workflow.splitlines()
        if not _PATH_ITEM.match(line)
    )


def runs(text: str, path: str) -> bool:
    """Named as a command whose failure fails the step."""
    start = r"""(?:^\s*|\brun:\s*|\b(?:bash|sh|python3?)\s+(?:-(?![a-zA-Z]*n)\S+\s+)*)["']?(?:\./)?"""
    ignored = r"(?![^\n]*\|\|\s*(?:true|:)(?!\w))"
    return re.search(start + re.escape(path) + r"(?![\w.-])" + ignored, text, re.MULTILINE) is not None


def steps(text: str) -> list[tuple[str, str]]:
    """Each step's text with its working-directory, without the steps that `if: false` turns off."""
    found = []
    for step in re.split(r"(?m)^(?=\s*- (?:name|run|uses|id|if|env|shell|working-directory):)", text):
        if re.search(r"(?m)^\s*(?:- )?if:\s*(?:false|\$\{\{\s*false\s*\}\})\s*$", step):
            continue
        folder = re.search(r"""(?m)^\s*(?:- )?working-directory:\s*['"]?(?:\./)?([^\s'"]+)""", step)
        found.append((step, folder.group(1).rstrip("/") + "/" if folder else ""))
    return found


def a_step_runs(found: list[tuple[str, str]], path: str) -> bool:
    return any(runs(step, path) or (folder and path.startswith(folder) and runs(step, path[len(folder):]))
               for step, folder in found)


def matches(path: str, pattern: str) -> bool:
    """fnmatch within one folder: `*` does not cross a `/`."""
    file, glob = PurePosixPath(path), PurePosixPath(pattern)
    return file.parent == glob.parent and fnmatchcase(file.name, glob.name)


def covered_patterns(text: str, tests: list[str]) -> list[str]:
    found = steps(text)
    patterns = [f"{folder.rstrip('/')}/{pattern or 'test*.py'}"
                for step, _ in found for folder, _, pattern in _DISCOVER.findall(step)]
    for runner, what in RUNNERS.items():
        if a_step_runs(found, runner):
            patterns += list(what)
    return patterns + [test for test in tests if a_step_runs(found, test)]


def test_scripts() -> list[str]:
    listed = subprocess.run(["git", "ls-files", "-z", "--", "deployment", "scripts"],
                            cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [p for p in listed.split("\0") if re.search(r"(?:_test|/test_[^/]*)\.(?:sh|py)$", p)]


class EveryTestScriptRuns(unittest.TestCase):
    def test_every_one_is_run_by_a_workflow(self) -> None:
        tests = test_scripts()
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        text = "\n".join(commands(w.read_text(encoding="utf-8")) for w in workflows)
        patterns = covered_patterns(text, tests)
        unrun = [t for t in tests if t not in NOT_RUN and not any(matches(t, p) for p in patterns)]
        self.assertEqual(unrun, [], "add each to a workflow (deployment tests: validate-docker-compose in main.yml)")
        stale = [t for t in NOT_RUN if t not in tests or any(matches(t, p) for p in patterns)]
        self.assertEqual(stale, [], "no longer true: take these out of NOT_RUN")

    def test_the_runners_still_run_what_they_are_credited_with(self) -> None:
        for runner, what in RUNNERS.items():
            source = (ROOT / runner).read_text(encoding="utf-8")
            for pattern, line in what.items():
                self.assertIn(line, source, f"{runner} no longer runs {pattern}")
        for finder, line in FINDERS.items():
            self.assertIn(line, (ROOT / finder).read_text(encoding="utf-8"), f"{finder} no longer finds every test")

    def test_a_path_filter_or_a_comment_is_not_a_run(self) -> None:
        text = commands("on:\n  paths:\n    - 'deployment/a_test.sh'\n    - deployment/a_test.sh\n# bash deployment/a_test.sh\n")
        self.assertFalse(runs(text, "deployment/a_test.sh"))
        for command in ("run: bash deployment/a_test.sh", "run: deployment/a_test.sh", "  bash deployment/a_test.sh --x"):
            self.assertTrue(runs(commands(command), "deployment/a_test.sh"), command)
        self.assertFalse(runs("run: bash deployment/a_test.sh.orig", "deployment/a_test.sh"))
        for command in ("run: echo skip # bash deployment/a_test.sh", "  true #bash deployment/a_test.sh"):
            self.assertFalse(runs(commands(command), "deployment/a_test.sh"), command)
        for command in ('run: echo "#1" && bash deployment/a_test.sh', "run: echo ${x#y} && bash deployment/a_test.sh"):
            self.assertTrue(runs(commands(command), "deployment/a_test.sh"), command)

    def test_what_a_step_does_with_it_counts(self) -> None:
        path = "deployment/native/a_test.sh"
        for step in (f"- run: bash ./{path}", f"- name: x\n  working-directory: deployment/native\n  run: bash a_test.sh",
                     f"- run: bash -x {path} || exit 1"):
            self.assertTrue(a_step_runs(steps(step), path), step)
        for step in (f"- name: x\n  if: false\n  run: bash {path}", f"- if: ${{{{ false }}}}\n  run: bash {path}",
                     f"- run: bash -n {path}", f"- run: bash {path} || true",
                     f"- name: x\n  working-directory: deployment/helm\n  run: bash a_test.sh"):
            self.assertFalse(a_step_runs(steps(step), path), step)


if __name__ == "__main__":
    unittest.main()
