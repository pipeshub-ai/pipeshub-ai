"""``grep`` and ``glob`` in a process of their own, which is killed at a time limit.

The caller writes the pattern, and some patterns take hours on one line. Python's ``re`` cannot be stopped and holds
the GIL for a whole match, so in this process such a pattern would stop every other request. The process runs the same
``re`` and ``pathlib``, so a pattern means what it always meant.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.modules.providers.workspace.base import GrepMatch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

SEARCH_SECONDS = 30.0
TOO_SLOW = (
    "The search was stopped after {seconds:g} seconds, so it says nothing about what the files hold. "
    "Search a narrower path, or simplify the pattern: fewer `*` and repeated groups."
)

# The alarm ends the process by itself when the service is gone and nobody is left to kill it.
_ALARM = """
import json, pathlib, re, signal, sys
if hasattr(signal, "alarm"):  # not on Windows
    signal.alarm(int(sys.argv[1]))
"""
_GREP = _ALARM + """
search = re.compile(json.loads(sys.stdin.readline())).search
for text in sys.stdin:
    print(json.dumps([i for i, line in enumerate(json.loads(text).splitlines()) if search(line)]), flush=True)
"""
_GLOB = _ALARM + """
root = pathlib.Path(json.loads(sys.stdin.readline()))
pattern = json.loads(sys.stdin.readline())
try:
    found, refused = sorted(str(p.relative_to(root)) for p in root.glob(pattern) if p.is_file()), None
except (ValueError, NotImplementedError) as exc:  # not a glob
    found, refused = None, [type(exc).__name__, str(exc)]
print(json.dumps([found, refused]))
"""
# Searches of their own threads: slow ones must not take the threads that everything else here uses.
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="workspace-search")


async def run_search(search: Callable[..., Any], *args: object) -> Any:
    return await asyncio.get_running_loop().run_in_executor(_POOL, search, *args)


def _command(script: str) -> list[str]:
    return [sys.executable, "-I", "-c", script, str(int(SEARCH_SECONDS) + 2)]


def matching_lines(pattern: str, files: Iterable[tuple[str, str]]) -> list[GrepMatch]:
    """The lines of ``files`` (path, text) that the regex ``pattern`` finds; TimeoutError past ``SEARCH_SECONDS``."""
    child = subprocess.Popen(_command(_GREP), stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="ascii")
    too_slow = threading.Event()

    def stop() -> None:
        too_slow.set()
        child.kill()

    timer = threading.Timer(SEARCH_SECONDS, stop)
    timer.start()
    matches: list[GrepMatch] = []
    try:
        child.stdin.write(json.dumps(pattern) + "\n")
        for path, text in files:
            child.stdin.write(json.dumps(text) + "\n")
            child.stdin.flush()
            if hits := json.loads(child.stdout.readline()):
                lines = text.splitlines()
                matches += [GrepMatch(path=path, line_number=i + 1, line=lines[i]) for i in hits]
    except (OSError, ValueError):  # the process is gone: a closed pipe, or no answer to read
        if too_slow.is_set():
            raise TimeoutError(TOO_SLOW.format(seconds=SEARCH_SECONDS)) from None
        raise
    finally:
        timer.cancel()
        child.kill()
        child.communicate()
    if too_slow.is_set():  # listing or reading the files took the time, and nothing was left to send
        raise TimeoutError(TOO_SLOW.format(seconds=SEARCH_SECONDS))
    return matches


def matching_files(root: str, pattern: str) -> list[str]:
    """The files under ``root`` that the glob ``pattern`` names, sorted; TimeoutError past ``SEARCH_SECONDS``."""
    try:
        done = subprocess.run(
            _command(_GLOB), input=f"{json.dumps(root)}\n{json.dumps(pattern)}\n",
            capture_output=True, encoding="ascii", timeout=SEARCH_SECONDS, check=True,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(TOO_SLOW.format(seconds=SEARCH_SECONDS)) from None
    found, refused = json.loads(done.stdout)
    if refused:
        kind, why = refused
        raise (NotImplementedError if kind == "NotImplementedError" else ValueError)(why)
    return found
