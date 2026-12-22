"""No deployment shell script ends a pipe with a reader that stops early.

Under `set -o pipefail` a pipeline's status is the last non-zero one. A reader that exits before its input ends
(`grep -q`, `grep -m`, `head`, an awk program that calls `exit`) can leave the writer to die of SIGPIPE (141), so
the pipeline fails although the reader found what it looked for. That only shows up once the writer's output is
larger than a pipe buffer, so it passes on a small test host and fails on a large one: `docker volume ls | grep -q
name` reads as "absent", or an `x="$(cmd | head -1)"` stops a `set -e` script.

Every script is checked, not only those that set pipefail: a library runs under its caller's options.

Use a reader that consumes all of its input (`grep ... >/dev/null`, `sed -n 1p`, awk without `exit`), or capture the
output first. A site whose early exit is intended and harmless says so with `pipefail-ok: <why>` in a comment on that
line or the line above, or runs in a subshell with `set +o pipefail`.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
EARLY = re.compile(
    r"(?:grep\s+(?:-[A-Za-z]*[qm][A-Za-z0-9]*|--quiet|--max-count)\b"
    r"|head\s+(?:-n\s*\d+|-\d+|-c)"
    r"|awk\s+(?:-\S+\s+(?:\S+\s+)?)*'(?![^']*\bEND\b)[^']*\bexit\b[^']*')"
)


def _scripts() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z", "--", "deployment/*.sh", "deployment/**/*.sh"],
                         cwd=REPO, capture_output=True, text=True, check=True)
    files = [REPO / p for p in out.stdout.split("\0") if p]
    assert files, "git ls-files found no deployment shell scripts"
    return files


def _pipe_ends(line: str) -> list[int]:
    """Offsets just after each `|` (not `||`) that sits outside single quotes. A $( ... ) opens a new quoting level."""
    stack: list[str] = []
    ends: list[int] = []
    i = 0
    while i < len(line):
        c = line[i]
        top = stack[-1] if stack else ""
        if top == "'":
            if c == "'":
                stack.pop()
        elif c == "\\":
            i += 1
        elif top == '"' and c == '"':
            stack.pop()
        elif c == "$" and line[i + 1:i + 2] == "(":
            stack.append("(")
            i += 1
        elif top == "(" and c == ")":
            stack.pop()
        elif c == "'" and top != '"':
            stack.append("'")
        elif c == '"':
            stack.append('"')
        elif top != '"' and c == "#" and (i == 0 or line[i - 1].isspace()):
            break
        elif c == "|":
            if line[i + 1:i + 2] == "|" or (i and line[i - 1] == "|"):
                i += 1 if line[i + 1:i + 2] == "|" else 0
            else:
                ends.append(i + 1)
        i += 1
    return ends


def _offenders(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    found = []
    for n, line in enumerate(lines):
        if line.lstrip().startswith("#") or "set +o pipefail" in line:
            continue
        if "pipefail-ok:" in line or (n and "pipefail-ok:" in lines[n - 1]):
            continue
        for at in _pipe_ends(line):
            if EARLY.match(line[at:].lstrip()):
                found.append(f"{path.relative_to(REPO)}:{n + 1}: {line.strip()[:140]}")
                break
    return found


def test_no_early_exit_reader_ends_a_pipe_under_pipefail() -> None:
    offenders = [o for f in _scripts() for o in _offenders(f)]
    assert offenders == [], "\n".join(offenders)


def test_the_check_sees_each_reader() -> None:
    def flagged(line: str) -> bool:
        return any(EARLY.match(line[at:].lstrip()) for at in _pipe_ends(line))

    for bad in ("docker volume ls | grep -qx name", "x=\"$(cmd | head -1)\"", "a | grep -m1 b", "a | head -c 3",
                "if a | grep --quiet b; then", "v=\"$(printf '%s' \"$s\" | awk '$1==i{print $2; exit}')\""):
        assert flagged(bad), bad
    for ok in ("a | grep -x b >/dev/null", "x=\"$(cmd | sed -n 1p)\"", "a || grep -q b file", "grep -q b file",
               "sh -c 'pgrep x | head -1'", "a | awk -F: '$1 == g { o = 1 } END { exit !o }'", "# a | grep -q b"):
        assert not flagged(ok), ok
