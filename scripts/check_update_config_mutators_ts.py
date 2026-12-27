#!/usr/bin/env python3
"""Fail when a Node ``updateConfig(kv, cipher, key, mutate)`` mutator ignores the value it is given, or cannot be followed.

The TypeScript twin of check_update_config_mutators.py: a mutator that returns a value built from an earlier read
(``() => next``, ``(_current) => record``) overwrites whatever changed between that read and the write. A mutator computes
from its argument and returns ``NO_CHANGE`` when the argument no longer matches what the change assumed. Checked: every
call of ``updateConfig(...)`` or ``<receiver>.updateConfig(...)`` with four or more arguments. The fourth is the mutator:
an arrow function or function expression, or a name bound in the same file (``const m = ...``, ``function m``), is
followed (``svc["updateConfig"](...)`` too); its first parameter must appear in its body outside comments and strings, not only as ``void current``, and not
only inside a nested function that declares the same name, and not only copied into a variable that is never read.
Known residuals (review by reading): a value passed on to a function that ignores it; a mutator that is an imported function. A mutator that cannot be followed is reported.
Allowlist: every ``*update_config_mutator_allowlist_ts.txt`` under ``scripts/``, one ``path::enclosing function: reason``
per line, for a write that is genuinely unconditional; an entry that matches no finding any more fails too.

Usage: check_update_config_mutators_ts.py [root ...]   (default: every directory under backend/nodejs/apps that has code)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
SKIP = {"node_modules", "tests", "dist", "coverage", ".git"}
CALL = re.compile(r"(?<![\w$])updateConfig\s*(?:<[^()]*?>)?\s*\(")
FUNC = re.compile(r"(?:\basync\s+)?(?:function\b\s*\w*\s*)?\(([^()]*)\)\s*(?::[^=]*?)?(?:=>)?\s*\{?", re.S)


def _balanced(text: str, start: int) -> tuple[str, int]:
    """The text inside the parentheses opened just before ``start``, and the index after the close."""
    depth, i, quote = 1, start, ""
    while i < len(text) and depth:
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        i += 1
    return text[start : i - 1], i


def _top_level_args(inner: str) -> list[str]:
    args, depth, quote, cur = [], 0, "", []
    i = 0
    while i < len(inner):
        c = inner[i]
        if quote:
            cur.append(c)
            if c == "\\":
                i += 1
                cur.append(inner[i : i + 1])
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
            cur.append(c)
        elif c in "([{<" and not (c == "<" and inner[i : i + 2] in ("<=", "<<")):
            depth += c != "<"
            cur.append(c)
        elif c in ")]}":
            depth -= 1
            cur.append(c)
        elif c == "," and depth == 0:
            args.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    args.append("".join(cur))
    return [a.strip() for a in args if a.strip()]


def _blank(text: str) -> str:
    """``text`` with comments and the text of string literals replaced by spaces (code inside ``${...}`` is kept)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("".join(ch if ch == "\n" else " " for ch in text[i:j]))
            i = j
        elif c in "'\"":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            out.append(" " * (min(j, n - 1) + 1 - i))
            i = min(j, n - 1) + 1
        elif c == "`":
            out.append(" ")
            i += 1
            while i < n and text[i] != "`":
                if text[i] == "\\":
                    out.append("  ")
                    i += 2
                elif text.startswith("${", i):
                    depth, j = 1, i + 2
                    while j < n and depth:
                        depth += (text[j] == "{") - (text[j] == "}")
                        j += 1
                    out.append(" " + text[i + 2 : j - 1] + " ")
                    i = j
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
            out.append(" ")
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _expr_end(text: str, start: int) -> int:
    """The end of the arrow-function body that starts at ``start``: a balanced ``{...}``, else up to a top-level , ; ) ]."""
    k = start
    while k < len(text) and text[k].isspace():
        k += 1
    depth = 0
    i = k
    while i < len(text):
        c = text[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i
            depth -= 1
            if depth == 0 and text[k] == "{":
                return i + 1
        elif c in ",;" and depth == 0:
            return i
        i += 1
    return len(text)


HEAD = re.compile(
    r"\s*(?:async\s+)?(?:function\b\s*\*?\s*[\w$]*\s*)?(\((?:[^()]|\([^()]*\))*\)|[\w$]+)\s*(?::[^=>{]*?)?\s*(=>)?\s*", re.S
)


def _split(source: str) -> tuple[list[str], str] | None:
    m = HEAD.match(source)
    if not m:
        return None
    raw = m.group(1)
    params = [p.strip() for p in re.split(r",(?![^<(\[]*[>)\]])", raw[1:-1] if raw.startswith("(") else raw) if p.strip()]
    return params, source[m.end() :]


def _declaration(text: str, name: str) -> str | None:
    """The function bound to ``name`` in this file (``const name = ...``, ``function name(...) {...}``)."""
    m = re.search(r"(?:const|let|var)\s+" + re.escape(name) + r"\s*(?::[^=]+?)?=\s*", text)
    if m:
        end = text.find(";", m.end())
        return text[m.end() : (len(text) if end < 0 else end)]
    m = re.search(r"function\s*\*?\s+" + re.escape(name) + r"\s*\(", text)
    if m:
        brace = text.find("{", m.end())
        return text[m.start() : _expr_end(text, brace)] if brace >= 0 else None
    return None


def _without_shadowing(body: str, name: str) -> str:
    """``body`` with the nested functions that declare ``name`` as their own parameter blanked out."""
    pattern = re.compile(
        r"\(\s*" + re.escape(name) + r"\b[^()]*\)\s*(?::[^=>{]*?)?=>|(?<![\w$.])" + re.escape(name) + r"\s*=>|function\s*[\w$]*\s*\(\s*" + re.escape(name) + r"\b[^()]*\)"
    )
    out, pos = [], 0
    for m in pattern.finditer(body):
        if m.start() < pos:
            continue
        end = _expr_end(body, m.end())
        out.append(body[pos : m.start()])
        out.append(" " * (end - m.start()))
        pos = end
    out.append(body[pos:])
    return "".join(out)


def _is_parameter(text: str, pos: int, name: str) -> bool:
    """Whether ``name`` is a parameter of a function (or method) declared before ``pos``: a mutator passed through."""
    heads = re.finditer(r"(?:function\s*\*?\s*[\w$]*|[\w$]+\s*=\s*(?:async\s*)?|(?:async\s+)?[\w$]+)\s*(?:<[^()]*?>)?\s*\(((?:[^()]|\([^()]*\))*)\)", text[:pos])
    return any(re.search(r"(?<![\w$.])" + re.escape(name) + r"\b", m.group(1)) for m in heads)


def _verdict(mutate: str, text: str, pos: int = 0) -> str | None:
    """None when the mutator uses its argument; else why not."""
    source = mutate.strip()
    if re.fullmatch(r"[\w$]+", source):
        declared = _declaration(text, source)
        if declared is None:
            return "forward" if _is_parameter(text, pos, source) else "cannot be followed"
        source = declared
    split = _split(_blank(source))
    if split is None:
        return "cannot be followed"
    params, body = split
    if not params:
        return "ignores"
    name = re.split(r"[:=?]", params[0])[0].strip()
    if not name or name.startswith("_"):
        return "ignores"
    body = re.sub(r"\bvoid\s+" + re.escape(name) + r"\b", " ", _without_shadowing(body, name))
    # `const kept = current;` and `kept` never read again: the value goes nowhere.
    for alias in re.findall(r"(?:const|let|var)\s+([\w$]+)\s*(?::[^=;]+)?=\s*" + re.escape(name) + r"\s*;", body):
        body = re.sub(r"(?:const|let|var)\s+" + re.escape(alias) + r"\s*(?::[^=;]+)?=\s*" + re.escape(name) + r"\s*;", " ", body, count=1)
        if not re.search(r"(?<![\w$.])" + re.escape(alias) + r"(?![\w$])", body):
            continue
        body = body.replace(alias, name)
    return None if re.search(r"(?<![\w$.])" + re.escape(name) + r"(?![\w$])", body) else "ignores"


def _enclosing(text: str, pos: int) -> str:
    found = "<module>"
    for m in re.finditer(r"(?:^|\n)[ \t]*(?:export\s+)?(?:default\s+)?(?:(?:public|private|protected|static|async)\s+)*(?:const\s+|function\s+)?([A-Za-z_$][\w$]*)\s*(?:=\s*(?:async\s*)?\(|\(|<)", text[:pos]):
        if m.group(1) not in ("if", "for", "while", "switch", "catch", "return", "await", "try"):
            found = m.group(1)
    return found


def default_roots() -> list[Path]:
    base = REPO / "backend" / "nodejs" / "apps"
    return [d for d in sorted(base.iterdir()) if d.is_dir() and d.name not in SKIP and not d.name.startswith(".") and any(d.rglob("*.ts"))] if base.is_dir() else []


def scan(roots: list[Path]) -> list[tuple[str, str, int, str]]:
    out = []
    for root in roots:
        for path in sorted(root.rglob("*.ts")):
            if SKIP & set(path.parts):
                continue
            raw = path.read_text(encoding="utf-8")
            raw = re.sub(r"\[\s*['\"]updateConfig['\"]\s*\]", ".updateConfig", raw)  # svc["updateConfig"](...)
            text = _blank(raw)
            for m in CALL.finditer(text):
                inner, _ = _balanced(text, m.end())
                args = _top_level_args(inner)
                if len(args) < 4:
                    continue
                verdict = _verdict(args[3], text, m.start())
                if verdict in (None, "forward"):
                    continue
                rel = path.resolve().relative_to(REPO).as_posix() if path.resolve().is_relative_to(REPO) else path.as_posix()
                why = (
                    "the updateConfig mutator ignores the value it is given; compute from it and return NO_CHANGE when it no longer matches"
                    if verdict == "ignores"
                    else "the updateConfig mutator cannot be followed (build it as an arrow function or a function in this file)"
                )
                out.append((rel, _enclosing(text, m.start()), text.count("\n", 0, m.start()) + 1, why))
    return out


def allowlist() -> dict[str, str]:
    entries: dict[str, str] = {}
    for path in sorted(SCRIPTS.rglob("*update_config_mutator_allowlist_ts.txt")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            site, _, reason = line.partition(": ")
            if not reason.strip():
                raise SystemExit(f"{path.name}: '{site}' has no reason")
            entries[site.strip()] = reason.strip()
    return entries


def check(roots: list[Path]) -> list[str]:
    allowed, seen, problems = allowlist(), set(), []
    for rel, scope, line, why in scan(roots):
        site = f"{rel}::{scope}"
        if site in allowed:
            seen.add(site)
        else:
            problems.append(f"{rel}:{line} ({scope}): {why}")
    if {str(r) for r in roots} >= {str(r) for r in default_roots()}:
        problems += [f"update_config_mutator_allowlist_ts: '{s}' matches no finding any more; remove it" for s in sorted(set(allowed) - seen)]
    return problems


def main(argv: list[str]) -> int:
    problems = check([Path(a) for a in argv] or default_roots())
    for p in problems:
        print(p)  # noqa: T201 - a command-line tool reports on stdout
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
