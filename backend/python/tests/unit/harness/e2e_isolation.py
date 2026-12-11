"""Import the options-matrix runner (``integration-tests/harness/e2e``) without leaving its ``scripts.py`` on ``sys.path``.

Its modules import one another by bare name, and one of them is called ``scripts``. Leaving that directory first on ``sys.path`` (or its
module in ``sys.modules`` as ``scripts``) makes every later ``scripts.<name>`` import of ``backend/python/scripts`` or ``app.scripts``'s
neighbour fail with "'scripts' is not a package", in whichever order the files are collected. So the directory is on the path only
inside ``e2e_on_path``, the runner's ``scripts`` is loaded under its own name, and both are gone when the block ends.
"""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import ModuleType

_NAME = "e2e_runner_scripts"


def e2e_scripts(e2e: Path) -> ModuleType:
    """The runner's ``scripts.py`` under a unique name (one copy per process)."""
    if _NAME not in sys.modules:
        spec = importlib.util.spec_from_file_location(_NAME, e2e / "scripts.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[_NAME] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(_NAME, None)  # a half-initialised module must not be handed to the next caller
            raise
    return sys.modules[_NAME]


@contextmanager
def e2e_on_path(e2e: Path, *extra: Path) -> Iterator[None]:
    """Put ``e2e`` (and ``extra``) first on ``sys.path`` and the runner's module as ``scripts``; undo both on exit."""
    runner = e2e_scripts(e2e)
    paths = [str(p) for p in (e2e, *extra)]
    had = "scripts" in sys.modules
    previous = sys.modules.get("scripts")
    sys.path[:0] = paths
    sys.modules["scripts"] = runner
    try:
        yield
    finally:
        for p in paths:
            if p in sys.path:
                sys.path.remove(p)
        if had:
            sys.modules["scripts"] = previous  # type: ignore[assignment]
        else:
            sys.modules.pop("scripts", None)
