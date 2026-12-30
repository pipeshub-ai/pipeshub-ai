"""Every test script under deployment/ and scripts/ is run by some workflow.

A script nothing runs goes stale unseen: image_signature_test.sh kept expecting what install.sh no longer did.
A workflow runs one by naming it in a command (from the step's working-directory, if it has one), by `unittest discover`
over its folder, or through one of the runners in RUNNERS. A `paths:` filter, a comment, `bash -n`, and a job or step
with `if: false` or `continue-on-error: true` do not count. The scripts are read as lines, not as shell: a line with
`|| true` on it counts for nothing, whatever the `|| true` belongs to, and loops and groups are not read. Give each test
a plain line of its own; when in doubt this reports a test as not run, which is seen, rather than as run. Needs PyYAML.

Run: python3 -m unittest discover -s scripts -p 'test_deployment_tests_run.py'
"""

from __future__ import annotations

import posixpath
import re
import shlex
import subprocess
import tempfile
import unittest
from fnmatch import fnmatchcase
from itertools import takewhile
from pathlib import Path, PurePosixPath
from textwrap import indent

import yaml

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

_SHELLS = {"bash", "sh", "python", "python3"}
_ENDS = ";|&()<>"


def without_comment(line: str) -> str:
    """The line up to a `#` that starts a comment: one at the start of a word and outside quotes."""
    quote = ""
    for at, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            # A `'` inside a word is an apostrophe, not the start of a string.
            quote = char if at == 0 or not line[at - 1].isalnum() else ""
        elif char == "#" and (at == 0 or line[at - 1].isspace()):
            return line[:at]
    return line


def counts(part: dict) -> bool:
    """Not a job or step that `if: false` turns off or whose failure `continue-on-error: true` hides."""
    def value(key: str) -> str:  # written plainly, quoted or as an expression
        return re.sub(r"^\$\{\{(.*)\}\}$", r"\1", str(part.get(key, "")).strip()).strip().lower()

    return value("if") != "false" and value("continue-on-error") != "true"


def steps(workflow: str) -> list[tuple[str, str]]:
    """Each step's `run` script with its working-directory, without the jobs and steps that do not count."""
    def folder(part: dict) -> str:
        return ((part.get("defaults") or {}).get("run") or {}).get("working-directory", "")

    document = yaml.safe_load(workflow)
    found = []
    for job in (document.get("jobs") or {}).values():
        for step in job.get("steps") or () if counts(job) else ():
            if "run" in step and counts(step):
                found.append((str(step["run"]), step.get("working-directory") or folder(job) or folder(document)))
    return found


def commands(script: str) -> list[list[str]]:
    """The words of each command in a script, without the lines that hide a failure with `|| true`."""
    found = []
    script = re.sub(r"\\\n", " ", "\n".join(map(without_comment, script.splitlines())))
    for line in re.sub(r"(&&|\|)[ \t]*\n", r"\1 ", script).splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=_ENDS)
        lexer.whitespace_split, lexer.commenters = True, ""
        try:
            words = list(lexer)
        except ValueError:  # a quote that goes on in the next line
            continue
        if any(word == "||" and then in ("true", ":") for word, then in zip(words, words[1:])):
            continue
        command: list[str] = []
        target = False  # the next word is the file of a redirection
        for word in [*words, ";"]:
            if word and not word.strip(_ENDS):
                target = bool(re.fullmatch(r"&?[<>]+[&|]?", word))
                if target:
                    if command and command[-1].isdigit():  # the 2 of `2>`
                        command.pop()
                    continue
                if command:
                    found.append(command)
                command = []
            elif target:
                target = False
            elif command or not re.match(r"[A-Za-z_]\w*=", word):
                command.append(word)
    return found


def what_runs(workflow: str) -> set[str]:
    """The files the steps run, and a pattern for each `unittest discover`, from the root of the repository."""
    found = set()
    for script, folder in steps(workflow):
        for words in commands(script):
            program = posixpath.basename(words[0])
            if program in _SHELLS:
                if "discover" in words and "unittest" in words:
                    start = words[words.index("-s") + 1] if "-s" in words[:-1] else "."
                    pattern = words[words.index("-p") + 1] if "-p" in words[:-1] else "test*.py"
                    found.add(posixpath.normpath(posixpath.join(folder, start, pattern)))
                    continue
                # The shell's own options end at the script's name; what follows is the script's.
                options = list(takewhile(lambda w: w.startswith("-"), words[1:]))
                if program in ("bash", "sh") and any(re.match(r"-[a-zA-Z]*n", o) for o in options):
                    continue  # `bash -n` only parses
                words = words[1 + len(options):]
            if words:
                found.add(posixpath.normpath(posixpath.join(folder, words[0])))
    return found


def matches(path: str, pattern: str) -> bool:
    """fnmatch within one folder: `*` does not cross a `/`."""
    file, glob = PurePosixPath(path), PurePosixPath(pattern)
    return file.parent == glob.parent and fnmatchcase(file.name, glob.name)


def covered_patterns(workflow: str) -> set[str]:
    found = what_runs(workflow)
    return found.union(*(what for runner, what in RUNNERS.items() if runner in found))


def test_scripts() -> list[str]:
    listed = subprocess.run(["git", "ls-files", "-z", "--", "deployment", "scripts"],
                            cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [p for p in listed.split("\0") if re.search(r"(?:_test|/test_[^/]*)\.(?:sh|py)$", p)]


def job(step: str, header: str = "") -> str:
    """A workflow of one job with this step."""
    return f"jobs:\n  a:\n{indent(header, '    ')}    steps:\n{indent(step, '      ')}\n"


class EveryTestScriptRuns(unittest.TestCase):
    def test_every_one_is_run_by_a_workflow(self) -> None:
        tests = test_scripts()
        workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        patterns = set().union(*(covered_patterns(w.read_text(encoding="utf-8")) for w in workflows))
        unrun = [t for t in tests if t not in NOT_RUN and not any(matches(t, p) for p in patterns)]
        self.assertEqual(unrun, [], "add each to a workflow, on a plain line without `|| true` "
                                    "(deployment tests: validate-docker-compose in main.yml)")
        stale = [t for t in NOT_RUN if t not in tests or any(matches(t, p) for p in patterns)]
        self.assertEqual(stale, [], "no longer true: take these out of NOT_RUN")

    def runs_line(self, path: str, line: str, message: str) -> None:
        source = (ROOT / path).read_text(encoding="utf-8")
        self.assertTrue(any(line in without_comment(code) for code in source.splitlines()), message)

    def test_the_runners_still_run_what_they_are_credited_with(self) -> None:
        for runner, what in RUNNERS.items():
            for pattern, line in what.items():
                self.runs_line(runner, line, f"{runner} no longer runs {pattern}")
        for finder, line in FINDERS.items():
            self.runs_line(finder, line, f"{finder} no longer finds every test")

    def test_a_line_commented_out_is_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            runner = Path(folder, "runner.sh")
            runner.write_text("  bash a_test.sh || failed=1  # why\n", encoding="utf-8")
            self.runs_line(str(runner), "bash a_test.sh", "it runs")
            runner.write_text("  # bash a_test.sh || failed=1\necho  # bash a_test.sh\n", encoding="utf-8")
            with self.assertRaises(AssertionError):
                self.runs_line(str(runner), "bash a_test.sh", "it does not")

    def test_what_counts_as_a_run(self) -> None:
        path = "deployment/native/a_test.sh"
        for step in (
            f"- run: bash {path}", f"- run: bash ./{path} --x", f"- run: {path}", f"- run: A=1 bash -x {path} || exit 1",
            f'- run: echo "#1" && bash {path}', f"- run: echo ${{x#y}} && bash {path}", f"- run: |\n    set -e\n    bash \\\n      {path}",
            "- name: x\n  working-directory: deployment/native\n  run: bash a_test.sh",
            "- working-directory: ./deployment/helm\n  run: bash ../native/a_test.sh",
            f"- run: 'bash {path}'", f"- run: 'echo ''x'' && bash {path}'  # why", f'- run: "echo \\"x\\" && bash {path}"',
            f"- run: bash {path} -n", f"- run: bash {path} > out.log 2>&1", f"- run: 2>/dev/null bash {path}",
            f"- run: |\n    echo x || true\n    bash {path}", f"- run: |\n    echo x &&  # why\n      bash {path}",
        ):
            self.assertIn(path, what_runs(job(step)), step)
        for step in (
            f"# bash {path}", f"- run: true # bash {path}", f"- run: bash {path}.orig",
            f"- name: bash {path}\n  run: echo skipped", f"- run: echo bash {path}", f'- run: echo "x && bash {path}"',
            f"- name: x\n  env:\n    A: bash {path}\n  run: echo", f"- run: bash -n {path}", f"- run: bash {path} || true",
            f"- name: x\n  if: false\n  run: bash {path}", f"- if: ${{{{ false }}}}\n  run: bash {path}",
            f"- working-directory: deployment/native\n  run: bash {path}", f"- run: |\n    echo\n  env:\n    bash {path}",
            f"- run: 'bash {path} || true'", f"- run: 'bash -n {path}'", f"- run: bash -e -n {path}",
            f"- run: bash {path} > /dev/null || true", f"- run: bash {path} >out 2>&1 || true", f"- run: 'bash {path} &> out || :'",
            f"- run: bash {path} && echo ok || true", f"- run: bash {path} | tee out || true", f"- run: echo > {path}",
            f"- run: |\n    bash {path} &&\n      echo ok || true", f"- run: |\n    bash {path} |  # why\n      tee out || true",
            f"- run: |\n    bash {path} ||\n      true", f"- run: bash {path} && {{ echo ok || true; }}",
            f"- if: false  # flaky\n  run: bash {path}", f"- if: 'false'\n  run: bash {path}",
            f"- continue-on-error: true\n  run: bash {path}",
            f"- run: >\n    bash {path}\n    || true",
        ):
            self.assertNotIn(path, what_runs(job(step)), step)

    def test_what_the_job_and_the_workflow_say_counts(self) -> None:
        path, run = "deployment/native/a_test.sh", "- run: bash a_test.sh"
        folder = "defaults:\n  run:\n    working-directory: deployment/native\n"
        self.assertIn(path, what_runs(job(run, folder)))
        self.assertIn(path, what_runs(folder + job(run)))
        self.assertIn(path, what_runs(job(f"- run: >\n    bash\n    {path}")))
        self.assertNotIn(path, what_runs(job(f"- run: bash {path}", "if: false\n")))
        self.assertNotIn(path, what_runs(f"on:\n  push:\n    paths: ['{path}']\n" + job("- run: echo")))

    def test_what_a_discovery_covers(self) -> None:
        discover = "python3 -m unittest discover -s tests -p 'test_*.py'"
        self.assertEqual(what_runs(job(f"- working-directory: deployment\n  run: {discover} -v")), {"deployment/tests/test_*.py"})
        self.assertEqual(what_runs(job("- run: python3 -m unittest discover -v -s deployment/tests")), {"deployment/tests/test*.py"})
        self.assertEqual(what_runs(job(f"""- run: '"$TOOLS/bin/python" -I {discover[8:].replace("'", "''")}'""")), {"tests/test_*.py"})
        self.assertNotIn("tests/test_*.py", what_runs(job(f"- run: {discover} || true")))


if __name__ == "__main__":
    unittest.main()
