"""No installer or deployment shell script ends a pipe with a reader that stops early.

Under `set -o pipefail` a pipeline's status is the last non-zero one. A reader that exits before its input ends
(`grep -q`, `head`, `sed q`, an awk program that calls `exit`, `read`) can leave the writer to die of SIGPIPE (141), so
the pipeline fails although the reader found what it looked for. That only shows once the writer's output is larger
than a pipe buffer, so it passes on a small test host and fails on a large one: `docker volume ls | grep -q name` reads
as "absent", or an `x="$(cmd | head -1)"` stops a `set -e` script.

Every script is checked, not only those that set pipefail: a library runs under its caller's options. The scripts are
parsed by shfmt (mvdan/sh, a full bash parser, pinned in the dev lock); a script it cannot parse fails the check. Do
not read shell with a regex or a lexer of our own here: two rounds of review found 13 constructs one got wrong.

Use a reader that consumes all of its input (`grep ... >/dev/null`, `sed -n 1p`, awk without `exit`, `while read`),
or capture the output first. Three things are exempt:
- a pipe that runs while `set +o pipefail` is in force, best in a `( set +o pipefail; ... )` subshell, which is where an
  early exit is meant (`head -c` on /dev/urandom);
- a pipe inside a process substitution `<( )` / `>( )`, whose status nothing reads;
- a pipe on the line right after a `# pipefail-ok: <reason>` comment (the reason is required).
Code in a quoted string is another shell's (a container's `sh -c`, a test's mutant) and is not read.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

REPO = Path(__file__).resolve().parents[5]
PIPES = ("|", "|&")
MARKER = re.compile(r"\s*#\s*pipefail-ok:\s*\S")
DYNAMIC = "\0"  # stands for the part of a word only the running shell knows ("$N", $(cmd))

Node = dict[str, Any]


def _shfmt() -> str:
    found = shutil.which("shfmt", path=os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")]))
    assert found, "shfmt not found: install the dev set (backend/python/requirements/install.sh dev)"
    return found


def parse(text: str, name: str = "<script>") -> Node:
    done = subprocess.run([_shfmt(), "-ln", "bash", "--to-json"], input=text, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"{name}: shfmt cannot parse it: {done.stderr.strip()}"
    return json.loads(done.stdout)


def _children(node: Node) -> Iterator[Node]:
    for value in node.values():
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, dict):
                yield child


def _word(word: Node) -> str:
    """The word as the command receives it, with DYNAMIC for each part that is expanded at run time."""
    out = ""
    for part in word.get("Parts", []):
        kind = part["Type"]
        if kind == "Lit":
            out += re.sub(r"\\(.)", r"\1", part.get("Value", ""), flags=re.S)
        elif kind == "SglQuoted":
            out += part.get("Value", "")
        elif kind == "DblQuoted":
            out += "".join(p.get("Value", "") if p["Type"] == "Lit" else DYNAMIC for p in part.get("Parts", []))
        else:
            out += DYNAMIC
    return out


def _argv(call: Node) -> list[str]:
    """The command's words, without the wrappers that run another command on the same stdin."""
    out = [_word(w) for w in call.get("Args", [])]
    while out and out[0].rsplit("/", 1)[-1] in ("command", "builtin", "exec", "nice", "env"):
        out.pop(0)
        while out and (out[0].startswith("-") or re.match(r"[A-Za-z_]\w*=", out[0])):
            out.pop(0)
    return out


# --- which commands stop before their input ends ---------------------------------------------------------------------


def _grep_stops(args: list[str]) -> bool:
    operands: list[str] = []
    pattern = recursive = False
    it = iter(args)
    for a in it:
        if a == "--":
            operands.extend(it)
        elif a.startswith("--"):
            if re.match(r"--(quiet|silent|max-count|files-with(out)?-match(es)?)\b", a):
                return True
            pattern |= bool(re.match(r"--(regexp|file)\b", a))
            if a in ("--regexp", "--file", "--after-context", "--before-context", "--context"):
                next(it, None)
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 2):
                if ch in "qlLm":
                    return True
                recursive |= ch in "rR"
                if ch in "efABCdD":
                    pattern |= ch in "ef"
                    if k == len(a):
                        next(it, None)
                    break
        else:
            operands.append(a)
    files = operands if pattern else operands[1:]
    return recursive or bool(files) and "-" not in files  # it reads those files and never the pipe


def _head_stops(args: list[str]) -> bool:
    for k, a in enumerate(args):
        count = args[k + 1] if a in ("-n", "--lines", "-c", "--bytes") and k + 1 < len(args) else \
            re.sub(r"^(-[nc]|--(?:lines|bytes)=)", "", a)
        if count != a and re.fullmatch(r"-\d+", count):
            return False  # all but the last lines or bytes: reads to the end
    return True


SED_QUIT = re.compile(r"(?:^|[;{}\s])(?:\d+|\$|/(?:[^/\\]|\\.)*/)?\s*[qQ]\s*\d*\s*(?:$|[;}])")


def _sed_stops(args: list[str]) -> bool:
    scripts: list[str] = []
    it = iter(args)
    for a in it:
        if a == "--expression" or re.fullmatch(r"-[nErsuz]*e", a):
            scripts.append(next(it, ""))
        elif a.startswith("--expression="):
            scripts.append(a.partition("=")[2])
        elif not a.startswith("-"):
            if not scripts:
                scripts.append(a)
            break
    return any(SED_QUIT.search(s) for s in scripts)


def _awk_stops(args: list[str]) -> bool:
    it = iter(args)
    program = ""
    for a in it:
        if a == "--file" or a.startswith(("-f", "--file=")):
            return True  # a program in a file is one this check cannot read
        if a in ("-F", "-v", "--assign", "--field-separator"):
            next(it, None)
        elif not a.startswith("-"):
            program = a
            break
    while m := re.search(r"\bEND\s*\{", program):  # `exit` in END runs once the input is read
        depth, i = 1, m.end()
        while i < len(program) and depth:
            depth += {"{": 1, "}": -1}.get(program[i], 0)
            i += 1
        program = program[:m.start()] + program[i:]
    return bool(re.search(r"\bexit\b", program))


STOPS = {
    **dict.fromkeys(("grep", "egrep", "fgrep", "zgrep"), _grep_stops),
    **dict.fromkeys(("awk", "gawk", "mawk", "nawk"), _awk_stops),
    "head": _head_stops,
    "sed": _sed_stops,
    "read": lambda _args: True,
}


def _leaves_loop(node: Node, depth: int = 1) -> bool:
    """Whether the loop body can end the loop before its `read` fails."""
    kind = node.get("Type")
    if kind in ("FuncDecl", "CmdSubst", "ProcSubst", "Subshell"):
        return False
    if kind == "CallExpr":
        argv = _argv(node)
        if argv and argv[0] == "break":
            return not (len(argv) > 1 and argv[1].isdigit()) and depth == 1 or len(argv) > 1 and argv[1] >= str(depth)
        if argv and argv[0] in ("exit", "return"):
            return True
    inner = depth + (kind in ("WhileClause", "ForClause"))
    return any(_leaves_loop(c, inner) for c in _children(node))


def _own_stdin(stmt: Node) -> bool:
    return any(r.get("Op", "").startswith("<") and r.get("N", {}).get("Value", "0") == "0" for r in stmt.get("Redirs", []))


def _drains(stmt: Node) -> bool:
    cmd = stmt.get("Cmd") or {}
    return cmd.get("Type") == "CallExpr" and _argv(cmd) in (["cat"], ["cat", "-"]) and not _own_stdin(stmt)


def _any_stops(stmts: list[Node]) -> bool:
    """Whether a list of commands sharing the pipe as stdin can leave some of it unread."""
    for i, stmt in enumerate(stmts):
        if _own_stdin(stmt):
            continue
        if _drains(stmt):
            return False
        if _stops(stmt):
            return not any(_drains(s) for s in stmts[i + 1:])
    return False


def _stops(stmt: Node) -> bool:
    """Whether this statement, reading a pipe, can end before its input does."""
    cmd = stmt.get("Cmd") or {}
    kind = cmd.get("Type")
    if kind == "CallExpr":
        argv = _argv(cmd)
        check = STOPS.get(argv[0].rsplit("/", 1)[-1]) if argv else None
        return check is not None and check(argv[1:])
    if kind in ("Block", "Subshell"):
        return _any_stops(cmd.get("Stmts", []))
    if kind == "BinaryCmd":  # the first command of a pipe, or either side of && and ||
        return _any_stops([cmd["X"]] if cmd["Op"] in PIPES else [cmd["X"], cmd["Y"]])
    if kind == "IfClause":
        return any(_any_stops(branch.get(part, [])) for branch in _branches(cmd) for part in ("Cond", "Then"))
    if kind == "WhileClause":
        return any(_leaves_loop(s) for s in cmd.get("Do", []))
    if kind == "TimeClause":
        return _stops(cmd.get("Stmt") or {})
    return False


def _branches(clause: Node | None) -> Iterator[Node]:
    while clause:
        yield clause
        clause = clause.get("Else")


# --- where pipefail is in force --------------------------------------------------------------------------------------


def _pipefail_set(argv: list[str]) -> bool | None:
    """What a `set` command does to pipefail: True on, False off, None leaves it."""
    change = None
    if argv[:1] == ["set"]:
        for flag, value in zip(argv[1:], argv[2:], strict=False):
            if value == "pipefail" and re.fullmatch(r"[-+][A-Za-z]*o", flag):
                change = flag[0] == "-"
    return change


class _Scan:
    """Runs through a script in order with one fact per shell: whether pipefail is certainly off there."""

    def __init__(self) -> None:
        self.found: dict[int, tuple[int, int]] = {}  # reader's offset -> (pipeline's line, reader's line)

    def run(self, node: Node, off: bool) -> bool:
        """Checks `node` in a shell whose pipefail is off or not; whether it is certainly off afterwards."""
        kind = node.get("Type")
        if kind == "ProcSubst":
            return off
        if kind in ("CmdSubst", "Subshell") or node.get("Background"):
            self._each(_children(node), off)
            return off
        if kind == "FuncDecl":  # runs under the options of whoever calls it
            self._each(_children(node), False)
            return off
        if kind == "BinaryCmd":
            return self._binary(node, off)
        if kind == "IfClause":
            after_cond = self._each(node.get("Cond", []), off)
            after_then = self._each(node.get("Then", []), after_cond)
            after_else = self.run(node["Else"], after_cond) if node.get("Else") else after_cond
            return after_then and after_else
        if kind == "CaseClause":
            self._each(_children(node["Word"]), off)
            return all([off, *(self._each(_children(item), off) for item in node.get("Items", []))])
        if kind in ("WhileClause", "ForClause"):
            after = self._each(_children(node), off)
            if off and not after:  # the next round starts with what this one left
                self._each(_children(node), False)
            return off and after
        off = self._each(_children(node), off)
        if kind == "CallExpr":
            change = _pipefail_set(_argv(node))
            return off if change is None else not change
        return off

    def _each(self, nodes: Iterable[Node], off: bool) -> bool:
        for node in nodes:
            off = self.run(node, off)
        return off

    def _binary(self, node: Node, off: bool) -> bool:
        if node["Op"] not in PIPES:
            left = self.run(node["X"], off)
            return self.run(node["Y"], left) and left  # the right side may not run
        self.run(node["X"], off)
        self.run(node["Y"], off)
        if not off and _stops(node["Y"]):
            self.found[node["Y"]["Pos"]["Offset"]] = (node["Pos"]["Line"], node["Y"]["Pos"]["Line"])
        return off


def offenders_in(text: str, name: str = "<script>") -> list[str]:
    scan = _Scan()
    scan.run(parse(text, name), off=False)
    lines = text.split("\n")
    allowed = {n + 1 for n, line in enumerate(lines, 1) if MARKER.match(line)}
    return [f"{name}:{reader}: {lines[reader - 1].strip()[:120]}"
            for _, (first, reader) in sorted(scan.found.items()) if not {first, reader} & allowed]


def _scripts() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z", "--", "install.sh", "deployment/*.sh"],
                         cwd=REPO, capture_output=True, text=True, check=True)
    files = [REPO / p for p in out.stdout.split("\0") if p]
    assert REPO / "install.sh" in files and len(files) > 1, "git ls-files found no deployment shell scripts"
    return files


def test_no_early_exit_reader_ends_a_pipe_under_pipefail() -> None:
    def check(f: Path) -> list[str]:
        return offenders_in(f.read_text(encoding="utf-8", errors="replace"), str(f.relative_to(REPO)))

    with ThreadPoolExecutor(4) as pool:
        offenders = [o for found in pool.map(check, _scripts()) for o in found]
    assert offenders == [], "\n".join(offenders)


def test_a_script_that_cannot_be_parsed_fails_the_check() -> None:
    with pytest.raises(AssertionError, match="cannot parse"):
        offenders_in("if a | head -1; then\n")


# --- the check itself, held to what bash does ------------------------------------------------------------------------
# In these scripts `a` writes far more than a pipe holds; `b` too. A script is in STOPPED when bash kills a writer with
# SIGPIPE while pipefail is on, and in READ when it never does. `test_bash_agrees` runs each one to prove it.

STOPPED = [
    "a | grep -qx b", 'x="$(a | head -1)"', "a | grep -m1 b", "a | head -c 3", "if a | grep --quiet b; then :; fi",
    "v=\"$(a | awk '$1==i{print $2; exit}' i=b)\"", "a | grep -E -q b", "a | grep -i -m1 b", "a | grep -e x -q",
    "a | grep -Fx -- x -q", "a | head", 'a | head -n "$N"', 'a | head -n "${N}"',
    "a | head --lines=1", "a | head -n1", 'a | awk "{print; exit}"', "a | awk '{print; exit} END {x=1}'",
    "a | awk -f exits.awk", "a | sed q", "a | sed 1q", "a | sed -n '1p;q'", "a | sed '/x/q'", "a | sed -e 's/a/b/' -e 5q",
    "a | sed -ne 5q", "a | read -r x", "a | { read -r x; }", "a | (head -1)", "a | { grep -q b && echo; }",
    "a | if grep -q b; then :; fi", "a | while read -r x; do break; done",
    "a | while read -r x; do if [ -n \"$x\" ]; then exit 0; fi; done", "x=`a | head -1`", "a | tee f | grep -q b",
    "a|grep -q b", "( set +o pipefail; a | head -1 ); b | grep -q b", "a | command grep -q b", "a | \\grep -q b",
    "a | LC_ALL=C grep -q b", "a |\n  head -1", "a \\\n  | grep -q b",
    "if a |\n   grep -q b; then :; fi", 'echo "$(a | grep -q b)"', "x=$(\n  a | head -1\n)", "local_() { local x; x=$(a | head -1); }; local_",
    "( set +o pipefail; : ) && a | head -1",
    # A `)` in a comment does not close the substitution around it.
    "x=$( # note )\na | head -1\n)", 'x="$( # note )\na | head -1\n)"',
    # Substitutions run inside every other expansion and in an unquoted here-document.
    "x=${v:-$(a | head -1)}", 'x="${v:-$(a | head -1)}"', "x=$(( $(a | head -1 | wc -l) + 1 ))",
    'x="$(( $(a | head -1 | wc -l) + 1 ))"', "x=$(( `a | head -1 | wc -l` + 1 ))", "(( x = $(a | head -1 | wc -l) )) || :",
    "arr=( $(a | head -1) )", "[[ -n $(a | head -1) ]]", "cat <<EOF\n$(a | head -1)\nEOF", "cat <<-EOF\n\t`a | head -1`\n\tEOF",
    "read -r x <<< literal\na | head -1", "cat <<'EOF'\ntext\nEOF\na | head -1",
    # A file operand: grep reads that and never the pipe.
    "a | grep -e x -- -q", "a | grep x nofile",
    # pipefail is on again, or may be.
    "set +o pipefail\nset -o pipefail\na | head -1", "x=$(set +o pipefail\nset -euo pipefail\na | head -1)",
    "( set +o pipefail; set -o pipefail; a | head -1 )", "set +o pipefail\nif :; then set -o pipefail; fi\na | head -1",
    "if false; then set +o pipefail; fi\na | head -1", "false && set +o pipefail\na | head -1",
    "( set +o pipefail; x=$(a | head -1) )\nb | head -1", "set +o pipefail\nfor i in 1 2; do a | head -1; set -o pipefail; done",
]
READ = [
    "a | grep -x b >/dev/null", 'x="$(a | sed -n 1p)"', "a || grep -q b f", "echo b >f; grep -q b f",
    "a | awk -F: '$1 == g { o = 1 } END { exit !o }' >/dev/null", "# a | grep -q b", "echo '|grep -q'",
    "a | sed 's/q/x/'", "a | sed -n 's/^v=//p'", "a | while read -r x; do :; done", "a | grep -c b", "a | grep -o q",
    "a | while read -r x; do for i in 1 2; do break; done; done", "a | { head -1; cat >/dev/null; }",
    "a | { read -r x <f; cat; }", "( set +o pipefail; a | head -c 8 )", "x=$( set +o pipefail; a | head -c 8 )",
    "cat <<EOF\na | grep -q b\nEOF\nb", "cat <<'EOF'\n$(a | head -1)\nEOF", "x=b/a; y=${x//a|b/c}", "echo $(( 1 | 2 ))",
    'x="$(( 1 | 2 ))"', "case $N in a|grep) :;; esac", 'case "$N" in get|head|list) :;; esac', "case $N in (get|head) :;; esac",
    '[[ "$N" =~ ^(get|head|list) ]] || :', "[[ $N == b || $N ]] | grep -c x", "a | grep -e -q b -", "a | grep -f pat -",
    "a | grep -A1 b", "printf '%s\\n' \"a | head -1\"",
    # xargs reads all its input whatever its command does; that command's own stdin is not the pipe.
    "a | xargs grep -q b",
    # After `--` the first word is the pattern, unless -e or -f gave one.
    "a | grep -- -q", "a | grep -- -m1",
    # pipefail stays off in everything the subshell runs.
    "( set +o pipefail; x=$(a | head -1) )", "( set +o pipefail; echo \"$(a | head -1)\"; ( a | head -1 ) )",
    "set +o pipefail\na | head -1", "set +euo pipefail\nif a | head -1; then :; fi", "( set +o pipefail\n: note\na | head -1 )",
]
# What this repository decides rather than bash: the marker, and a substitution whose status nothing reads.
MARKED_WRONG = ["# pipefail-ok:\na | head -1", "# pipefail-ok: why\n\na | head -1", "# pipefail-ok: why\na | cat\na | head -1"]
EXEMPT = ["read -r x < <(a | head -1)", "diff <(a | head -1) f", "# pipefail-ok: only the first bytes matter\na | head -c 3",
          "# pipefail-ok: the reader is on the next line\na |\n  head -c 3", "sh -c 'pgrep x | head -1'"]
# BSD grep stops at the first match for these and GNU grep reads on, so the answer depends on the host: both are refused.
PLATFORM = ["a | grep -l x", "a | grep -s -L x"]
# These need bash 4.4 and GNU tools, so macOS cannot confirm them; Linux, and so CI, does.
STOPPED_NEWER = ["a |& grep -q b",
                 # Nor does the `)` of a case pattern close the substitution around it.
                 'x="$(case yes in yes) a | head -1;; esac)"', "x=$(case yes in yes) a | head -1;; esac)"]
READ_NEWER = ["a | head -n -3", "a | head -c -3", "a | head --bytes=-3"]


def test_the_check_sees_each_reader() -> None:
    must, must_not = [*STOPPED, *STOPPED_NEWER, *PLATFORM, *MARKED_WRONG], [*READ, *READ_NEWER, *EXEMPT]
    with ThreadPoolExecutor(4) as pool:
        flagged = dict(zip([*must, *must_not], pool.map(offenders_in, [*must, *must_not]), strict=True))
    assert ([s for s in must if not flagged[s]], [s for s in must_not if flagged[s]]) == ([], [])


# Each writer notes its own death by SIGPIPE when the shell it runs in has pipefail on.
WRITERS = """
writer() {
  ( trap - PIPE; exec awk 'BEGIN { while (n++ < 60000) print "b\\nx\\nq\\n-q\\n-m1" }' ) 2>/dev/null && rc=0 || rc=$?
  case "$SHELLOPTS" in *pipefail*) [ "$rc" -eq 0 ] || echo "$rc" >>"$DIED" ;; esac
  return "$rc"
}
a() { writer; }
b() { writer; }
N=1
set -o pipefail
"""


def test_bash_agrees(tmp_path: Path) -> None:
    def killed(case: tuple[int, str]) -> bool:
        n, script = case
        cwd = tmp_path / str(n)
        cwd.mkdir()
        (cwd / "exits.awk").write_text("{ exit }\n")
        (cwd / "pat").write_text("b\n")
        (cwd / "f").write_text("b\n")
        subprocess.run(["bash", "-c", WRITERS + script], cwd=cwd, env={**os.environ, "DIED": str(cwd / "died")},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False)
        return (cwd / "died").exists()

    newer = sys.platform == "linux"
    stopped, read = STOPPED + STOPPED_NEWER * newer, READ + READ_NEWER * newer
    scripts = [*stopped, *read]
    with ThreadPoolExecutor(4) as pool:
        died = dict(zip(scripts, pool.map(killed, enumerate(scripts)), strict=True))
    assert ([s for s in stopped if not died[s]], [s for s in read if died[s]]) == ([], [])
