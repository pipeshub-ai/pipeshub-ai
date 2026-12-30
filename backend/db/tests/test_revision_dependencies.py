"""A revision that calls a ``kernel`` function comes after the revision that makes it, by its own chain or ``depends_on`` (static: no database needed).

Alembic orders the revisions of different branches by their dependencies only. Without one the order is whatever it happens to pick, so an empty database
builds by luck, and the next branch can end it.
"""
from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

import pytest
from alembic.script import ScriptDirectory

from db.locations import DB_DIR, version_locations

if TYPE_CHECKING:
    from pathlib import Path

    from alembic.script import Script

_MADE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+kernel\.(\w+)\s*\(", re.IGNORECASE)
_CALLED = re.compile(r"\bkernel\.(\w+)\s*\(", re.IGNORECASE)
_DEFAULT = re.compile(r"\bDEFAULT\b|=", re.IGNORECASE)
_NAME = re.compile(r"\w+")
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/|^\s*#[^\n]*", re.DOTALL | re.MULTILINE)


def _text(revision: Script) -> str:
    """The revision's Python and the SQL files it runs (``run_sql``, ``run_vetted``), without comments."""
    return _text_of(DB_DIR / revision.path)


def _text_of(py: Path) -> str:
    strings = {n.value for n in ast.walk(ast.parse(py.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    vetted = [py.parent / "vetted" / f"{name}.sql" for name in sorted(strings) if _NAME.fullmatch(name)]      # named in place or in a list
    return "\n".join(_COMMENT.sub("", f.read_text(encoding="utf-8")) for f in (py, py.with_suffix(".sql"), *vetted) if f.is_file())


def _arguments(text: str, opening: int) -> list[str]:
    """What stands between the parenthesis at ``opening`` and the one that closes it, split at its own commas."""
    found, start, depth, quoted = [], opening + 1, 0, False
    for at in range(opening, len(text)):
        c = text[at]
        if c == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if (c == "," and depth == 1) or depth == 0:
            found.append(text[start:at].strip())
            start = at + 1
        if depth == 0:
            break
    return [a for a in found if a]


def _kernel_functions(pattern: re.Pattern[str], text: str) -> set[tuple[str, int, int]]:
    """Each kernel function ``pattern`` finds: its name in lower case, as PostgreSQL reads an unquoted one, and the fewest and the most arguments
    (a parameter with a default may be left out)."""
    found = set()
    for match in pattern.finditer(text):
        arguments = _arguments(text, match.end() - 1)
        optional = sum(bool(_DEFAULT.search(a)) for a in arguments) if pattern is _MADE else 0
        found.add((match[1].lower(), len(arguments) - optional, len(arguments)))
    return found


def _undeclared(script: ScriptDirectory, text_of: dict[str, str]) -> list[str]:
    """Each call of a kernel function by a revision that neither makes it, with that many arguments, nor comes after one that does."""
    makers: dict[str, set[tuple[str, int, int]]] = {}
    for rid, text in text_of.items():
        for name, fewest, most in _kernel_functions(_MADE, text):
            makers.setdefault(name, set()).add((rid, fewest, most))
    found = []
    for rid, text in sorted(text_of.items()):
        before = {r.revision for r in script.revision_map.iterate_revisions(rid, "base", inclusive=True, implicit_base=True)}
        for name, _, count in sorted(_kernel_functions(_CALLED, text)):
            made = makers.get(name, set())
            # A count no revision offers is not a question of order (or was put together in Python): the name alone is checked.
            fit = {maker for maker, fewest, most in made if fewest <= count <= most} or {maker for maker, _, _ in made}
            if fit and not fit & before:
                found.append(f"{rid} calls kernel.{name} with {count} arguments: name {min(fit)}, which makes it, in depends_on")
    return found


@pytest.fixture(scope="module")
def script() -> ScriptDirectory:
    return ScriptDirectory(str(DB_DIR), version_locations=version_locations())


def test_a_revision_names_the_one_that_makes_each_kernel_function_it_calls(script: ScriptDirectory) -> None:
    text_of = {r.revision: _text(r) for r in script.walk_revisions()}
    assert any("exempt_trigger" in t for rid, t in text_of.items() if rid.startswith("retrieval_")), "no SQL was read"
    undeclared = _undeclared(script, text_of)
    assert not undeclared, "\n".join(undeclared)


@pytest.mark.parametrize("call", ["run_vetted(__file__, 'f')", 'run_vetted(__file__, "f")', "run_vetted(__file__, *NAMES)"])
def test_the_sql_of_a_vetted_file_is_read_however_its_name_is_quoted(tmp_path: Path, call: str) -> None:
    (tmp_path / "vetted").mkdir()
    (tmp_path / "vetted" / "f.sql").write_text("SELECT kernel.exempt_trigger('t');")
    revision = tmp_path / "0001_r.py"
    revision.write_text(f"NAMES = ('f',)\n\ndef upgrade():\n    {call}\n")
    assert _kernel_functions(_CALLED, _text_of(revision)) == {("exempt_trigger", 1, 1)}


@pytest.mark.parametrize("made", ["CREATE FUNCTION kernel.exempt_trigger(p text)", "create or replace function KERNEL.Exempt_Trigger (p text)"])
@pytest.mark.parametrize("called", ["SELECT kernel.exempt_trigger('t')", "SELECT KERNEL.EXEMPT_TRIGGER ('t')"])
def test_a_call_is_matched_to_its_function_in_any_case(script: ScriptDirectory, made: str, called: str) -> None:
    """Of two revisions of different branches with nothing between them, the one that calls is reported."""
    found = _undeclared(script, {"kernel_0001": called, "retrieval_0001": made})
    assert found == ["kernel_0001 calls kernel.exempt_trigger with 1 arguments: name retrieval_0001, which makes it, in depends_on"]


@pytest.mark.parametrize(("call", "needs"), [
    ("SELECT kernel.f('a')", None),
    ("SELECT kernel.f('a, (b', ARRAY[1, 2])", None),
    ("SELECT kernel.f('a', g(1, 2), 3)", "kernel_0002"),
    ("SELECT kernel.f(1, 2, 3, 4)", None),
])
def test_a_call_needs_the_revision_that_makes_the_function_with_that_many_arguments(script: ScriptDirectory, call: str, needs: str | None) -> None:
    """The call stands in ``kernel_0001``, so what ``kernel_0002`` makes is not there yet."""
    made = {"kernel_0001": "CREATE FUNCTION kernel.f(a text, b int[] DEFAULT NULL)", "kernel_0002": "CREATE FUNCTION kernel.f(a text, b int, c int = 0)"}
    found = _undeclared(script, {**made, "kernel_0001": f"{made['kernel_0001']}; {call}"})
    assert found == ([f"kernel_0001 calls kernel.f with 3 arguments: name {needs}, which makes it, in depends_on"] if needs else [])


def test_the_five_argument_register_function_is_not_taken_for_the_first_one(script: ScriptDirectory) -> None:
    text_of = {r.revision: _text(r) for r in script.walk_revisions()}
    text_of["kernel_0003"] += "SELECT kernel.register_function('f()', 'read', NULL, 'org', false);"
    assert _undeclared(script, text_of) == ["kernel_0003 calls kernel.register_function with 5 arguments: name kernel_0009, which makes it, in depends_on"]
