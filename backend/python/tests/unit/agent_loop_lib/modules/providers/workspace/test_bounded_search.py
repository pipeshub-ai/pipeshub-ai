"""The workspace's ``grep`` and ``glob`` end at a time limit, whatever pattern they are given, and answer as before."""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from app.agent_loop_lib.modules.providers.workspace import bounded
from app.agent_loop_lib.modules.providers.workspace.in_memory import (
    InMemoryWorkspaceBackend,
)
from app.agent_loop_lib.modules.providers.workspace.local import LocalWorkspaceBackend
from app.agent_loop_lib.tools.builtin.filesystem.filesystem import GlobTool, GrepTool

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from app.agent_loop_lib.modules.providers.workspace.base import WorkspaceBackend

LONG = "a" * 5000
FILES = {
    "src/app.py": "def main():\n    return 'caf\u00e9'\n\n# TODO: 1234\n",
    "src/deep/er/x.md": "# Title\nsome text  \nTODO later\n",
    "notes.txt": "alpha beta\nbeta alpha\r\nlast line without end",
    "long.txt": LONG,
}
ENDLESS = {
    "nested quantifiers": r"(a+)+$b",
    "overlapping alternatives": r"(a|aa)*!",
    "overlapping classes": r"(\w|\w\w)*!",
    "back-references": r"(a*)*\1!",
    "counted repeats": r"(a{1,30}){1,30}(a{1,30}){1,30}!",
    "many wildcards": ".*a" * 12 + "!",
}


@pytest.fixture(params=["local", "in_memory"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> WorkspaceBackend:
    if request.param == "in_memory":
        return InMemoryWorkspaceBackend(FILES)
    for name, text in FILES.items():
        target = tmp_path / "ws" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    return LocalWorkspaceBackend(str(tmp_path / "ws"))


def _children() -> set[str]:
    listed = subprocess.run(["ps", "-o", "pid=,stat=,args=", "--ppid", str(os.getpid())],
                            capture_output=True, text=True, check=False).stdout
    return {line for line in listed.splitlines() if "signal.alarm" in line}


async def _while_the_loop_beats(call: asyncio.Task) -> tuple[object, int]:
    beats = 0
    while not call.done():
        await asyncio.sleep(0.01)
        beats += 1
    return call.result(), beats


@pytest.mark.parametrize("pattern", ENDLESS.values(), ids=ENDLESS)
async def test_an_endless_pattern_is_stopped_and_the_loop_runs_meanwhile(
    backend: WorkspaceBackend, pattern: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bounded, "SEARCH_SECONDS", 1.0)
    out, beats = await _while_the_loop_beats(asyncio.ensure_future(GrepTool(backend).execute(pattern)))
    assert not out.success
    assert out.error_code == "timeout"
    assert "stopped after 1 seconds" in out.error
    assert beats > 20
    assert not _children()
    # and it goes on answering
    assert (await GrepTool(backend).execute("TODO", "src")).success


def test_files_that_take_too_long_to_list_are_no_empty_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bounded, "SEARCH_SECONDS", 0.2)

    def slow_and_empty() -> Iterator[tuple[str, str]]:
        time.sleep(1)
        yield from ()

    with pytest.raises(TimeoutError, match="stopped after"):
        bounded.matching_lines("x", slow_and_empty())


async def test_an_endless_glob_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "/".join(["d"] * 60)).mkdir(parents=True)
    monkeypatch.setattr(bounded, "SEARCH_SECONDS", 1.0)
    out, beats = await _while_the_loop_beats(
        asyncio.ensure_future(GlobTool(LocalWorkspaceBackend(str(tmp_path))).execute("**/d/" * 12 + "x")))
    assert not out.success
    assert out.error_code == "timeout"
    assert beats > 20
    assert not _children()


async def test_a_glob_of_many_stars_over_names_in_memory_ends() -> None:
    backend = InMemoryWorkspaceBackend({LONG + str(i): "" for i in range(20)})
    assert await backend.glob("*a" * 200 + "!") == []


@pytest.mark.parametrize("pattern", [
    "TODO", r"^\s+return", r"\d{4}", "(?i)title", "beta$", "caf\u00e9", r"(alpha|last)\b", r" +$", "", "a.*b", "nothing here",
])
@pytest.mark.parametrize("scope", [None, "src", "notes.txt"])
async def test_an_ordinary_pattern_finds_what_re_finds(backend: WorkspaceBackend, pattern: str, scope: str | None) -> None:
    found = await backend.grep(pattern, scope)
    # A Windows line end is read as one newline from a file, and splits the same in memory.
    expected = [
        (path, i, line) for path in sorted(FILES) if scope is None or path == scope or path.startswith(scope + "/")
        for i, line in enumerate(FILES[path].splitlines(), 1) if re.search(pattern, line)
    ]
    assert [(m.path, m.line_number, m.line) for m in found] == expected


async def test_a_pattern_that_is_not_one_and_a_missing_path_are_refused_as_before(backend: WorkspaceBackend) -> None:
    with pytest.raises(re.error):
        await backend.grep("(")
    if isinstance(backend, LocalWorkspaceBackend):
        with pytest.raises(FileNotFoundError):
            await backend.grep("x", "gone")


async def test_a_glob_finds_the_files_and_stays_inside(tmp_path: Path) -> None:
    backend = LocalWorkspaceBackend(str(tmp_path / "ws"))
    for name in ("a.py", "src/b.py", "src/deep/c.py"):
        await backend.write_file(name, "")
    (tmp_path / "outside.py").write_text("")
    assert await backend.glob("*.py") == ["a.py"]
    assert await backend.glob("**/*.py") == ["a.py", "src/b.py", "src/deep/c.py"]
    assert await backend.glob("src/*") == ["src/b.py"]
    with pytest.raises(ValueError, match="escapes"):
        await backend.glob("../*.py")
    with pytest.raises(ValueError, match="Unacceptable"):
        await backend.glob("")
    with pytest.raises(NotImplementedError):
        await backend.glob("/etc/*")
