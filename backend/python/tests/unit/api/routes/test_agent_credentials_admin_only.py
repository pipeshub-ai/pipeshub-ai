"""Only an org admin sets a service account agent's credentials and its tool list.

Everyone who uses a service account agent acts with its stored credentials, so choosing them, or the tools that
run with them, is an org-level grant. This build makes that admin-only (``edition_config.agent_credentials_admin_only``,
an extension point an edition may turn off). The role is the live one Node reports: a role that cannot be read is
the sign-in 503, never "allow". ``setByAdmin`` records the setter's role. An admin confirms an existing agent's
tools once (``POST /toolsets/agents/{agentKey}/tool-confirmation``); admins list the agents waiting.
"""

from __future__ import annotations

import importlib
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import edition_config  # must load before the route modules
from app.agents.agent_loop import tool_approvals
from app.api.middlewares.auth import AuthRejected
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.routes import toolsets
from app.modules.agents.service import agent_service as service_module
from app.modules.agents.service.agent_service import AgentService
from app.modules.agents.service.models import AgentActor, AgentPatch
from tests.support.bound_org import bind_test_org
from tests.support.config_service import FakeConfigurationService

if TYPE_CHECKING:
    from collections.abc import Iterator


def _confirmations() -> Any:  # noqa: ANN401
    # Imported where used, so each test of a build without it fails on its own.
    return importlib.import_module("app.agents.agent_tool_confirmation")


ORG = "org-1"
AGENT = "agent-1"
INSTANCE = "inst-1"
SERVICE_AGENT = {"_key": AGENT, "can_edit": True, "isServiceAccount": True, "user_role": "WRITER"}


def _role(status: CallerRoleStatus, role: str = "member") -> AsyncMock:
    return AsyncMock(return_value=CallerRole(status, role))  # type: ignore[arg-type]


ROLES = {
    "admin": _role(CallerRoleStatus.VALID, "admin"),
    "editor": _role(CallerRoleStatus.VALID, "member"),
    "unknown": _role(CallerRoleStatus.UNKNOWN),
}


def _request(config: FakeConfigurationService, body: dict[str, Any] | None = None) -> MagicMock:
    request = MagicMock()
    request.state = MagicMock(spec=[])
    request.state.user = {"userId": "u-1", "orgId": ORG}
    request.app.state.config_service = config
    request.body = AsyncMock(return_value=json.dumps(body or {}).encode())
    return request


def _config() -> FakeConfigurationService:
    return FakeConfigurationService({"/services/toolset-instances": [
        {"_id": INSTANCE, "orgId": ORG, "toolsetType": "jira", "authType": "API_TOKEN"},
    ]})


class TestTheDefault:
    def test_this_build_makes_agent_credentials_admin_only(self) -> None:
        assert edition_config.agent_credentials_admin_only is True
        assert tool_approvals.agent_credentials_admin_only() is True

    def test_an_edition_config_that_does_not_say_is_admin_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delattr(edition_config, "agent_credentials_admin_only")
        assert tool_approvals.agent_credentials_admin_only() is True


async def _save_credential(caller: str, config: FakeConfigurationService) -> Any:  # noqa: ANN401
    request = _request(config, {"auth": {"apiToken": "tok"}})
    with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=dict(SERVICE_AGENT))), \
         patch.object(toolsets, "_refuse_undeclared_auth_fields"), \
         patch.object(toolsets, "_refuse_unusable_settings"), \
         patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES[caller]):
        return await toolsets.authenticate_agent_toolset(AGENT, INSTANCE, request, config_service=config)


def _stored(config: FakeConfigurationService) -> Any:  # noqa: ANN401
    nodes = config._nodes  # pyright: ignore[reportPrivateUsage]
    return [v for k, v in nodes.items() if k.endswith(f"/{AGENT}") and "/services/toolsets/" in k]


class TestSettingAServiceAgentsCredential:
    async def test_an_editor_who_is_not_an_admin_is_refused_and_nothing_is_saved(self) -> None:
        config = _config()
        with pytest.raises(HTTPException) as caught:
            await _save_credential("editor", config)

        assert caught.value.status_code == 403
        assert "organization admin" in caught.value.detail
        assert _stored(config) == []

    async def test_a_role_that_cannot_be_read_is_a_503_never_a_save(self) -> None:
        config = _config()
        with pytest.raises(AuthRejected) as caught:
            await _save_credential("unknown", config)

        assert caught.value.status_code == 503
        assert _stored(config) == []

    async def test_an_admins_credential_is_saved_and_records_the_setters_role(self) -> None:
        config = _config()
        await _save_credential("admin", config)

        (record,) = _stored(config)
        assert record["setByAdmin"] is True

    async def test_an_edition_that_lets_editors_set_them_records_that_an_editor_did(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = _config()
        await _save_credential("editor", config)

        (record,) = _stored(config)
        assert record["setByAdmin"] is False


class TestACredentialChangeRetiresTheConfirmation:
    """The admin confirmed what the old account could list: a credential removed, or set by someone who is not
    an admin, drops the mark, so a still-selected listing tool waits for an admin again."""

    async def _confirmed(self) -> FakeConfigurationService:
        config = _config()
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=[], reason="confirm")
        return config

    async def _remove(self, config: FakeConfigurationService) -> Any:  # noqa: ANN401
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=dict(SERVICE_AGENT))), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["admin"]), \
             patch.object(toolsets, "_remove_credentials", new=AsyncMock()) as remove:
            await toolsets.remove_agent_toolset_credentials(AGENT, INSTANCE, _request(config), config_service=config)
        return remove

    async def test_removing_the_credential_retires_it(self) -> None:
        config = await self._confirmed()
        remove = await self._remove(config)

        remove.assert_awaited_once()
        assert not await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_a_mark_that_cannot_be_dropped_leaves_the_credential(self) -> None:
        config = await self._confirmed()
        config.delete_config = AsyncMock(return_value=False)  # type: ignore[method-assign]
        with pytest.raises(HTTPException) as caught:
            await self._remove(config)

        assert caught.value.status_code == 503

    async def test_an_editor_setting_one_retires_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = await self._confirmed()
        await _save_credential("editor", config)

        assert not await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_a_confirmation_given_while_an_editor_sets_one_is_retired(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An admin confirms between the retirement and the write: that confirmation was of the old account."""
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = _config()
        save = toolsets._save_auth_record  # pyright: ignore[reportPrivateUsage]

        async def confirm_then_save(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=[], reason="confirm")
            return await save(*args, **kwargs)

        with patch.object(toolsets, "_save_auth_record", new=confirm_then_save):
            await _save_credential("editor", config)

        assert not await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_a_confirmation_given_while_an_editor_updates_one_is_retired(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = _config()
        records = MagicMock()

        async def confirm_then_update(*_: Any, **__: Any) -> None:  # noqa: ANN401
            await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=[], reason="confirm")

        records.update = confirm_then_update
        request = _request(config, {"auth": {"apiToken": "tok2"}})
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=dict(SERVICE_AGENT))), \
             patch.object(toolsets, "_refuse_undeclared_auth_fields"), \
             patch.object(toolsets, "_refuse_unusable_settings"), \
             patch.object(toolsets, "legacy_records", return_value=records), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["editor"]):
            await toolsets.update_agent_toolset_credentials(AGENT, INSTANCE, request, config_service=config)

        assert not await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_an_admin_setting_one_keeps_it(self) -> None:
        config = await self._confirmed()
        await _save_credential("admin", config)

        assert await _confirmations().is_confirmed(config, ORG, AGENT)


STORED_TOOLS = [{"name": "jira", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}]}]


class TestAConfirmationCoversOnlyTheCredentialItWasGivenOver:
    """Retiring a confirmation and writing a credential are two writes with no transaction, so the route cannot
    stop a run from reading a confirmation recorded before the new credential. The record's version, written with
    the credential, is what the gate compares: a confirmation names the version each instance held."""

    async def test_every_save_records_a_new_credential_version(self) -> None:
        config = _config()
        await _save_credential("admin", config)
        (first,) = _stored(config)
        await _save_credential("admin", config)
        (second,) = _stored(config)

        assert first["credentialVersion"] and second["credentialVersion"]
        assert first["credentialVersion"] != second["credentialVersion"]

    async def test_a_confirmation_records_the_credential_each_bound_instance_holds(self) -> None:
        config = _config()
        await _save_credential("admin", config)
        (record,) = _stored(config)
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")

        confirmation = await _confirmations().read_confirmation(config, ORG, AGENT)
        assert confirmation["credentials"] == {INSTANCE: record["credentialVersion"]}

    async def test_a_confirmation_read_before_the_second_retirement_does_not_cover_the_new_credential(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An admin confirmed over the old credential; an editor's credential is written and a run reads the
        confirmation before the route retires it again."""
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = _config()
        await _save_credential("editor", config)
        save = toolsets._save_auth_record  # pyright: ignore[reportPrivateUsage]
        seen: list[Any] = []

        async def confirm_then_save(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
            saved = await save(*args, **kwargs)
            seen.append(await _confirmations().read_confirmation(config, ORG, AGENT))
            return saved

        with patch.object(toolsets, "_save_auth_record", new=confirm_then_save):
            await _save_credential("editor", config)

        (record,) = _stored(config)
        assert seen[0] is not None
        account = _confirmations().credential_account(record)
        assert not _confirmations().admits_credential(seen[0], INSTANCE, account)

    @pytest.mark.parametrize("failing_delete", [
        AsyncMock(return_value=False), AsyncMock(side_effect=ConnectionError("store unreachable")),
    ], ids=["kept", "unreachable"])
    async def test_a_second_retirement_that_fails_leaves_a_confirmation_that_covers_nothing_new(
        self, monkeypatch: pytest.MonkeyPatch, failing_delete: AsyncMock,
    ) -> None:
        """The route answers 503 with the new credential stored and the old confirmation still there: no run can
        use that confirmation for the new credential. No ``Retry-After``: the save must not be sent again."""
        monkeypatch.setattr(edition_config, "agent_credentials_admin_only", False)
        config = _config()
        await _save_credential("editor", config)
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        save = toolsets._save_auth_record  # pyright: ignore[reportPrivateUsage]
        original_delete = config.delete_config

        async def save_then_fail_deletes(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            saved = await save(*args, **kwargs)
            config.delete_config = failing_delete  # type: ignore[method-assign]
            return saved

        # The first retirement must not drop the mark, as if an admin confirmed again right after it.
        config.delete_config = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch.object(toolsets, "_save_auth_record", new=save_then_fail_deletes), \
             pytest.raises(HTTPException) as caught:
            await _save_credential("editor", config)
        config.delete_config = original_delete  # type: ignore[method-assign]

        assert caught.value.status_code == 503
        assert "Retry-After" not in (caught.value.headers or {})
        confirmation = await _confirmations().read_confirmation(config, ORG, AGENT)
        (record,) = _stored(config)
        assert confirmation is not None
        assert not _confirmations().admits_credential(
            confirmation, INSTANCE, _confirmations().credential_account(record),
        )

    async def test_the_credential_a_confirmation_was_given_over_is_covered(self) -> None:
        config = _config()
        await _save_credential("admin", config)
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        (record,) = _stored(config)
        stamped = {**record, "setByAdmin": False}

        confirmation = await _confirmations().read_confirmation(config, ORG, AGENT)
        assert _confirmations().admits_credential(confirmation, INSTANCE, _confirmations().credential_account(stamped))
        assert not _confirmations().admits_credential(confirmation, "inst-2", _confirmations().credential_account(stamped))
        assert not _confirmations().admits_credential(confirmation, INSTANCE, None)


class TestChangingAServiceAgentsTools:
    def test_a_save_that_sends_the_tools_unchanged_changes_nothing(self) -> None:
        body = {"toolsets": [{"name": "Jira", "instanceId": INSTANCE, "tools": [{"name": "search_issues", "fullName": "x"}]}]}
        assert not service_module._changes_tool_list(body, {"toolsets": STORED_TOOLS})
        assert not service_module._changes_tool_list({"name": "Renamed"}, {"toolsets": STORED_TOOLS})

    @pytest.mark.parametrize("body", [
        {"toolsets": [{"name": "jira", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}, {"name": "list_users"}]}]},
        {"toolsets": []},
        {"mcpServers": [{"instanceId": "m-1", "name": "x", "allTools": True}]},
        {"apiToolsetTools": ["api-1:get_people"]},
    ])
    def test_adding_or_removing_a_tool_is_a_change(self, body: dict[str, Any]) -> None:
        assert service_module._changes_tool_list(body, {"toolsets": STORED_TOOLS, "mcpServers": [], "apiToolsetTools": []})

    def test_a_toolset_name_compares_as_it_is_stored(self) -> None:
        """The toolset edge keeps the name without spaces or underscores: resending the builder's form is no
        change, so it needs no admin."""
        stored = [{"name": "jiradatacenter", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}]}]
        body = {"toolsets": [{"name": "jira_data_center", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}]}]}
        assert not service_module._changes_tool_list(body, {"toolsets": stored})

    def test_an_mcp_server_sent_without_a_name_is_a_change(self) -> None:
        """The save drops an entry without a name, which detaches the server: it cannot compare as unchanged."""
        stored = [{"instanceId": "m-1", "name": "x", "tools": [{"name": "t"}]}]
        body = {"mcpServers": [{"instanceId": "m-1", "tools": [{"name": "t"}]}]}
        assert service_module._changes_tool_list(body, {"mcpServers": stored})

    def test_mcp_servers_that_could_not_be_read_count_as_changed(self) -> None:
        assert service_module._changes_tool_list({"mcpServers": []}, {"mcpServers": [], "mcpServersUnavailable": True})

    async def _update(
        self, admin_check: Any, body: dict[str, Any], config: FakeConfigurationService | None = None,  # noqa: ANN401
        commit: AsyncMock | None = None,
    ) -> tuple[AgentService, Any]:
        graph = AsyncMock()
        graph.opens_explicit_transaction = MagicMock(return_value=True)
        graph.is_write_conflict = MagicMock(return_value=False)
        if commit is not None:
            graph.commit_transaction = commit
        service = AgentService(
            graph=graph, config=config or FakeConfigurationService({}), logger=MagicMock(), admin_check=admin_check,
        )
        stored = {**SERVICE_AGENT, "toolsets": STORED_TOOLS}
        graph.get_agent.return_value = stored  # read again before the write: nobody changed it meanwhile
        actor = AgentActor(user_key="k-1", user_id="u-1", org_id=ORG)
        with patch.object(service_module, "check_agent_permission_or_503", new=AsyncMock(return_value={"can_edit": True, "user_role": "WRITER"})), \
             patch.object(service_module, "get_agent_or_503", new=AsyncMock(return_value=stored)), \
             patch.object(service_module, "_assert_toolsets_visible", new=AsyncMock(return_value={})):
            return service, await service.update(actor, AGENT, AgentPatch.model_validate(body))

    async def test_an_editor_who_is_not_an_admin_cannot_add_a_tool(self) -> None:
        refuse = AsyncMock(side_effect=HTTPException(status_code=403, detail="no"))
        body = {"toolsets": [{"name": "jira", "tools": [{"name": "search_issues"}, {"name": "list_users"}]}]}
        with pytest.raises(HTTPException) as caught:
            await self._update(refuse, body)

        assert caught.value.status_code == 403
        assert "tools of a service account agent" in refuse.await_args.kwargs["detail"]

    async def test_an_unchanged_list_is_not_rewritten(self) -> None:
        """Nothing to write: rewriting from this request's copy, read before an admin's change commits, would
        restore the list the admin replaced."""
        refuse = AsyncMock(side_effect=HTTPException(status_code=403, detail="no"))
        body = {"name": "Renamed", "toolsets": [{"name": "Jira", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}]}]}
        service, answer = await self._update(refuse, body)

        refuse.assert_not_awaited()
        assert answer["status"] == "success" and "toolsConfirmed" not in answer
        graph = service._graph  # pyright: ignore[reportPrivateUsage]
        saved = graph.update_agent.await_args.args[1]
        assert "toolsets" not in saved and saved["name"] == "Renamed"
        graph.begin_transaction.assert_not_awaited()

    async def test_an_admins_change_confirms_the_tools_it_saves(self) -> None:
        config = FakeConfigurationService({})
        body = {"toolsets": [{"name": "jira", "instanceId": INSTANCE, "tools": [{"name": "search_issues"}, {"name": "list_users"}]}]}
        _, answer = await self._update(AsyncMock(), body, config)

        assert answer["toolsConfirmed"] is True
        confirmation = await _confirmations().read_confirmation(config, ORG, AGENT)
        assert confirmation["tools"] == {"jira": ["list_users", "search_issues"]}

    async def test_a_confirmation_that_is_not_saved_is_reported_apart_from_the_save(self) -> None:
        config = FakeConfigurationService({})
        config.set_config = AsyncMock(side_effect=ConnectionError("store down"))  # type: ignore[method-assign]
        body = {"toolsets": [{"name": "jira", "instanceId": INSTANCE, "tools": [{"name": "list_users"}]}]}
        _, answer = await self._update(AsyncMock(), body, config)

        assert answer["status"] == "success" and answer["toolsConfirmed"] is False

    async def test_a_save_that_does_not_commit_leaves_the_stored_confirmation(self) -> None:
        """The agent keeps its old tools then, so what an admin confirmed for them must still hold."""
        config = FakeConfigurationService({})
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        before = await _confirmations().read_confirmation(config, ORG, AGENT)
        with pytest.raises(ConnectionError):
            await self._update(AsyncMock(), {"toolsets": []}, config, AsyncMock(side_effect=ConnectionError("graph down")))

        assert before is not None
        assert await _confirmations().read_confirmation(config, ORG, AGENT) == before

    async def test_a_role_that_cannot_be_read_is_a_503_never_a_change(self) -> None:
        from app.api.routes.agent import _only_an_administrator_may_bind

        request = MagicMock()
        with patch("app.api.routes.agent.fetch_caller_role", new=ROLES["unknown"]):
            body = {"toolsets": [{"name": "jira", "tools": [{"name": "list_users"}]}]}
            with pytest.raises(AuthRejected) as caught:
                await self._update(lambda **kw: _only_an_administrator_may_bind(request, MagicMock(), **kw), body)

        assert caught.value.status_code == 503


class TestConfirmingAnAgent:
    async def _confirm(self, caller: str, agent: dict[str, Any], config: FakeConfigurationService) -> Any:  # noqa: ANN401
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=dict(agent))), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES[caller]):
            return await toolsets.confirm_agent_tools(AGENT, _request(config))

    async def test_an_admin_confirms_and_the_agents_people_lists_may_run(self) -> None:
        config = _config()
        answer = await self._confirm("admin", SERVICE_AGENT, config)

        assert answer["confirmed"] is True and answer["serviceAccount"] is True
        assert await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_a_confirmation_covers_the_tools_selected_when_it_was_given(self) -> None:
        config = _config()
        agent = {**SERVICE_AGENT, "toolsets": STORED_TOOLS}
        await self._confirm("admin", agent, config)
        confirmation = await _confirmations().read_confirmation(config, ORG, AGENT)
        assert confirmation["tools"] == {"jira": ["search_issues"]}
        assert confirmation["instances"] == {"jira": [INSTANCE]}

        added = {**agent, "toolsets": [{"name": "jira", "tools": [{"name": "search_issues"}, {"name": "list_users"}]}]}
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=added)):
            answer = await toolsets.get_agent_tool_confirmation(AGENT, _request(config))
        assert answer["confirmed"] is False

    async def test_a_confirmation_covers_only_the_instance_bound_when_it_was_given(self) -> None:
        config = _config()
        agent = {**SERVICE_AGENT, "toolsets": STORED_TOOLS}
        await self._confirm("admin", agent, config)

        swapped = {**agent, "toolsets": [{**STORED_TOOLS[0], "instanceId": "inst-2"}]}
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=swapped)):
            answer = await toolsets.get_agent_tool_confirmation(AGENT, _request(config))
        assert answer["confirmed"] is False

    @pytest.mark.parametrize(("caller", "status", "error"), [("editor", 403, HTTPException), ("unknown", 503, AuthRejected)])
    async def test_anyone_else_is_refused_and_nothing_is_confirmed(self, caller: str, status: int, error: type) -> None:
        config = _config()
        with pytest.raises(error) as caught:
            await self._confirm(caller, SERVICE_AGENT, config)

        assert caught.value.status_code == status
        assert not await _confirmations().is_confirmed(config, ORG, AGENT)

    async def test_an_agent_that_is_not_a_service_account_has_nothing_to_confirm(self) -> None:
        with pytest.raises(HTTPException) as caught:
            await self._confirm("admin", {**SERVICE_AGENT, "isServiceAccount": False}, _config())
        assert caught.value.status_code == 400

    async def test_a_confirmation_that_cannot_be_read_is_a_503_not_unconfirmed(self) -> None:
        config = _config()
        config.get_config = AsyncMock(side_effect=ConnectionError("store down"))  # type: ignore[method-assign]
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=dict(SERVICE_AGENT))):
            with pytest.raises(HTTPException) as caught:
                await toolsets.get_agent_tool_confirmation(AGENT, _request(config))
        assert caught.value.status_code == 503

    async def test_admins_list_the_service_agents_no_admin_has_confirmed(self) -> None:
        config = _config()
        await _confirmations().confirm(config, ORG, "agent-done", "admin-1", toolsets=[], reason="confirm")
        graph = AsyncMock()
        graph.get_all_agents = AsyncMock(return_value=[
            {"_key": "agent-done", "name": "Done", "isServiceAccount": True},
            {"_key": "agent-waiting", "name": "Waiting", "isServiceAccount": True},
            {"_key": "agent-plain", "name": "Plain", "isServiceAccount": False},
        ])
        graph.get_agent = AsyncMock(return_value={"_key": "agent-done", "isServiceAccount": True, "toolsets": []})
        with patch.object(toolsets, "_get_graph_provider", return_value=graph), \
             patch.object(toolsets, "get_user_or_503", new=AsyncMock(return_value={"_key": "k-1"})), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["admin"]):
            answer = await toolsets.list_agents_awaiting_confirmation(_request(config))

        assert answer == {"agents": [{"agentKey": "agent-waiting", "name": "Waiting"}]}

    async def test_an_agent_whose_confirmation_predates_a_listing_tool_still_waits(self) -> None:
        """An admin confirmed only search_issues; list_users was added since without a confirmation (an editor's
        change, or an admin's whose confirmation was not saved). Its runs hold list_users, so the admin must see it."""
        config = _config()
        await _confirmations().confirm(config, ORG, "agent-done", "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        await _confirmations().confirm(config, ORG, "agent-added", "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        added = [{**STORED_TOOLS[0], "tools": [{"name": "search_issues"}, {"name": "list_users"}]}]
        documents = {
            "agent-done": {"_key": "agent-done", "isServiceAccount": True, "toolsets": STORED_TOOLS},
            "agent-added": {"_key": "agent-added", "isServiceAccount": True, "toolsets": added},
        }
        graph = AsyncMock()
        graph.get_all_agents = AsyncMock(return_value=[
            {"_key": "agent-done", "name": "Done", "isServiceAccount": True},
            {"_key": "agent-added", "name": "Added", "isServiceAccount": True},
        ])
        graph.get_agent = AsyncMock(side_effect=lambda key, *_, **__: documents[key])
        with patch.object(toolsets, "_get_graph_provider", return_value=graph), \
             patch.object(toolsets, "get_user_or_503", new=AsyncMock(return_value={"_key": "k-1"})), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["admin"]):
            answer = await toolsets.list_agents_awaiting_confirmation(_request(config))

        assert answer == {"agents": [{"agentKey": "agent-added", "name": "Added"}]}

    async def test_an_agent_whose_credential_an_editor_changed_since_still_waits(self) -> None:
        """The confirmation names the credential held when it was given. An editor set another since and its
        second retirement failed: the gate holds the listing tools, so the admin's list and status must say so."""
        config = _config()
        for key in ("agent-done", "agent-changed"):
            config.put(f"/services/toolsets/{INSTANCE}/{key}", {"isAuthenticated": True, "credentialVersion": "v-1"})
            await _confirmations().confirm(config, ORG, key, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        config.put(f"/services/toolsets/{INSTANCE}/agent-changed", {
            "isAuthenticated": True, "credentialVersion": "v-2", "setByAdmin": False,
        })
        documents = {key: {"_key": key, "isServiceAccount": True, "toolsets": STORED_TOOLS} for key in ("agent-done", "agent-changed")}
        graph = AsyncMock()
        graph.get_all_agents = AsyncMock(return_value=[
            {"_key": "agent-done", "name": "Done", "isServiceAccount": True},
            {"_key": "agent-changed", "name": "Changed", "isServiceAccount": True},
        ])
        graph.get_agent = AsyncMock(side_effect=lambda key, *_, **__: documents[key])
        with patch.object(toolsets, "_get_graph_provider", return_value=graph), \
             patch.object(toolsets, "get_user_or_503", new=AsyncMock(return_value={"_key": "k-1"})), \
             patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["admin"]):
            answer = await toolsets.list_agents_awaiting_confirmation(_request(config))
        assert answer == {"agents": [{"agentKey": "agent-changed", "name": "Changed"}]}

        statuses = {}
        for key in ("agent-done", "agent-changed"):
            with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=documents[key])):
                statuses[key] = (await toolsets.get_agent_tool_confirmation(key, _request(config)))["confirmed"]
        assert statuses == {"agent-done": True, "agent-changed": False}

    async def test_a_credential_an_admin_set_since_leaves_it_confirmed(self) -> None:
        config = _config()
        config.put(f"/services/toolsets/{INSTANCE}/{AGENT}", {"isAuthenticated": True, "credentialVersion": "v-1"})
        await _confirmations().confirm(config, ORG, AGENT, "admin-1", toolsets=STORED_TOOLS, reason="confirm")
        config.put(f"/services/toolsets/{INSTANCE}/{AGENT}", {
            "isAuthenticated": True, "credentialVersion": "v-2", "setByAdmin": True,
        })
        agent = {**SERVICE_AGENT, "toolsets": STORED_TOOLS}
        with patch.object(toolsets, "_resolve_agent_with_permission", new=AsyncMock(return_value=agent)):
            answer = await toolsets.get_agent_tool_confirmation(AGENT, _request(config))
        assert answer["confirmed"] is True

    async def test_a_member_cannot_list_them(self) -> None:
        with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new=ROLES["editor"]):
            with pytest.raises(HTTPException) as caught:
                await toolsets.list_agents_awaiting_confirmation(_request(_config()))
        assert caught.value.status_code == 403


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org(ORG)
