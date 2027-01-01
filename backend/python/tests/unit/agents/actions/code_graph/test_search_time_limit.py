"""A regex someone wrote runs in a process of its own, which is killed at a time limit."""
from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time

import pytest

from app.agents.actions.code_graph import search

# Passes ``_NESTED_QUANTIFIER`` and takes exponential time on a long word.
COSTLY = r"(\w|\w\w)*!"


def _match(pattern: str, *lines: str) -> list[str]:
    loaded = [("rec-a", list(enumerate(lines, 1))), ("rec-gone", None)]
    found, _ = search._match_lines(search.re.compile(pattern), {"rec-a": "src/a.py"}, set(), loaded, True)
    return [match["text"] for _, match in found]


async def test_a_costly_regex_is_stopped_and_the_loop_runs_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    async def by_text(_graph: object, _blob: object, org_id: str, _connector: str, matcher: object, *_a: object, **_k: object) -> None:
        loaded = [("rec-a", [(1, "a" * 200)])]
        await asyncio.get_running_loop().run_in_executor(
            search._MATCH_POOL, search._match_lines, matcher, {"rec-a": "src/a.py"}, set(), loaded, True)

    monkeypatch.setattr(search, "_by_text", by_text)
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", "1")
    assert not search._NESTED_QUANTIFIER.search(COSTLY)
    waits: list[float] = []

    async def beat() -> None:
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.01)
            waits.append(time.monotonic() - before)

    beats = asyncio.create_task(beat())
    out = await asyncio.wait_for(search.search_code_impl(
        graph_provider=object(), blob_store=object(), connector_id="c", org_id="o", user_id="u",
        pattern=COSTLY, mode="regex", path="src/"), timeout=30)
    beats.cancel()
    assert "took too long" in out["error"]
    assert len(waits) > 10


async def test_a_search_matches_a_regex_apart_and_plain_text_here(monkeypatch: pytest.MonkeyPatch) -> None:
    apart: list[bool] = []

    async def grep(*_a: object, isolated: bool = False, **_k: object) -> search._Grep:
        apart.append(isolated)
        return search._Grep([], [], 0, False, 0, 0)

    async def scoped(*_a: object) -> tuple:
        return "src/", {"rec-a": "src/a.py"}, {"rec-a": {}}, False, {}

    monkeypatch.setattr(search, "_grep", grep)
    monkeypatch.setattr(search, "_scoped_files", scoped)
    monkeypatch.setattr(search, "name_repos_of_shared_paths", lambda *_a: asyncio.sleep(0))
    for mode in ("regex", "text"):
        await search.search_code_impl(
            graph_provider=object(), blob_store=object(), connector_id="c", org_id="o", user_id="u",
            pattern="target", mode=mode, path="src/")
    assert apart == [True, False]


@pytest.mark.skipif(not hasattr(signal, "alarm"), reason="needs SIGALRM")
def test_the_process_ends_by_itself_when_nobody_is_left_to_stop_it() -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", search._MATCH_SCRIPT, "1"],
        input=json.dumps(COSTLY) + "\n" + json.dumps(["a" * 200]), capture_output=True, encoding="ascii", timeout=30, check=False)
    assert done.returncode == -signal.SIGALRM


@pytest.mark.parametrize(("deadline", "seconds"), [("", 40.5), ("120", 108.0), ("0", 540.0)])
def test_the_limit_follows_the_deadline_of_the_route(monkeypatch: pytest.MonkeyPatch, deadline: str, seconds: float) -> None:
    monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", deadline)
    assert search._match_seconds() == seconds


@pytest.mark.parametrize(("pattern", "hit", "miss"), [
    (r"foo\(\w+\)", "foo(bar)", "foo()"),
    ("(?i)i", "\u0131", "x"),
    ("[[:digit:]]", "d]", "5"),
    ('"{e}', '"{e}', '"x'),
    (r"^caf\u00e9\s$", "caf\u00e9\x1c", "cafe "),
    ("a.b", "a\udc80b", "a\nb"),
])
def test_a_pattern_means_what_it_means_to_re(pattern: str, hit: str, miss: str) -> None:
    assert _match(pattern, miss, hit) == [hit.strip()]
