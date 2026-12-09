"""A deleted user's or agent's toolset sign-ins go on every instance (`toolset_store.delete_owner_credentials`)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents import toolset_store
from app.agents.agent_credentials import revoke_agent_credentials
from tests.unit.api.routes.mcp_route_fakes import FakeConfigService


def _store() -> FakeConfigService:
    return FakeConfigService({
        "/services/toolsets/inst-1/agent-1": {"isAuthenticated": True},
        "/services/toolsets/inst-2/agent-1": {"isAuthenticated": True},
        "/services/toolsets/inst-1/user-1": {"isAuthenticated": True},
        # Not a sign-in: nested under one, or a longer owner id that only starts the same.
        "/services/toolsets/inst-1/agent-1/extra": {"x": 1},
        "/services/toolsets/inst-3/agent-10": {"isAuthenticated": True},
        "/services/toolset-tool-rules/inst-1": {"rules": {}},
    })


class TestDeleteOwnerCredentials:
    async def test_only_exact_sign_ins_of_the_owner_go_and_their_refresh_stops(self) -> None:
        store = _store()
        refresh = MagicMock()
        with patch.object(toolset_store, "_refresh_service", return_value=refresh):
            deleted = await toolset_store.delete_owner_credentials(store, "agent-1")

        assert deleted == 2
        assert "/services/toolsets/inst-1/agent-1" not in store.data
        assert "/services/toolsets/inst-2/agent-1" not in store.data
        for kept in (
            "/services/toolsets/inst-1/user-1",
            "/services/toolsets/inst-1/agent-1/extra",
            "/services/toolsets/inst-3/agent-10",
            "/services/toolset-tool-rules/inst-1",
        ):
            assert kept in store.data
        cancelled = {c.args[0] for c in refresh.cancel_refresh_task.call_args_list}
        assert cancelled == {"/services/toolsets/inst-1/agent-1", "/services/toolsets/inst-2/agent-1"}

    @pytest.mark.parametrize("owner", ["", "a/b"])
    async def test_an_empty_or_nested_owner_removes_nothing(self, owner: str) -> None:
        store = _store()
        with patch.object(toolset_store, "_refresh_service", return_value=None):
            assert await toolset_store.delete_owner_credentials(store, owner) == 0
        assert store.deletes == []

    async def test_a_listing_failure_is_raised_only_when_asked(self) -> None:
        store = MagicMock()
        store.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("down"))
        with patch.object(toolset_store, "_refresh_service", return_value=None):
            assert await toolset_store.delete_owner_credentials(store, "agent-1") == 0
            with pytest.raises(RuntimeError):
                await toolset_store.delete_owner_credentials(store, "agent-1", raise_on_error=True)


class TestRevokeAgentCredentials:
    async def test_every_kind_is_removed_and_counted(self) -> None:
        store = _store()
        with patch.object(toolset_store, "_refresh_service", return_value=None), \
             patch("app.agents.mcp.lifecycle.remove_owner_credentials", new=AsyncMock(return_value=["k"])) as mcp, \
             patch("app.agents.openapi.store.ApiToolsetStore.remove_owner", new=AsyncMock(return_value=3)) as api:
            out = await revoke_agent_credentials(store, "org-1", "agent-1")

        assert out == {"toolsetCredentials": 2, "mcpCredentials": 1, "apiToolsetCredentials": 3}
        mcp.assert_awaited_once_with(store, "org-1", "agent-1")
        api.assert_awaited_once_with("org-1", "agent-1")

    async def test_a_failing_kind_reads_none_and_the_others_still_run(self) -> None:
        store = _store()
        with patch.object(toolset_store, "_refresh_service", return_value=None), \
             patch("app.agents.mcp.lifecycle.remove_owner_credentials", new=AsyncMock(side_effect=RuntimeError("x"))), \
             patch("app.agents.openapi.store.ApiToolsetStore.remove_owner", new=AsyncMock(return_value=0)):
            out = await revoke_agent_credentials(store, "org-1", "agent-1")

        assert out == {"toolsetCredentials": 2, "mcpCredentials": None, "apiToolsetCredentials": 0}
