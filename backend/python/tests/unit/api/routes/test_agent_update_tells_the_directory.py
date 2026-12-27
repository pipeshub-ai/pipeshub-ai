"""An agent save that fails after its document may be written still tells the directory, as main did."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.routes import agent as agent_routes


@pytest.mark.asyncio
async def test_a_save_that_fails_after_the_document_still_sends_the_directory_event(monkeypatch) -> None:
    events = SimpleNamespace(agent_changed=AsyncMock())
    sync = AsyncMock()
    service = SimpleNamespace(update=AsyncMock(side_effect=RuntimeError("toolset write failed")))
    monkeypatch.setattr(agent_routes, "get_services", AsyncMock(return_value={"logger": MagicMock()}))
    monkeypatch.setattr(agent_routes, "_get_user_context", lambda request: {"userId": "u1", "orgId": "o1"})
    monkeypatch.setattr(agent_routes, "current_org_id", lambda: "o1")
    monkeypatch.setattr(agent_routes, "_administers_for_a_tool_edit", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_routes, "_build_agent_actor", AsyncMock(return_value=SimpleNamespace(user_key="u1")))
    monkeypatch.setattr(agent_routes, "_write_hooks", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_routes, "_agent_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(agent_routes, "directory_events", lambda request: events)
    monkeypatch.setattr(agent_routes, "_sync_agent", sync)

    with pytest.raises(RuntimeError, match="toolset write failed"):
        await agent_routes._write_draft(MagicMock(), "agent-1", {"name": "New name"})

    events.agent_changed.assert_awaited_once()
    assert events.agent_changed.await_args.args[:2] == ("o1", "agent-1")
    sync.assert_not_awaited()


def test_no_agent_code_reads_the_service_agent_key_main_renamed() -> None:
    """main renamed `service_agent_shared_databases_only` to `service_agent`; a reader of the old key never fires."""
    from pathlib import Path

    app = Path(agent_routes.__file__).resolve().parents[2]
    stale = [str(p) for p in app.rglob("*.py") if "service_agent_shared_databases_only" in p.read_text(encoding="utf-8")]
    assert stale == []
