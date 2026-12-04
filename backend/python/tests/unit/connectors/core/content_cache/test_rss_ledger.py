"""The fetch memory ledger where the platform has no ``fcntl`` (Windows)."""

from __future__ import annotations

import importlib.util
import sys
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache import rss_ledger

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_imports_and_admits_where_the_platform_has_no_fcntl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Importing ``fcntl`` crashed the connectors and query services on Windows. Without it the ledger loads and
    works unlocked; a fresh copy is loaded, so the module everything else imported keeps its lock."""
    monkeypatch.setitem(sys.modules, "fcntl", None)  # makes ``import fcntl`` raise ImportError
    spec = importlib.util.spec_from_file_location("rss_ledger_without_fcntl", rss_ledger.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module.fcntl is None
    ledger = module.RssLedger(tmp_path / ".rss-ledger")
    ticket = ledger.admit(100, available=10_000)
    assert ticket is not None
    if sys.platform.startswith("linux"):  # elsewhere there is no /proc, so no row is ever live
        assert [row.ticket for row in ledger.rows()] == [ticket]
    ledger.release(ticket)
    assert ledger.rows() == []
