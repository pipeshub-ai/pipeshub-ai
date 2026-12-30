"""What the user service's answer to a confirmation becomes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.custom_source import held


@pytest.mark.parametrize(
    ("answer", "result", "opened"),
    [
        ({"accountId": "u1", "lifted": True}, "applied", [["u1"]]),
        ({"accountId": "u1", "lifted": False}, "unchanged", [["u1"]]),
        ({"accountId": None, "lifted": False}, "unchanged", []),
        ({"accountId": None, "lifted": False, "checking": True}, "checking", []),
    ],
)
async def test_confirm(monkeypatch: pytest.MonkeyPatch, answer: dict, result: str, opened: list) -> None:
    calls: list = []
    monkeypatch.setattr(held, "push_rows_for", lambda _graph: SimpleNamespace(holds=AsyncMock(return_value=True)))
    monkeypatch.setattr(held, "post_to_node", AsyncMock(return_value=answer))
    monkeypatch.setattr(held, "open_soon", lambda _store, _config, _org, accounts: calls.append(accounts))
    assert await held.Held(MagicMock(), MagicMock()).confirm("org-1", "src-1", "ann@acme.com", "s-1", "boss") == result
    assert calls == opened
