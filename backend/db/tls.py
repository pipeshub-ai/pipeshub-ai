"""The services' TLS note (``app/core/db/tls.py``, standard library only), read by file path so the app package is never loaded.

The migration image copies that one file (``Dockerfile``), so ``PG_MIGRATE_URL`` and ``PG_ADMIN_URL`` are judged by the same
code and text as the services' URLs.
"""
import functools
import importlib.util
import logging
from types import ModuleType

from db.locations import BACKEND_DIR

# The db tools configure no logging, and Python's fallback prints only warnings: the info lines (sslmode=disable, PG_ALLOW_PLAINTEXT)
# would be lost.
_log = logging.getLogger("db.tls")
_log.setLevel(logging.INFO)
_log.addHandler(logging.StreamHandler())


@functools.cache
def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_pipeshub_tls", BACKEND_DIR / "python" / "app" / "core" / "db" / "tls.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def note_plaintext(var: str, url: str) -> None:
    _module().note_plaintext(var, url, _log, driver="libpq")
