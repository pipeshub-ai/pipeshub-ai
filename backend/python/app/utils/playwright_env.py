"""Keep ``NODE_OPTIONS`` preloads out of the Playwright driver.

Playwright's Python client runs a bundled Node process (the driver) and the
browser is a child of it. The driver inherits ``NODE_OPTIONS``. Platforms that
auto-instrument Node pods (for example the OpenTelemetry operator) set
``NODE_OPTIONS=--require <agent hook>``. The hook is meant for the app's own
Node process; loaded into the driver it never finishes starting, so
``launch()`` hangs.

``install_clean_driver_env`` is the one way to start the driver: it wraps the
function the chosen engine calls to build the driver's environment, so the strip
covers every caller, including crawl4ai which starts Playwright itself. The
host process's own ``os.environ`` is not changed.
"""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import ModuleType

# Flags that load code into the Node process before its entry point.
_PRELOAD_FLAGS = frozenset(
    {"--require", "-r", "--import", "--loader", "--experimental-loader"}
)
# One option token: runs of anything but an ASCII space (Node splits on spaces only; a tab belongs to the
# token), with "double quoted" parts kept whole.
_TOKEN = re.compile(r'(?:"(?:[^"\\]|\\.)*"|[^ ])+', re.DOTALL)  # DOTALL: a backslash may escape a newline

_lock = threading.Lock()
_ENGINES = ("playwright", "patchright")


def _decode(token: str) -> str:
    """The option as Node reads it: double quotes removed, backslash escapes inside them resolved."""
    out: list[str] = []
    quoted = False
    i = 0
    while i < len(token):
        ch = token[i]
        if ch == "\\" and quoted and i + 1 < len(token):
            i += 1
            out.append(token[i])
        elif ch == '"':
            quoted = not quoted
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def strip_preloads(node_options: str) -> str:
    """Return ``node_options`` without module-preload flags and their values.

    Other options (``--max-old-space-size`` and the like) are kept as written.
    """
    kept: list[str] = []
    skip_value = False
    for token in _TOKEN.findall(node_options or ""):
        decoded = _decode(token)
        if not decoded:
            continue  # Node ignores an empty argument (""), including where a preload's value is expected
        if skip_value:
            skip_value = False
            continue
        # Node reads "_" and "-" alike in option names (--experimental_loader).
        flag = decoded.split("=", 1)[0].replace("_", "-")
        if flag in _PRELOAD_FLAGS:
            skip_value = "=" not in decoded
            continue
        kept.append(token)
    return " ".join(kept)


def clean_driver_env(env: Mapping[str, str]) -> dict[str, str]:
    """Copy of ``env`` whose ``NODE_OPTIONS`` has no preloads (key dropped if empty)."""
    cleaned = dict(env)
    if "NODE_OPTIONS" in cleaned:
        options = strip_preloads(cleaned["NODE_OPTIONS"])
        if options:
            cleaned["NODE_OPTIONS"] = options
        else:
            del cleaned["NODE_OPTIONS"]
    return cleaned


# Playwright 1.66 renamed ``_impl/_transport.py`` to ``_impl/transport.py``; older releases (and patchright
# so far) still use the underscore name. The module that launches the driver is whichever one exists.
_TRANSPORT_MODULES = ("transport", "_transport")


def driver_transport_module(engine: str = "playwright") -> ModuleType:
    """The ``engine`` module that builds the driver's env and starts it (the one that binds ``get_driver_env``).

    Raises ``ImportError`` if no known layout has it, so a new layout fails loudly instead of leaving the
    NODE_OPTIONS hang unfixed.
    """
    import importlib
    import importlib.util

    for name in _TRANSPORT_MODULES:
        qualified = f"{engine}._impl.{name}"
        try:
            found = importlib.util.find_spec(qualified)
        except ModuleNotFoundError:
            found = None
        if found is not None:
            return importlib.import_module(qualified)
    raise ImportError(
        f"{engine}._impl has none of {_TRANSPORT_MODULES}; the NODE_OPTIONS fix cannot find the driver launcher"
    )


def install_clean_driver_env(engine: str = "playwright") -> None:
    """Make every driver ``engine`` starts in this process use a cleaned env. Idempotent per engine.

    ``engine`` is the library the caller is about to use: ``"playwright"``, or ``"patchright"``
    (crawl4ai's browser-like identity). Only that engine is touched, so a mismatch in the other
    never stops a caller that does not use it. Raises if the engine no longer has the hook point,
    so an upgrade fails loudly instead of bringing the hang back.
    """
    if engine not in _ENGINES:
        raise ValueError(f"unknown browser engine {engine!r}; expected one of {_ENGINES}")
    with _lock:
        _wrap(driver_transport_module(engine))


def _wrap(transport: ModuleType) -> None:
    original = transport.get_driver_env  # AttributeError (loud) if the engine dropped the hook point
    if getattr(original, "_cleans_node_options", False):
        return

    def get_driver_env() -> dict:
        return clean_driver_env(original())

    get_driver_env._cleans_node_options = True  # type: ignore[attr-defined]
    transport.get_driver_env = get_driver_env
