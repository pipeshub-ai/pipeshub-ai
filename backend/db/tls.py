"""The services' TLS note (``app/core/db/tls.py``, standard library only), read by file path so the app package is never loaded.

The migration image copies that one file (``Dockerfile``), so ``PG_MIGRATE_URL`` and ``PG_ADMIN_URL`` are judged by the same
code and text as the services' URLs.
"""
import functools
import importlib.util
from types import ModuleType

from db.locations import BACKEND_DIR


@functools.cache
def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_pipeshub_tls", BACKEND_DIR / "python" / "app" / "core" / "db" / "tls.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def note_plaintext(var: str, url: str) -> None:
    _module().note_plaintext(var, url)
