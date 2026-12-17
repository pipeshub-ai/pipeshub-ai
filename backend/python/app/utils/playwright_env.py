"""Keep ``NODE_OPTIONS`` preloads out of the Playwright driver.

Playwright's Python client runs a bundled Node process (the driver) and the
browser is a child of it. The driver inherits ``NODE_OPTIONS``. Platforms that
auto-instrument Node pods (for example the OpenTelemetry operator) set
``NODE_OPTIONS=--require <agent hook>``. The hook is meant for the app's own
Node process; loaded into the driver it never finishes starting, so
``launch()`` hangs.

``install_clean_driver_env`` is the one way to start the driver: it wraps the
function Playwright calls to build the driver's environment, so the strip
covers every caller, including crawl4ai which starts Playwright itself. The
host process's own ``os.environ`` is not changed.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping

# Flags that load code into the Node process before its entry point.
_PRELOAD_FLAGS = frozenset(
    {"--require", "-r", "--import", "--loader", "--experimental-loader"}
)
# One option token: runs of non-space, with "double quoted" parts kept whole.
_TOKEN = re.compile(r'(?:"(?:[^"\\]|\\.)*"|\S)+')

_lock = threading.Lock()
_installed = False


def strip_preloads(node_options: str) -> str:
    """Return ``node_options`` without module-preload flags and their values.

    Other options (``--max-old-space-size`` and the like) are kept as written.
    """
    kept: list[str] = []
    skip_value = False
    for token in _TOKEN.findall(node_options or ""):
        if skip_value:
            skip_value = False
            continue
        # Node reads "_" and "-" alike in option names (--experimental_loader).
        flag = token.split("=", 1)[0].replace("_", "-")
        if flag in _PRELOAD_FLAGS:
            skip_value = "=" not in token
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


def install_clean_driver_env() -> None:
    """Make every Playwright driver this process starts use a cleaned env. Idempotent.

    Raises if Playwright no longer has the hook point, so an upgrade fails
    loudly instead of bringing the hang back.
    """
    global _installed
    with _lock:
        if _installed:
            return
        import importlib

        # crawl4ai's browser-like identity runs on patchright, a Playwright fork with the same driver.
        for package, required in (("playwright", True), ("patchright", False)):
            try:
                transport = importlib.import_module(f"{package}._impl._transport")
            except ImportError:
                if required:
                    raise
                continue
            _wrap(transport)
        _installed = True


def _wrap(transport) -> None:
    original = transport.get_driver_env
    if getattr(original, "_cleans_node_options", False):
        return  # a retry after a failed install must not stack wrappers

    def get_driver_env() -> dict:
        return clean_driver_env(original())

    get_driver_env._cleans_node_options = True  # type: ignore[attr-defined]
    transport.get_driver_env = get_driver_env
