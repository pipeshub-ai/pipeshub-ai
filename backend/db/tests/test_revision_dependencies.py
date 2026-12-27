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

_MADE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+kernel\.(\w+)", re.IGNORECASE)
_CALLED = re.compile(r"\bkernel\.(\w+)\s*\(", re.IGNORECASE)
_NAME = re.compile(r"\w+")
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/|^\s*#[^\n]*", re.DOTALL | re.MULTILINE)


def _text(revision: Script) -> str:
    """The revision's Python and the SQL files it runs (``run_sql``, ``run_vetted``), without comments."""
    return _text_of(DB_DIR / revision.path)


def _text_of(py: Path) -> str:
    strings = {n.value for n in ast.walk(ast.parse(py.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    vetted = [py.parent / "vetted" / f"{name}.sql" for name in sorted(strings) if _NAME.fullmatch(name)]      # named in place or in a list
    return "\n".join(_COMMENT.sub("", f.read_text(encoding="utf-8")) for f in (py, py.with_suffix(".sql"), *vetted) if f.is_file())


def _kernel_functions(pattern: re.Pattern[str], text: str) -> set[str]:
    """The names ``pattern`` finds, in lower case: PostgreSQL reads an unquoted name in any case as that."""
    return {name.lower() for name in pattern.findall(text)}


def _undeclared(script: ScriptDirectory, text_of: dict[str, str]) -> list[str]:
    """Each call of a kernel function by a revision that neither makes it nor comes after one that does."""
    makers: dict[str, set[str]] = {}
    for rid, text in text_of.items():
        for name in _kernel_functions(_MADE, text):
            makers.setdefault(name, set()).add(rid)
    found = []
    for rid, text in sorted(text_of.items()):
        before = {r.revision for r in script.revision_map.iterate_revisions(rid, "base", inclusive=True, implicit_base=True)}
        found += [f"{rid} calls kernel.{name}: name {min(makers[name])}, which makes it, in depends_on"
                  for name in sorted(_kernel_functions(_CALLED, text)) if name in makers and not makers[name] & before]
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
    assert _kernel_functions(_CALLED, _text_of(revision)) == {"exempt_trigger"}


@pytest.mark.parametrize("made", ["CREATE FUNCTION kernel.exempt_trigger()", "create or replace function KERNEL.Exempt_Trigger()"])
@pytest.mark.parametrize("called", ["SELECT kernel.exempt_trigger('t')", "SELECT KERNEL.EXEMPT_TRIGGER ('t')"])
def test_a_call_is_matched_to_its_function_in_any_case(script: ScriptDirectory, made: str, called: str) -> None:
    """Of two revisions of different branches with nothing between them, the one that calls is reported."""
    found = _undeclared(script, {"kernel_0001": called, "retrieval_0001": made})
    assert found == ["kernel_0001 calls kernel.exempt_trigger: name retrieval_0001, which makes it, in depends_on"]
