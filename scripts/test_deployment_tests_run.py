"""Every test script under deployment/ and scripts/ is run by some workflow.

A script nothing runs goes stale unseen: image_signature_test.sh kept expecting what install.sh no longer did.
A workflow runs one by naming it in a command (from the step's working-directory, if it has one), by `unittest discover`
over its folder, or through one of the runners in RUNNERS. A `paths:` filter, a comment, a step with `if: false`,
and `bash -n` do not count. This reads lines, not shell: a line with `|| true` on it counts for nothing, whatever the
`|| true` belongs to, and loops and groups are not read. Give each test a plain line of its own; when in doubt this
reports a test as not run, which is seen, rather than as run.

Run: python3 -m unittest discover -s scripts -p 'test_deployment_tests_run.py'
"""

from __future__ import annotations

import posixpath
import re
import shlex
import subprocess
import unittest
from fnmatch import fnmatchcase
from itertools import takewhile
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

_SHELLS = {"bash", "sh", "python", "python3"}
_ENDS = ";|&()<>"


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


def scalar(value: str) -> str:
    """A one-line YAML value without the quotes around the whole of it."""
    if whole := re.fullmatch(r"'((?:[^']|'')*)'\s*(?:\s#.*)?", value):
        return whole.group(1).replace("''", "'")
    if whole := re.fullmatch(r'"((?:[^"\\]|\\.)*)"\s*(?:\s#.*)?', value):
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), whole.group(1))
    return value


def steps(workflow: str) -> list[tuple[str, str]]:
    """Each step's `run` script with its working-directory, without the steps that `if: false` turns off."""
    found = []
    for step in re.split(r"(?m)^(?=\s*- (?:name|run|uses|id|if|env|shell|working-directory):)", workflow):
        run = re.search(r"(?m)^(\s*(?:- )?)run:[ \t]*(.*)$", step)
        if not run or re.search(r"(?m)^\s*(?:- )?if:\s*(?:false|\$\{\{\s*false\s*\}\})\s*$", step):
            continue
        script = scalar(run.group(2))
        if re.match(r"[|>]", run.group(2)):
            lines = []
            for line in step[run.end():].splitlines()[1:]:
                if line.strip() and len(line) - len(line.lstrip()) <= len(run.group(1)):
                    break
                lines.append(line)
            script = "\n".join(lines)
        folder = re.search(r"""(?m)^\s*(?:- )?working-directory:\s*['"]?([^\s'"]+)""", step)
        found.append((script, folder.group(1) if folder else ""))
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

    def test_the_runners_still_run_what_they_are_credited_with(self) -> None:
        for runner, what in RUNNERS.items():
            source = (ROOT / runner).read_text(encoding="utf-8")
            for pattern, line in what.items():
                self.assertIn(line, source, f"{runner} no longer runs {pattern}")
        for finder, line in FINDERS.items():
            self.assertIn(line, (ROOT / finder).read_text(encoding="utf-8"), f"{finder} no longer finds every test")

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
            self.assertIn(path, what_runs(step), step)
        for step in (
            f"on:\n  paths:\n    - '{path}'\n    - {path}", f"# bash {path}", f"- run: true # bash {path}", f"- run: bash {path}.orig",
            f"- name: bash {path}\n  run: echo skipped", f"- run: echo bash {path}", f'- run: echo "x && bash {path}"',
            f"- name: x\n  env:\n    A: bash {path}\n  run: echo", f"- run: bash -n {path}", f"- run: bash {path} || true",
            f"- name: x\n  if: false\n  run: bash {path}", f"- if: ${{{{ false }}}}\n  run: bash {path}",
            f"- working-directory: deployment/native\n  run: bash {path}", f"- run: |\n    echo\n  env:\n    bash {path}",
            f"- run: 'bash {path} || true'", f"- run: 'bash -n {path}'", f"- run: bash -e -n {path}",
            f"- run: bash {path} > /dev/null || true", f"- run: bash {path} >out 2>&1 || true", f"- run: bash {path} &> out || :",
            f"- run: bash {path} && echo ok || true", f"- run: bash {path} | tee out || true", f"- run: echo > {path}",
            f"- run: |\n    bash {path} &&\n      echo ok || true", f"- run: |\n    bash {path} |  # why\n      tee out || true",
            f"- run: |\n    bash {path} ||\n      true", f"- run: bash {path} && {{ echo ok || true; }}",
        ):
            self.assertNotIn(path, what_runs(step), step)

    def test_what_a_discovery_covers(self) -> None:
        discover = "python3 -m unittest discover -s tests -p 'test_*.py'"
        self.assertEqual(what_runs(f"- working-directory: deployment\n  run: {discover} -v"), {"deployment/tests/test_*.py"})
        self.assertEqual(what_runs("- run: python3 -m unittest discover -v -s deployment/tests"), {"deployment/tests/test*.py"})
        self.assertEqual(what_runs(f"""- run: '"$TOOLS/bin/python" -I {discover[8:].replace("'", "''")}'"""), {"tests/test_*.py"})
        self.assertNotIn("tests/test_*.py", what_runs(f"- run: {discover} || true"))


if __name__ == "__main__":
    unittest.main()
