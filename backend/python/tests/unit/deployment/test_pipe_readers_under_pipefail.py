"""No deployment shell script ends a pipe with a reader that stops early.

Under `set -o pipefail` a pipeline's status is the last non-zero one. A reader that exits before its input ends
(`grep -q`, `grep -m`, `grep -l`, `head`, `sed q`, an awk program that calls `exit`, `read`) can leave the writer to
die of SIGPIPE (141), so the pipeline fails although the reader found what it looked for. That only shows up once the
writer's output is larger than a pipe buffer, so it passes on a small test host and fails on a large one: `docker
volume ls | grep -q name` reads as "absent", or an `x="$(cmd | head -1)"` stops a `set -e` script.

Every script is checked, not only those that set pipefail: a library runs under its caller's options. Each script is
read by a small shell lexer (quotes, `$( )`, backticks, `${ }`, here-documents, comments, backslash and pipe line
continuations), so the reader is found however it is spelled.

Use a reader that consumes all of its input (`grep ... >/dev/null`, `sed -n 1p`, awk without `exit`, `while read`),
or capture the output first. Three things are exempt:
- a pipe inside a `( set +o pipefail; ... )` subshell, which is where an early exit is meant (`head -c` on
  /dev/urandom);
- a pipe inside a process substitution `<( )` / `>( )`, whose status nothing reads;
- a pipe on the line right after a `# pipefail-ok: <reason>` comment (the reason is required).
Code inside single quotes is another shell's (a container's `sh -c`, a test's mutant) and is not read.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO = Path(__file__).resolve().parents[5]
OPERATORS = ("|&", "||", "&&", ";;", "|", ";", "&", "(", ")")
CONTINUES = {"|", "|&", "||", "&&"}  # a newline after these does not end the command
SEPARATORS = {";", "&", "&&", "||", ";;", "(", ")", "{", "}", "!", "then", "do", "else", "elif", "if", "while",
              "until", "time"}
PIPE = {"|", "|&"}
MARKER = re.compile(r"#\s*pipefail-ok:\s*\S")


@dataclass
class Tok:
    text: str
    line: int
    op: bool = False


@dataclass
class Script:
    toks: list[Tok] = field(default_factory=list)
    subs: list[tuple[str, int, bool]] = field(default_factory=list)  # (body, first line, exempt)


def _close(s: str, i: int, open_: str = "(", close: str = ")") -> int:
    """Index of the bracket closing the one just before s[i], skipping quoted text and nested brackets."""
    depth = 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            i = len(s) if j < 0 else j + 1
            continue
        if c == '"':
            i = _dq_end(s, i + 1) + 1
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(s)


def _dq_end(s: str, i: int) -> int:
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i
        if c == "$" and s[i + 1:i + 2] == "(":
            i = _close(s, i + 2) + 1
            continue
        if c == "`":
            j = s.find("`", i + 1)
            i = len(s) if j < 0 else j + 1
            continue
        i += 1
    return len(s)


def lex(s: str, line: int = 1) -> Script:
    """Tokens of one script, with each command substitution body kept aside to be read as a script of its own."""
    out = Script()
    cur, cur_line = "", line
    heredocs: list[tuple[str, bool]] = []
    i = 0

    in_test = False  # inside [[ ]], | ( ) belong to a regex or a pattern, not to the shell

    def flush() -> None:
        nonlocal cur, in_test
        if cur:
            if cur == "[[":
                in_test = True
            elif cur == "]]":
                in_test = False
            out.toks.append(Tok(cur, cur_line))
            cur = ""

    def sub(body: str, at: int, exempt: bool = False) -> None:
        out.subs.append((body, at, exempt))

    while i < len(s):
        c = s[i]
        if not cur:
            cur_line = line
        if c == "\\":
            if s[i + 1:i + 2] == "\n":
                line += 1
            else:
                cur += s[i:i + 2]
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            j = len(s) if j < 0 else j
            line += s.count("\n", i, j)
            cur += "'" + s[i + 1:j] + "'"
            i = j + 1
            continue
        if c == '"':
            j = _dq_end(s, i + 1)
            body = s[i + 1:j]
            k = 0
            while k < len(body):  # command substitutions inside double quotes still run
                if body[k] == "\\":
                    k += 2
                    continue
                if body.startswith("$((", k):
                    k = _close(body, k + 3) + 2
                    continue
                if body.startswith("$(", k):
                    e = _close(body, k + 2)
                    sub(body[k + 2:e], line + body.count("\n", 0, k))
                    k = e + 1
                    continue
                if body[k] == "`":
                    e = body.find("`", k + 1)
                    e = len(body) if e < 0 else e
                    sub(body[k + 1:e], line + body.count("\n", 0, k))
                    k = e + 1
                    continue
                k += 1
            line += body.count("\n")
            cur += '"' + body + '"'
            i = j + 1
            continue
        if s.startswith("$((", i):
            e = _close(s, i + 3)
            line += s.count("\n", i, e)
            cur += s[i:e + 2]
            i = e + 2
            continue
        if s.startswith("$(", i) or s.startswith("<(", i) or s.startswith(">(", i):
            e = _close(s, i + 2)
            sub(s[i + 2:e], line, exempt=c != "$")  # nothing reads a process substitution's status
            line += s.count("\n", i, e)
            cur += "$_"
            i = e + 1
            continue
        if s.startswith("${", i):
            e = _close(s, i + 2, "{", "}")
            cur += s[i:e + 1]
            i = e + 1
            continue
        if c == "`":
            e = s.find("`", i + 1)
            e = len(s) if e < 0 else e
            sub(s[i + 1:e], line)
            line += s.count("\n", i, e)
            cur += "$_"
            i = e + 1
            continue
        if c == "#" and not cur:
            e = s.find("\n", i)
            i = len(s) if e < 0 else e
            continue
        if s.startswith("<<", i) and not s.startswith("<<<", i):
            flush()
            m = re.match(r"<<(-?)\s*(['\"]?)([A-Za-z0-9_.-]+)\2", s[i:])
            if m:
                heredocs.append((m.group(3), m.group(1) == "-"))
                i += m.end()
                continue
        if c == "\n":
            flush()
            if not (out.toks and out.toks[-1].op and out.toks[-1].text in CONTINUES):
                out.toks.append(Tok(";", line, True))
            line += 1
            i += 1
            for word, tabs in heredocs:  # skip each here-document's body
                while i < len(s):
                    e = s.find("\n", i)
                    e = len(s) if e < 0 else e
                    text = s[i:e].lstrip("\t") if tabs else s[i:e]
                    line += 1
                    i = e + 1
                    if text == word:
                        break
            heredocs = []
            continue
        if c in " \t":
            flush()
            i += 1
            continue
        if in_test and c in "|()" and not s.startswith("||", i):
            cur += c
            i += 1
            continue
        op = next((o for o in OPERATORS if s.startswith(o, i)), None)
        if op and not (op in ("<", ">") or (op == "&" and cur.endswith((">", "<")))):
            if op == "&" and (cur.endswith(">") or s.startswith("&>", i)):
                cur += c
                i += 1
                continue
            flush()
            out.toks.append(Tok(op, line, True))
            i += len(op)
            continue
        cur += c
        i += 1
    flush()
    return out


def _unquote(w: str) -> str:
    return re.sub(r"""['"]""", "", w).lstrip("\\")


def _argv(words: list[str]) -> list[str]:
    """The command's words without redirections, leading assignments and wrappers (command, xargs, env)."""
    out: list[str] = []
    skip = False
    for w in words:
        if skip:
            skip = False
            continue
        if re.fullmatch(r"\d*(>>?|<|&>|>&)", w):
            skip = True
            continue
        if re.match(r"\d*(>>?|<|&>|>&)", w):
            continue
        out.append(w)
    while out and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", out[0]):
        out.pop(0)
    while out:
        name = _unquote(out[0]).rsplit("/", 1)[-1]
        if name in ("command", "builtin", "exec", "nice", "env"):
            out.pop(0)
            while out and (out[0].startswith("-") or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", out[0])):
                out.pop(0)
        elif name == "xargs":
            out.pop(0)
            while out and out[0].startswith("-"):
                takes = re.fullmatch(r"-[IinLPdEs]|--(?:replace|max-args|max-lines|max-procs|delimiter)", out[0])
                out.pop(0)
                if takes and out:
                    out.pop(0)
        else:
            break
    return out


def _awk_program(args: list[str]) -> str | None:
    """The awk program text, or None when it comes from a file (-f), which the check cannot read."""
    it = iter(args)
    for raw in it:
        a = _unquote(raw)
        if a in ("-f", "--file") or a.startswith("-f"):
            return None
        if a in ("-F", "-v", "--assign", "--field-separator"):
            next(it, None)
        elif a.startswith("-"):
            continue
        else:
            return a
    return ""


def _strip_end_blocks(program: str) -> str:
    out, i = "", 0
    for m in re.finditer(r"\bEND\s*\{", program):
        if m.start() < i:
            continue
        out += program[i:m.start()]
        i = _close(program, m.end(), "{", "}") + 1
    return out + program[i:]


SED_QUIT = re.compile(r"(?:^|[;{}\s])(?:\d+|\$|/(?:[^/\\]|\\.)*/)?\s*[qQ]\s*\d*\s*(?:$|[;}])")


def early(words: list[str]) -> bool:
    """True when this command, run as the reader at the end of a pipe, can stop before its input ends."""
    argv = _argv(words)
    if not argv:
        return False
    name, args = _unquote(argv[0]).rsplit("/", 1)[-1], argv[1:]
    if name in ("grep", "egrep", "fgrep", "zgrep"):
        takes_arg = False
        for raw in args:
            a = _unquote(raw)
            if takes_arg:
                takes_arg = False
                continue
            if a == "--":
                continue  # an option word after "--" is a file grep reads instead of the pipe: still early
            if a.startswith("--"):
                if re.match(r"--(quiet|silent|max-count|files-with(out)?-match(es)?)\b", a):
                    return True
                takes_arg = a in ("--regexp", "--file", "--after-context", "--before-context", "--context")
                continue
            if a.startswith("-") and len(a) > 1:
                for k, ch in enumerate(a[1:]):
                    if ch in "qlLm":
                        return True
                    if ch in "efABCdD":
                        takes_arg = k == len(a) - 2
                        break
        return False
    if name == "head":
        for k, raw in enumerate(args):
            a = _unquote(raw)
            count = None
            if a in ("-n", "--lines", "-c", "--bytes") and k + 1 < len(args):
                count = _unquote(args[k + 1])
            elif re.fullmatch(r"-[nc].+|--(?:lines|bytes)=.+", a):
                count = re.sub(r"^(-[nc]|--(?:lines|bytes)=)", "", a)
            if count is not None and re.fullmatch(r"-\d+", count):
                return False  # all but the last lines or bytes: reads to the end
        return True
    if name == "sed":
        scripts, it = [], iter(args)
        for raw in it:
            a = _unquote(raw)
            if a in ("-e", "--expression"):
                scripts.append(_unquote(next(it, "")))
            elif a.startswith("-"):
                continue
            else:
                if not scripts:
                    scripts.append(a)
                break
        return any(SED_QUIT.search(x) for x in scripts)
    if name in ("awk", "gawk", "mawk", "nawk"):
        program = _awk_program(args)
        return program is None or bool(re.search(r"\bexit\b", _strip_end_blocks(program)))
    if name == "read":
        return True
    return False


def _commands(script: Script) -> Iterator[tuple[list[str], int, bool, bool]]:
    """Yield (words, first line, after a pipe, exempt) for each simple command."""
    exempt_stack = [False]
    toks = script.toks
    i = 0
    after_pipe = False
    while i < len(toks):
        t = toks[i]
        if t.op:
            if t.text == "(":
                words = [x.text for x in toks[i + 1:i + 4]]
                exempt_stack.append(exempt_stack[-1] or words == ["set", "+o", "pipefail"])
            elif t.text == ")" and len(exempt_stack) > 1:
                exempt_stack.pop()
            after_pipe = t.text in PIPE
            i += 1
            continue
        if t.text in SEPARATORS and t.text != "{":
            after_pipe = False  # `a | while read`: the loop reads the pipe, not its first command
            i += 1
            continue
        words, line = [], t.line
        if t.text == "{":
            i += 1
            if i >= len(toks) or toks[i].op:
                continue
            line = toks[i].line
        while i < len(toks) and not toks[i].op:
            words.append(toks[i].text)
            i += 1
        yield words, line, after_pipe, exempt_stack[-1]
        after_pipe = False


def offenders_in(text: str, name: str = "<script>") -> list[str]:
    lines = text.split("\n")
    allowed = {n + 2 for n, ln in enumerate(lines) if MARKER.search(ln) and ln.lstrip().startswith("#")}
    found: list[str] = []
    pending = [(text, 1, False)]
    while pending:
        body, first, exempt = pending.pop()
        script = lex(body, first)
        if not exempt and script.toks and [t.text for t in script.toks[:3]] == ["set", "+o", "pipefail"]:
            exempt = True
        for words, line, after_pipe, sub_exempt in _commands(script):
            if after_pipe and not exempt and not sub_exempt and line not in allowed and early(words):
                found.append(f"{name}:{line}: {' '.join(words)[:120]}")
        pending.extend((b, at, exempt or ex) for b, at, ex in script.subs)
    return sorted(found)


def _scripts() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z", "--", "deployment/*.sh", "deployment/**/*.sh"],
                         cwd=REPO, capture_output=True, text=True, check=True)
    files = [REPO / p for p in out.stdout.split("\0") if p]
    assert files, "git ls-files found no deployment shell scripts"
    return files


def test_no_early_exit_reader_ends_a_pipe_under_pipefail() -> None:
    offenders = [o for f in _scripts()
                 for o in offenders_in(f.read_text(encoding="utf-8", errors="replace"), str(f.relative_to(REPO)))]
    assert offenders == [], "\n".join(offenders)


FLAGGED = [
    "docker volume ls | grep -qx name", 'x="$(cmd | head -1)"', "a | grep -m1 b", "a | head -c 3",
    "if a | grep --quiet b; then :; fi", "v=\"$(printf '%s' \"$s\" | awk '$1==i{print $2; exit}')\"",
    "a | grep -E -q b", "a | grep -i -m1 b", "a | grep -e x -q", "a | grep -Fx -- x -q", "a | grep -l x",
    "a | grep -s -L x", "a | head", 'a | head -n "$N"', 'a | head -n "${COUNT}"', "a | head --lines=1", "a | head -n1",
    'a | awk "{print; exit}"', "a | awk '{print; exit} END {x=1}'", "a | awk -f prog.awk", "a | sed q", "a | sed 1q",
    "a | sed -n '1p;q'", "a | sed '/x/q'", "a | sed -e 's/a/b/' -e 5q", "a | read -r x", "a | { read -r x; }",
    "x=`a | head -1`", "a | tee f | grep -q b", "a |& grep -q b", "a|grep -q b", "( set +o pipefail; a | head -1 ); b | grep -q c",
    "a | command grep -q b", "a | \\grep -q b", "a | /usr/bin/grep -q b", "a | xargs grep -q b", "a | xargs -I {} grep -q b",
    "a | GREP_COLORS= grep -q b", "a |\n  head -1", "a \\\n  | grep -q b", "if a |\n   grep -q b; then :; fi",
    'echo "$(a | grep -q b)"', "x=$(\n  a | head -1\n)", "# pipefail-ok:\na | head -1", "# pipefail-ok: why\n\na | head -1",
    "( set +o pipefail; x ) && a | head -1",
]
PASSED = [
    "a | grep -x b >/dev/null", 'x="$(cmd | sed -n 1p)"', "a || grep -q b file", "grep -q b file",
    "sh -c 'pgrep x | head -1'", "a | awk -F: '$1 == g { o = 1 } END { exit !o }'", "# a | grep -q b",
    "echo '|grep -q'", "a | sed 's/q/x/'", "a | sed -n 's/^v=//p'", "a | head -n -3", "a | head -c -3", "a | head --bytes=-3", "a | while read -r x; do :; done",
    "a | grep -c b", "a | grep -o q", "( set +o pipefail; tr -dc a </dev/urandom | head -c 8 )",
    "x=$( set +o pipefail; tr -dc a </dev/urandom | head -c 8 )", "read -r x < <(a | head -1)", "diff <(a | head -1) f",
    "# pipefail-ok: only the first bytes matter\na | head -c 3", "cat <<EOF\na | grep -q b\nEOF\nb", "x=${y//a|b/c}",
    "case $x in a|grep) :;; esac", '[[ "$v" =~ ^(get|head|list) ]] && x', "[[ $a == b || $c ]] | grep -c x", "echo $(( 1 | 2 ))", "a | grep -e -q b", "a | grep -f q b", "a | grep -A1 b",
]


def test_the_check_sees_each_reader() -> None:
    missed = [s for s in FLAGGED if not offenders_in(s)]
    wrong = [s for s in PASSED if offenders_in(s)]
    assert (missed, wrong) == ([], [])
