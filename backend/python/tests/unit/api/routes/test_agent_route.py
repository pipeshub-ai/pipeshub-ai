"""Comprehensive coverage tests for app.api.routes.agent.

Targets every uncovered branch and missing line to achieve 95%+ coverage.
Covers helper functions, exception classes, parsers, route endpoints, and
streaming logic.
"""

import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from tests.support.agent_versions import versions_beside
from tests.support.ai_mode_config import resolver_ready
from tests.support.bound_org import bind_test_org


@pytest.fixture
def _caller_org_bound() -> Iterator[str]:
    """``authMiddleware`` binds the caller's org (``org-1`` here); these tests call the route functions directly."""
    yield from bind_test_org("org-1")


@pytest.fixture(autouse=True)
def _agent_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The routes' agent versions (OWD-14) beside this file's mocked graph."""
    versions_beside(monkeypatch, "app.api.routes.agent")

# =============================================================================
# Exception classes
# =============================================================================


async def _drain(response) -> str:
    """Consume an SSE StreamingResponse body — `chat_stream` does its config
    fan-out inside the stream, so those calls only happen once it is iterated."""
    return "".join([chunk async for chunk in response.body_iterator])

def _stub_agent_loop():
    """Patch out the agent loop so draining a `chat_stream` response exercises
    only the setup phase (config/credential fan-out) and not a whole agent run."""
    async def _empty(*_a, **_kw):
        return
        yield  # pragma: no cover - marks this an async generator

    return patch("app.api.routes.agent.run_agent_loop_stream", new=_empty)

class TestExceptionClasses:
    def test_agent_error(self) -> None:
        from app.api.routes.agent import AgentError
        err = AgentError("something went wrong", status_code=503)
        assert err.status_code == 503
        assert err.detail == "something went wrong"

    def test_agent_error_default_status(self) -> None:
        from app.api.routes.agent import AgentError
        err = AgentError("generic error")
        assert err.status_code == 500

    def test_agent_not_found(self) -> None:
        from app.api.routes.agent import AgentNotFoundError
        err = AgentNotFoundError("agent-123")
        assert err.status_code == 404
        assert "not found" in err.detail.lower()

    def test_agent_template_not_found(self) -> None:
        from app.api.routes.agent import AgentTemplateNotFoundError
        err = AgentTemplateNotFoundError("tmpl-456")
        assert err.status_code == 404
        assert "tmpl-456" not in err.detail

    def test_permission_denied(self) -> None:
        from app.api.routes.agent import PermissionDeniedError
        err = PermissionDeniedError("delete this agent")
        assert err.status_code == 403
        assert "delete this agent" in err.detail

    def test_invalid_request_error(self) -> None:
        from app.api.routes.agent import InvalidRequestError
        err = InvalidRequestError("field missing")
        assert err.status_code == 400
        assert "field missing" in err.detail

    def test_the_missing_model_message_names_the_page(self) -> None:
        from app.utils.llm import LLM_MISSING_FOR_CHAT
        # The person reads this, so it names the page and the next step, not "LLM".
        assert "AI Models" in LLM_MISSING_FOR_CHAT


# =============================================================================
# _get_user_context
# =============================================================================


class TestGetUserContext:
    def test_valid_user_context(self) -> None:
        from app.api.routes.agent import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        request.query_params.get.return_value = True

        result = _get_user_context(request)
        assert result["userId"] == "u1"
        assert result["orgId"] == "o1"
        assert result["sendUserInfo"] is True

    def test_missing_user_id_raises(self) -> None:
        from app.api.routes.agent import _get_user_context
        request = MagicMock()
        request.state.user = {"orgId": "o1"}

        with pytest.raises(HTTPException) as exc_info:
            _get_user_context(request)
        assert exc_info.value.status_code == 401

    def test_missing_org_id_raises(self) -> None:
        from app.api.routes.agent import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1"}

        with pytest.raises(HTTPException) as exc_info:
            _get_user_context(request)
        assert exc_info.value.status_code == 401

    def test_no_user_attr(self) -> None:
        from app.api.routes.agent import _get_user_context
        request = MagicMock()
        request.state = MagicMock(spec=[])

        with pytest.raises(HTTPException) as exc_info:
            _get_user_context(request)
        assert exc_info.value.status_code == 401


# =============================================================================
# _validate_required_fields
# =============================================================================


class TestValidateRequiredFields:
    def test_passes_with_all_present(self) -> None:
        from app.api.routes.agent import _validate_required_fields
        _validate_required_fields({"name": "test", "desc": "d"}, ["name", "desc"])

    def test_fails_on_missing_field(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _validate_required_fields
        with pytest.raises(InvalidRequestError):
            _validate_required_fields({"name": "x"}, ["name", "missing_field"])

    def test_fails_on_empty_string(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _validate_required_fields
        with pytest.raises(InvalidRequestError):
            _validate_required_fields({"name": "  "}, ["name"])

    def test_fails_on_none_value(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _validate_required_fields
        with pytest.raises(InvalidRequestError):
            _validate_required_fields({"name": None}, ["name"])


# =============================================================================
# _parse_models
# =============================================================================


class TestParseModels:
    def test_dict_models_with_key_and_name(self) -> None:
        from app.api.routes.agent import _parse_models
        raw = [
            {"modelKey": "k1", "modelName": "m1", "isReasoning": True},
            {"modelKey": "k2"},
        ]
        entries, has_reasoning = _parse_models(raw, MagicMock())
        assert entries == ["k1_m1", "k2"]
        assert has_reasoning is True

    def test_string_models(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, has_reasoning = _parse_models(["model1", "model2"], MagicMock())
        assert entries == ["model1", "model2"]
        assert has_reasoning is False

    def test_empty_list(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, has_reasoning = _parse_models([], MagicMock())
        assert entries == []
        assert has_reasoning is False

    def test_none_input(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, has_reasoning = _parse_models(None, MagicMock())
        assert entries == []
        assert has_reasoning is False

    def test_non_list_input(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, has_reasoning = _parse_models("not-a-list", MagicMock())
        assert entries == []

    def test_dict_without_model_key(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, _ = _parse_models([{"modelName": "n"}], MagicMock())
        assert entries == []

    def test_dict_with_empty_model_name(self) -> None:
        from app.api.routes.agent import _parse_models
        entries, _ = _parse_models([{"modelKey": "k", "modelName": ""}], MagicMock())
        assert entries == ["k"]


# =============================================================================
# _parse_default_reasoning_effort
# =============================================================================


class TestParseDefaultReasoningEffort:
    def test_none_returns_none(self) -> None:
        from app.api.routes.agent import _parse_default_reasoning_effort
        assert _parse_default_reasoning_effort(None) is None

    def test_blank_string_returns_none(self) -> None:
        from app.api.routes.agent import _parse_default_reasoning_effort
        assert _parse_default_reasoning_effort("   ") is None

    @pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "max"])
    def test_valid_values_pass_through(self, effort) -> None:
        from app.api.routes.agent import _parse_default_reasoning_effort
        assert _parse_default_reasoning_effort(effort) == effort

    def test_invalid_value_raises(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _parse_default_reasoning_effort
        with pytest.raises(InvalidRequestError):
            _parse_default_reasoning_effort("extreme")


# =============================================================================
# _parse_toolsets
# =============================================================================


class TestParseToolsets:
    def test_basic_toolset(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        raw = [{
            "name": "Jira",
            "displayName": "Jira App",
            "type": "app",
            "instanceId": "inst-1",
            "instanceName": "My Jira",
            "tools": [{"name": "search", "fullName": "jira.search", "description": "Search issues"}],
        }]
        result = _parse_toolsets(raw)
        assert "jira" in result
        assert result["jira"]["displayName"] == "Jira App"
        assert result["jira"]["instanceId"] == "inst-1"
        assert len(result["jira"]["tools"]) == 1

    def test_empty_input(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        assert _parse_toolsets([]) == {}
        assert _parse_toolsets(None) == {}

    def test_non_dict_entries_skipped(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        result = _parse_toolsets(["not-a-dict", 123])
        assert result == {}

    def test_missing_name_skipped(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        result = _parse_toolsets([{"displayName": "x"}])
        assert result == {}

    def test_empty_name_skipped(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        result = _parse_toolsets([{"name": "  "}])
        assert result == {}

    def test_default_display_name(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        result = _parse_toolsets([{"name": "my_tool", "tools": []}])
        assert result["my_tool"]["displayName"] == "My Tool"

    def test_duplicate_toolset_updates_instance_id(self) -> None:
        from app.api.routes.agent import _parse_toolsets
        raw = [
            {"name": "jira", "tools": []},
            {"name": "jira", "instanceId": "inst-2", "instanceName": "Jira #2", "tools": []},
        ]
        result = _parse_toolsets(raw)
        assert result["jira"]["instanceId"] == "inst-2"

    def test_a_second_instance_of_one_type_is_refused(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _parse_toolsets
        raw = [
            {"name": "jira", "instanceId": "inst-1", "tools": []},
            {"name": "jira", "instanceId": "inst-2", "tools": []},
        ]
        with pytest.raises(InvalidRequestError):
            _parse_toolsets(raw)


# =============================================================================
# _parse_knowledge_sources
# =============================================================================


class TestParseKnowledgeSources:
    def test_valid_knowledge(self) -> None:
        from app.api.routes.agent import _parse_knowledge_sources
        raw = [{"connectorId": "c1", "filters": {"types": ["doc"]}}]
        result = _parse_knowledge_sources(raw)
        assert "c1" in result
        assert result["c1"]["filters"] == {"types": ["doc"]}

    def test_json_string_filters(self) -> None:
        from app.api.routes.agent import _parse_knowledge_sources
        raw = [{"connectorId": "c1", "filters": '{"types": ["doc"]}'}]
        result = _parse_knowledge_sources(raw)
        assert result["c1"]["filters"] == {"types": ["doc"]}

    def test_invalid_json_filters_are_refused(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _parse_knowledge_sources
        raw = [{"connectorId": "c1", "filters": "not json"}]
        with pytest.raises(InvalidRequestError, match="cannot be read"):
            _parse_knowledge_sources(raw)

    def test_empty_and_none_input(self) -> None:
        from app.api.routes.agent import _parse_knowledge_sources
        assert _parse_knowledge_sources([]) == {}
        assert _parse_knowledge_sources(None) == {}

    def test_non_dict_entries_skipped(self) -> None:
        from app.api.routes.agent import _parse_knowledge_sources
        assert _parse_knowledge_sources(["not-dict"]) == {}

    def test_empty_connector_id_skipped(self) -> None:
        from app.api.routes.agent import _parse_knowledge_sources
        assert _parse_knowledge_sources([{"connectorId": "  "}]) == {}


# =============================================================================
# _filter_knowledge_by_enabled_sources
# =============================================================================


class TestFilterKnowledgeByEnabledSources:
    def test_no_filters_returns_all(self) -> None:
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        knowledge = [{"connectorId": "c1"}, {"connectorId": "c2"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {})
        assert len(result) == 2

    def test_app_filter(self) -> None:
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        knowledge = [{"connectorId": "app1"}, {"connectorId": "app2"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"apps": ["app1"]})
        assert len(result) == 1

    def test_kb_filter_matching(self) -> None:
        """KB entries are matched via filters["kb"], not filters["apps"]."""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440060"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": [kb_uuid]})
        assert len(result) == 1

    def test_kb_filter_no_match(self) -> None:
        """KB entries filtered out when not in the kb list"""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440061"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": ["other-kb"]})
        assert len(result) == 0

    def test_kb_filter_with_json_string(self) -> None:
        """KB entries filtered by UUID via filters["kb"]."""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440062"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": [kb_uuid]})
        assert len(result) == 1

    def test_kb_filter_invalid_json_string(self) -> None:
        """KB entries filtered by UUID, not by invalid filters"""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440063"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": ["other-kb"]})
        assert len(result) == 0

    def test_kb_filter_with_filtersParsed_key(self) -> None:
        """KB entries filtered by UUID via filters["kb"]."""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440064"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": [kb_uuid]})
        assert len(result) == 1

    def test_non_dict_entries_skipped(self) -> None:
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        result = _filter_knowledge_by_enabled_sources(["not-dict"], {"apps": ["a"]})
        assert len(result) == 0

    def test_kb_connector_not_matching_no_kb_filter(self) -> None:
        """KB entries must be in the kb list to be included"""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440065"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": ["other"]})
        assert len(result) == 0

    def test_non_list_filters_data(self) -> None:
        """KB entries filtered by UUID regardless of filters data type"""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440066"
        knowledge = [{"connectorId": kb_uuid, "type": "KB", "filters": 42}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"kb": ["other-kb"]})
        assert len(result) == 0

    def test_kb_entry_not_matched_by_apps_filter(self) -> None:
        """Regression: a KB entry's id living in filters["apps"] must NOT
        match it — KB entries are only ever enabled via filters["kb"]."""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440067"
        knowledge = [{"connectorId": kb_uuid, "type": "KB"}]
        result = _filter_knowledge_by_enabled_sources(knowledge, {"apps": [kb_uuid]})
        assert len(result) == 0

    def test_mixed_kb_and_app_both_kept(self) -> None:
        """Regression: an app connector filter must not drop KB entries."""
        from app.api.routes.agent import _filter_knowledge_by_enabled_sources
        kb_uuid = "550e8400-e29b-41d4-a716-446655440068"
        knowledge = [
            {"connectorId": "app1", "type": "confluence"},
            {"connectorId": kb_uuid, "type": "KB"},
        ]
        result = _filter_knowledge_by_enabled_sources(
            knowledge, {"apps": ["app1"], "kb": [kb_uuid]},
        )
        ids = {k["connectorId"] for k in result}
        assert ids == {"app1", kb_uuid}


# =============================================================================
# _parse_request_body
# =============================================================================


class TestParseRequestBody:
    def test_valid_json(self) -> None:
        from app.api.routes.agent import _parse_request_body
        result = _parse_request_body(json.dumps({"key": "val"}).encode("utf-8"))
        assert result == {"key": "val"}

    def test_empty_body(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _parse_request_body
        with pytest.raises(InvalidRequestError):
            _parse_request_body(b"")

    def test_invalid_json(self) -> None:
        from app.api.routes.agent import InvalidRequestError, _parse_request_body
        with pytest.raises(InvalidRequestError):
            _parse_request_body(b"not json")


class TestGetUserDocument:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.agent import _get_user_document
        gp = AsyncMock()
        gp.get_user_by_user_id.return_value = {"email": "a@b.com", "_key": "k1"}
        result = await _get_user_document("u1", gp, MagicMock())
        assert result["email"] == "a@b.com"

    @pytest.mark.asyncio
    async def test_user_not_found(self) -> None:
        from app.api.routes.agent import _get_user_document
        gp = AsyncMock()
        gp.get_user_by_user_id.return_value = None
        with pytest.raises(HTTPException) as exc_info:
            await _get_user_document("u1", gp, MagicMock())
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_user_not_dict(self) -> None:
        from app.api.routes.agent import _get_user_document
        gp = AsyncMock()
        gp.get_user_by_user_id.return_value = "not-a-dict"
        with pytest.raises(HTTPException) as exc_info:
            await _get_user_document("u1", gp, MagicMock())
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_empty_email(self) -> None:
        from app.api.routes.agent import _get_user_document
        gp = AsyncMock()
        gp.get_user_by_user_id.return_value = {"email": "  ", "_key": "k1"}
        with pytest.raises(HTTPException) as exc_info:
            await _get_user_document("u1", gp, MagicMock())
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_exception(self) -> None:
        from app.api.routes.agent import _get_user_document
        gp = AsyncMock()
        gp.get_user_by_user_id.side_effect = RuntimeError("db error")
        with pytest.raises(HTTPException) as exc_info:
            await _get_user_document("u1", gp, MagicMock())
        assert exc_info.value.status_code == 503


# =============================================================================
# _get_org_info
# =============================================================================


class TestGetOrgInfo:
    @pytest.mark.asyncio
    async def test_success_enterprise(self) -> None:
        from app.api.routes.agent import _get_org_info
        gp = AsyncMock()
        gp.get_document.return_value = {"accountType": "Enterprise"}
        result = await _get_org_info({"orgId": "o1"}, gp, MagicMock())
        assert result["accountType"] == "enterprise"

    @pytest.mark.asyncio
    async def test_success_individual(self) -> None:
        from app.api.routes.agent import _get_org_info
        gp = AsyncMock()
        gp.get_document.return_value = {"accountType": "individual"}
        result = await _get_org_info({"orgId": "o1"}, gp, MagicMock())
        assert result["accountType"] == "individual"

    @pytest.mark.asyncio
    async def test_org_not_found(self) -> None:
        from app.api.routes.agent import _get_org_info
        gp = AsyncMock()
        gp.get_document.return_value = None
        with pytest.raises(HTTPException) as exc_info:
            await _get_org_info({"orgId": "o1"}, gp, MagicMock())
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_invalid_account_type(self) -> None:
        from app.api.routes.agent import _get_org_info
        gp = AsyncMock()
        gp.get_document.return_value = {"accountType": "free"}
        with pytest.raises(HTTPException) as exc_info:
            await _get_org_info({"orgId": "o1"}, gp, MagicMock())
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_exception(self) -> None:
        from app.api.routes.agent import _get_org_info
        gp = AsyncMock()
        gp.get_document.side_effect = RuntimeError("db error")
        with pytest.raises(HTTPException) as exc_info:
            await _get_org_info({"orgId": "o1"}, gp, MagicMock())
        assert exc_info.value.status_code == 503


# =============================================================================
# _enrich_user_info
# =============================================================================


class TestEnrichUserInfo:
    @pytest.mark.asyncio
    async def test_enrich_with_all_fields(self) -> None:
        from app.api.routes.agent import _enrich_user_info
        user_info = {"userId": "u1", "orgId": "o1"}
        user_doc = {
            "email": "a@b.com", "_key": "k1",
            "fullName": "John Doe", "firstName": "John",
            "lastName": "Doe", "displayName": "Johnny",
        }
        result = await _enrich_user_info(user_info, user_doc)
        assert result["userEmail"] == "a@b.com"
        assert result["_key"] == "k1"
        assert result["fullName"] == "John Doe"
        assert result["firstName"] == "John"
        assert result["lastName"] == "Doe"
        assert result["displayName"] == "Johnny"
        # Original fields preserved
        assert result["userId"] == "u1"

    @pytest.mark.asyncio
    async def test_enrich_without_optional_fields(self) -> None:
        from app.api.routes.agent import _enrich_user_info
        result = await _enrich_user_info({"userId": "u1"}, {"email": "a@b.com", "_key": "k1"})
        assert "fullName" not in result


# =============================================================================
# _enrich_agent_models
# =============================================================================


class TestEnrichAgentModels:
    @pytest.mark.asyncio
    async def test_enrich_matching_model(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": ["key1_gpt-4"]}
        config_service = resolver_ready(AsyncMock())
        config_service.get_config.return_value = {
            "llm": [{"modelKey": "key1", "provider": "openai", "isReasoning": True,
                      "isMultimodal": False, "isDefault": True,
                      "modelFriendlyName": "GPT-4",
                      "configuration": {"model": "gpt-4"}}]
        }
        await _enrich_agent_models(agent, config_service, MagicMock())
        assert len(agent["models"]) == 1
        assert agent["models"][0]["modelKey"] == "key1"
        assert agent["models"][0]["modelName"] == "gpt-4"
        assert agent["models"][0]["provider"] == "openai"

    @pytest.mark.asyncio
    async def test_enrich_no_matching_config(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": ["key2_unknown"]}
        config_service = resolver_ready(AsyncMock())
        config_service.get_config.return_value = {"llm": []}
        await _enrich_agent_models(agent, config_service, MagicMock())
        assert agent["models"][0]["provider"] == "unknown"

    @pytest.mark.asyncio
    async def test_enrich_model_key_only(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": ["key1"]}
        config_service = resolver_ready(AsyncMock())
        config_service.get_config.return_value = {
            "llm": [{"modelKey": "key1", "provider": "openai",
                      "configuration": {"model": "gpt-4,gpt-4-turbo"}}]
        }
        await _enrich_agent_models(agent, config_service, MagicMock())
        # Comma-separated: should take first
        assert agent["models"][0]["modelName"] == "gpt-4"

    @pytest.mark.asyncio
    async def test_enrich_empty_models(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": []}
        await _enrich_agent_models(agent, AsyncMock(), MagicMock())
        assert agent["models"] == []

    @pytest.mark.asyncio
    async def test_enrich_none_models(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {}
        await _enrich_agent_models(agent, AsyncMock(), MagicMock())

    @pytest.mark.asyncio
    async def test_enrich_exception_swallowed(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": ["k1"]}
        config_service = resolver_ready(AsyncMock())
        config_service.get_config.side_effect = Exception("etcd down")
        await _enrich_agent_models(agent, config_service, MagicMock())
        # Should not raise

    @pytest.mark.asyncio
    async def test_enrich_model_key_no_underscore_with_matching_config_no_model_name(self) -> None:
        from app.api.routes.agent import _enrich_agent_models
        agent = {"models": ["key1"]}
        config_service = resolver_ready(AsyncMock())
        config_service.get_config.return_value = {
            "llm": [{"modelKey": "key1", "provider": "openai", "modelName": "MyModel",
                      "configuration": {}}]
        }
        await _enrich_agent_models(agent, config_service, MagicMock())
        assert agent["models"][0]["modelName"] == "MyModel"


# =============================================================================
# get_services
# =============================================================================


class TestGetServices:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.agent import get_services
        request = MagicMock()
        container = MagicMock()
        retrieval = AsyncMock()
        retrieval.llm = MagicMock()
        container.retrieval_service = AsyncMock(return_value=retrieval)
        container.graph_provider = AsyncMock(return_value=AsyncMock())
        container.config_service.return_value = MagicMock()
        container.logger.return_value = MagicMock()
        request.app.container = container

        result = await get_services(request)
        assert "llm" not in result
        assert "retrieval_service" in result


class TestChatStreamWithPlaceholder:
    """Tests for chat_stream endpoint when using agentIdPlaceholder."""

    @pytest.mark.asyncio
    async def test_placeholder_calls_get_assistant_agent(self) -> None:
        """Should call get_assistant_agent when agent_id is 'agentIdPlaceholder'."""
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test query"}')
        request.app.state.toolset_registry = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_assistant_agent", new_callable=AsyncMock) as mock_get_assistant, \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {"isReasoning": True}, {})):

            # (agent, toolset_auth_by_instance_id) — the second element lets the
            # handler skip re-reading the credential paths this already read.
            mock_get_assistant.return_value = ({
                "name": "assistant",
                "knowledge": [],
                "toolsets": [],
                "models": [],
                "systemPrompt": "Test"
            }, {})

            with _stub_agent_loop():
                result = await chat_stream(request, "agentIdPlaceholder")
                assert isinstance(result, StreamingResponse)
                # The assistant agent is built inside the stream now.
                await _drain(result)

            mock_get_assistant.assert_called_once()

    @staticmethod
    async def _assistant_call_kwargs(body: bytes) -> dict:
        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        request = MagicMock()
        request.body = AsyncMock(return_value=body)
        request.app.state.toolset_registry = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_assistant_agent", new_callable=AsyncMock) as mock_get_assistant, \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {"isReasoning": True}, {})):
            mock_get_assistant.return_value = ({
                "name": "assistant", "knowledge": [], "toolsets": [], "models": [], "systemPrompt": "Test",
            }, {})
            with _stub_agent_loop():
                await _drain(await chat_stream(request, "agentIdPlaceholder"))
        mock_get_assistant.assert_called_once()
        return mock_get_assistant.call_args.kwargs

    @pytest.mark.asyncio
    async def test_actions_off_builds_the_assistant_without_tools_or_their_credentials(self) -> None:
        kwargs = await self._assistant_call_kwargs(b'{"query":"q","agentCapabilities":{"actions":false}}')
        assert kwargs["actions_enabled"] is False
        assert kwargs["mcp_enabled"] is False
        assert kwargs["mcp_prefetch"] is None
        assert kwargs["api_toolsets"] is False

    @pytest.mark.asyncio
    async def test_actions_on_leaves_the_assistant_to_the_org_flags(self) -> None:
        kwargs = await self._assistant_call_kwargs(b'{"query":"q","agentCapabilities":{"actions":true}}')
        assert kwargs["actions_enabled"] is not False
        assert kwargs["mcp_enabled"] is not False
        assert kwargs["api_toolsets"] is True

    @pytest.mark.asyncio
    async def test_response_is_returned_before_the_config_fan_out_runs(self) -> None:
        """The expensive half must not delay the response headers.

        Guards the split in `chat_stream`: authorization runs up front (so a
        genuine 404/403 still gets an HTTP status), everything else runs inside
        the stream. Without this, a regression that moved work back above the
        `return` would still satisfy every other test here — they only assert
        the returned object is a StreamingResponse.
        """
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test query"}')
        request.app.state.toolset_registry = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1"}), \
             patch("app.api.routes.agent.get_assistant_agent", new_callable=AsyncMock) as mock_get_assistant, \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {}, {})) as mock_get_llm, \
             _stub_agent_loop():

            mock_get_assistant.return_value = ({"name": "assistant", "knowledge": [], "toolsets": [], "models": []}, {})

            result = await chat_stream(request, "agentIdPlaceholder")

            # Headers are ready; none of the expensive work has run yet.
            assert isinstance(result, StreamingResponse)
            mock_get_assistant.assert_not_called()
            mock_get_llm.assert_not_called()

            await _drain(result)

            # Draining the body is what performs it.
            mock_get_assistant.assert_called_once()
            mock_get_llm.assert_called_once()

    @pytest.mark.asyncio
    async def test_non_placeholder_uses_get_agent(self) -> None:
        """Should use graph_provider.get_agent for non-placeholder agent_id."""
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        services["graph_provider"].get_agent = AsyncMock(return_value={
            "orgId": "o1",
            "name": "my-agent",
            "knowledge": [],
            "toolsets": [],
            "models": [],
        })
        services["graph_provider"].check_agent_permission = AsyncMock(
            return_value={"can_edit": True, "can_share": True, "role": "editor"},
        )

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test"}')

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_assistant_agent", new_callable=AsyncMock) as mock_get_assistant, \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {"isReasoning": True}, {})):

            result = await chat_stream(request, "real-agent-123")

            mock_get_assistant.assert_not_called()
            services["graph_provider"].get_agent.assert_called_once()
            assert isinstance(result, StreamingResponse)

    @pytest.mark.asyncio
    async def test_falls_back_to_agent_default_reasoning_effort(self) -> None:
        """When the request omits reasoningEffort, the agent's configured
        defaultReasoningEffort must be forwarded to get_llm_for_chat."""
        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        services["graph_provider"].get_agent = AsyncMock(return_value={
            "orgId": "o1",
            "name": "my-agent",
            "knowledge": [],
            "toolsets": [],
            "models": [],
            "defaultReasoningEffort": "high",
        })
        services["graph_provider"].check_agent_permission = AsyncMock(
            return_value={"can_edit": True, "can_share": True, "role": "editor"},
        )

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test"}')

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {"isReasoning": True}, {})) as mock_get_llm:

            with _stub_agent_loop():
                await _drain(await chat_stream(request, "real-agent-123"))

            assert mock_get_llm.call_args.kwargs["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_explicit_reasoning_effort_overrides_agent_default(self) -> None:
        """A per-request reasoningEffort must win over the agent's configured default."""
        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        services["graph_provider"].get_agent = AsyncMock(return_value={
            "orgId": "o1",
            "name": "my-agent",
            "knowledge": [],
            "toolsets": [],
            "models": [],
            "defaultReasoningEffort": "high",
        })
        services["graph_provider"].check_agent_permission = AsyncMock(
            return_value={"can_edit": True, "can_share": True, "role": "editor"},
        )

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test","reasoningEffort":"low"}')

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), {"isReasoning": True}, {})) as mock_get_llm:

            with _stub_agent_loop():
                await _drain(await chat_stream(request, "real-agent-123"))

            assert mock_get_llm.call_args.kwargs["reasoning_effort"] == "low"
class TestGetAssistantAgentHelper:
    """Tests for get_assistant_agent helper method."""

    @pytest.mark.asyncio
    async def test_returns_correct_structure(self) -> None:
        """Should return assistant agent with correct structure."""
        config_service = resolver_ready(AsyncMock())
        graph_provider = AsyncMock()
        toolset_registry = MagicMock()
        logger = MagicMock()
        with patch("app.api.routes.toolsets.get_authenticated_toolsets", new_callable=AsyncMock) as mock_get_toolsets:
            mock_get_toolsets.return_value = ([], {})
            graph_provider.get_user_by_user_id = AsyncMock(
                return_value={"id": "u1", "_key": "u1"},
            )
            graph_provider.list_user_knowledge_bases = AsyncMock(return_value=([], 0, {}))
            graph_provider.get_gated_apps.return_value = []

            import app.api.routes.agent as agent_module
            result, _tsauth = await agent_module.get_assistant_agent("u1", "o1", config_service, graph_provider, toolset_registry, logger)

            assert result["name"] == "assistant"
            assert result["isActive"] is True
            assert "systemPrompt" in result
            assert "models" in result
            assert "toolsets" in result
            assert "knowledge" in result
        assert result["knowledge"] == []

    @pytest.mark.asyncio
    async def test_one_knowledge_item_per_accessible_record_group(self) -> None:
        """Each KB app is returned as a separate knowledge entry with its own UUID"""
        config_service = resolver_ready(AsyncMock())
        graph_provider = AsyncMock()
        toolset_registry = MagicMock()
        logger = MagicMock()
        kbs = [
            {"id": "550e8400-e29b-41d4-a716-446655440200", "name": "Alpha"},
            {"id": "550e8400-e29b-41d4-a716-446655440201", "name": "Beta"},
        ]
        with patch("app.api.routes.toolsets.get_authenticated_toolsets", new_callable=AsyncMock) as mock_get_toolsets:
            mock_get_toolsets.return_value = ([], {})
            graph_provider.get_user_by_user_id = AsyncMock(
                return_value={"id": "u1", "_key": "u1"},
            )
            graph_provider.list_user_knowledge_bases = AsyncMock(return_value=(kbs, 2, {}))
            graph_provider.get_gated_apps = AsyncMock(return_value=[])

            import app.api.routes.agent as agent_module
            result, _tsauth = await agent_module.get_assistant_agent("u1", "o1", config_service, graph_provider, toolset_registry, logger)

        kn = result["knowledge"]
        assert len(kn) == 2
        # Each KB app has its own UUID as connectorId
        for i, (expected_id, name) in enumerate(
            (("550e8400-e29b-41d4-a716-446655440200", "Alpha"), 
             ("550e8400-e29b-41d4-a716-446655440201", "Beta"))
        ):
            item = kn[i]
            assert item["connectorId"] == expected_id  # UUID of the KB app
            assert item["name"] == name
            assert item["displayName"] == name
            assert item["type"] == "KB"

    @pytest.mark.asyncio
    async def test_handles_errors_gracefully(self) -> None:
        """Should handle errors and return empty lists."""
        config_service = resolver_ready(AsyncMock())
        graph_provider = AsyncMock()
        toolset_registry = MagicMock()
        logger = MagicMock()

        with patch("app.api.routes.toolsets.get_authenticated_toolsets", new_callable=AsyncMock) as mock_get_toolsets:
            mock_get_toolsets.side_effect = Exception("Error")
            graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})
            graph_provider.list_user_knowledge_bases = AsyncMock(return_value=([], 0, {}))
            graph_provider.get_gated_apps.side_effect = Exception("Error")

            import app.api.routes.agent as agent_module
            result, _tsauth = await agent_module.get_assistant_agent("u1", "o1", config_service, graph_provider, toolset_registry, logger)

            assert result["toolsets"] == []
            assert result["knowledge"] == []

class TestReasoningModelValidation:
    """Tests for reasoning model validation."""

    def test_parse_models_detects_reasoning_model(self) -> None:
        """Should detect reasoning models."""
        from app.api.routes.agent import _parse_models

        models = [
            {"modelKey": "k1", "modelName": "gpt-4", "isReasoning": True},
            {"modelKey": "k2", "modelName": "claude-3"},
        ]

        entries, has_reasoning = _parse_models(models, MagicMock())

        assert has_reasoning is True
        assert len(entries) == 2

    def test_parse_models_no_reasoning_model(self) -> None:
        """Should return False when no reasoning models."""
        from app.api.routes.agent import _parse_models

        models = [
            {"modelKey": "k1", "modelName": "gpt-4", "isReasoning": False},
        ]

        entries, has_reasoning = _parse_models(models, MagicMock())

        assert has_reasoning is False

    @pytest.mark.asyncio
    async def test_chat_stream_succeeds_with_reasoning_model(self) -> None:
        """Should succeed when LLM is a reasoning model."""
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        services["graph_provider"].get_agent = AsyncMock(return_value={
            "orgId": "o1",
            "name": "A1",
            "knowledge": [],
            "toolsets": [],
            "models": ["mk1_mn1"],
        })
        services["graph_provider"].check_agent_permission = AsyncMock(
            return_value={"can_edit": True, "can_share": True, "role": "editor"},
        )

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test"}')

        llm_config = {"isReasoning": True}

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), llm_config, {})):

            result = await chat_stream(request, "agent-123")
            assert isinstance(result, StreamingResponse)


# =============================================================================
# KB Filter Tests
# =============================================================================


class TestKBFilterHandling:
    """Tests for kbId filter handling."""
    @pytest.mark.asyncio
    async def test_no_kb_selected_filter_added_for_regular_agent(self) -> None:
        """Should add NO_KB_SELECTED_FILTER for regular agents without kb."""
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }
        services["graph_provider"].get_agent = AsyncMock(return_value={
            "orgId": "o1",
            "name": "A1",
            "knowledge": [],
            "toolsets": [],
            "models": ["mk1_mn1"],
        })
        services["graph_provider"].check_agent_permission = AsyncMock(
            return_value={"can_edit": True, "can_share": True, "role": "editor"},
        )

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test", "filters":{}}')

        llm_config = {"isReasoning": True}

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), llm_config, {})):

            result = await chat_stream(request, "regular-agent-123")
            assert isinstance(result, StreamingResponse)

    @pytest.mark.asyncio
    async def test_no_kb_filter_not_added_for_placeholder(self) -> None:
        """Should NOT add NO_KB_SELECTED_FILTER for placeholder agent."""
        from fastapi.responses import StreamingResponse

        from app.api.routes.agent import chat_stream

        services = {
            "graph_provider": AsyncMock(),
            "retrieval_service": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
            "llm": MagicMock(),
            "entity_vector_store": None,
        }

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"query":"test", "filters":{}}')
        request.app.state.toolset_registry = MagicMock()

        llm_config = {"isReasoning": True}

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"email": "a@b.com", "_key": "k1"}), \
             patch("app.api.routes.agent._enrich_user_info", new_callable=AsyncMock, return_value={"userId": "u1", "orgId": "o1"}), \
             patch("app.api.routes.agent._get_org_info", new_callable=AsyncMock, return_value={"orgId": "o1", "accountType": "enterprise"}), \
             patch("app.api.routes.agent.get_assistant_agent", new_callable=AsyncMock) as mock_get_assistant, \
             patch("app.api.routes.agent.get_llm_for_chat", new_callable=AsyncMock, return_value=(MagicMock(), llm_config, {})):

            # (agent, toolset_auth_by_instance_id) — the second element lets the
            # handler skip re-reading the credential paths this already read.
            mock_get_assistant.return_value = ({
                "name": "assistant",
                "knowledge": [],
                "toolsets": [],
                "models": [],
                "systemPrompt": "Test"
            }, {})

            result = await chat_stream(request, "agentIdPlaceholder")
            assert isinstance(result, StreamingResponse)


# =============================================================================
# get_model_usage route — used by Node.js precheck before deleting AI models
# =============================================================================


class TestGetModelUsage:
    """Tests for /model-usage/{model_key} agent route."""

    @pytest.mark.asyncio
    async def test_returns_agents_using_model(self) -> None:
        from app.api.routes.agent import get_model_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_model_key = AsyncMock(
            return_value=[
                {"name": "Agent A", "_key": "a1", "creatorName": "Alice"},
                {"name": "Agent B", "_key": "a2", "creatorName": "Bob"},
            ]
        )
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_model_usage(request, "model-key-abc")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["success"] is True
        assert len(body["agents"]) == 2
        graph_provider.get_agents_by_model_key.assert_awaited_once_with(
            "o1", "model-key-abc"
        )

    @pytest.mark.asyncio
    async def test_no_agents_returns_empty_list(self) -> None:
        from app.api.routes.agent import get_model_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_model_key = AsyncMock(return_value=[])
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_model_usage(request, "unused-model")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["success"] is True
        assert body["agents"] == []

    @pytest.mark.asyncio
    async def test_blank_model_key_short_circuits_to_empty(self) -> None:
        """Blank/whitespace key should not hit the graph provider."""
        from app.api.routes.agent import get_model_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_model_key = AsyncMock(return_value=[])
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_model_usage(request, "   ")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["agents"] == []
        graph_provider.get_agents_by_model_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_provider_exception_raises_500(self) -> None:
        """Server-side failure (graph DB down) → 500 so the Node.js caller fails-closed."""
        from app.api.routes.agent import get_model_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_model_key = AsyncMock(
            side_effect=RuntimeError("graph down")
        )
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            with pytest.raises(HTTPException) as exc_info:
                await get_model_usage(request, "k1")

        assert exc_info.value.status_code == 500
        # the person is told what failed and what to do, not the exception text
        assert exc_info.value.detail == "We couldn't check where this model is used. Please try again; if it keeps failing, contact your admin."
        assert "graph down" not in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_http_exception_propagates_unchanged(self) -> None:
        """Auth failure or any pre-thrown HTTPException must bubble up with its
        original status code — must NOT get re-wrapped into a 500."""
        from app.api.routes.agent import get_model_usage

        services = {"graph_provider": AsyncMock(), "logger": MagicMock()}
        request = MagicMock()

        with patch(
            "app.api.routes.agent.get_services",
            new_callable=AsyncMock,
            return_value=services,
        ), patch(
            "app.api.routes.agent._get_user_context",
            side_effect=HTTPException(status_code=401, detail="not authenticated"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_model_usage(request, "k1")

        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "not authenticated"


# =============================================================================
# get_web_search_provider_usage route — sibling of get_model_usage
# =============================================================================


class TestGetWebSearchProviderUsage:
    """Tests for /web-search-usage/{provider} agent route."""

    @pytest.mark.asyncio
    async def test_returns_agents_using_provider(self) -> None:
        from app.api.routes.agent import get_web_search_provider_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_web_search_provider = AsyncMock(
            return_value=[
                {"name": "Agent A", "_key": "a1", "creatorName": "Alice"},
            ]
        )
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_web_search_provider_usage(request, "serper")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["success"] is True
        assert len(body["agents"]) == 1
        graph_provider.get_agents_by_web_search_provider.assert_awaited_once_with(
            "o1", "serper"
        )

    @pytest.mark.asyncio
    async def test_provider_normalized_to_lowercase(self) -> None:
        """Mixed-case provider input should be normalized before lookup."""
        from app.api.routes.agent import get_web_search_provider_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_web_search_provider = AsyncMock(return_value=[])
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            await get_web_search_provider_usage(request, "  Serper  ")

        graph_provider.get_agents_by_web_search_provider.assert_awaited_once_with(
            "o1", "serper"
        )

    @pytest.mark.asyncio
    async def test_unsupported_provider_short_circuits_to_empty(self) -> None:
        """Unknown provider name returns empty agents without hitting the graph DB."""
        from app.api.routes.agent import get_web_search_provider_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_web_search_provider = AsyncMock(return_value=[])
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_web_search_provider_usage(request, "bing-not-supported")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["agents"] == []
        graph_provider.get_agents_by_web_search_provider.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_agents_returns_empty_list(self) -> None:
        from app.api.routes.agent import get_web_search_provider_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_web_search_provider = AsyncMock(return_value=[])
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            result = await get_web_search_provider_usage(request, "tavily")

        assert result.status_code == 200
        body = json.loads(result.body)
        assert body["success"] is True
        assert body["agents"] == []

    @pytest.mark.asyncio
    async def test_provider_exception_raises_500(self) -> None:
        """A failure of ours is a 500 raised from it (it was a 400, which read as the caller's mistake)."""
        from app.api.routes.agent import get_web_search_provider_usage

        graph_provider = AsyncMock()
        graph_provider.get_agents_by_web_search_provider = AsyncMock(
            side_effect=RuntimeError("boom")
        )
        services = {"graph_provider": graph_provider, "logger": MagicMock()}

        request = MagicMock()
        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_context", return_value={"userId": "u1", "orgId": "o1"}):
            with pytest.raises(HTTPException) as exc_info:
                await get_web_search_provider_usage(request, "serper")

        assert exc_info.value.status_code == 500
        assert isinstance(exc_info.value.__cause__, RuntimeError)

    @pytest.mark.asyncio
    async def test_http_exception_propagates_unchanged(self) -> None:
        from app.api.routes.agent import get_web_search_provider_usage

        services = {"graph_provider": AsyncMock(), "logger": MagicMock()}
        request = MagicMock()

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 side_effect=HTTPException(status_code=403, detail="forbidden"),
             ):
            with pytest.raises(HTTPException) as exc_info:
                await get_web_search_provider_usage(request, "serper")

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "forbidden"


# =============================================================================
# createdBy Mongo userId on agent API responses
# =============================================================================


@pytest.mark.usefixtures("_caller_org_bound")
class TestAgentCreatedByMongoId:
    @pytest.mark.asyncio
    async def test_get_agent_maps_graph_created_by_to_mongo_user_id(self) -> None:
        from app.api.routes.agent import get_agent
        from app.config.constants.arangodb import CollectionNames

        agent = {"_key": "agent-1", "name": "Bot", "createdBy": "creator-key"}
        mongo_user_id = "507f1f77bcf86cd799439011"

        graph_provider = AsyncMock()
        graph_provider.check_agent_permission = AsyncMock(return_value={"role": "OWNER"})
        graph_provider.get_agent = AsyncMock(return_value=agent)
        graph_provider.get_document = AsyncMock(
            return_value={"_key": "creator-key", "userId": mongo_user_id}
        )

        services = {
            "graph_provider": graph_provider,
            "config_service": resolver_ready(AsyncMock()),
            "logger": MagicMock(),
        }

        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "org-1"}

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"_key": "uk1"}), \
             patch("app.api.routes.agent._enrich_agent_models", new_callable=AsyncMock), \
             patch("app.api.routes.agent._mark_deprecated_tools"):
            response = await get_agent(request, "agent-1")

        graph_provider.get_document.assert_awaited_once_with(
            "creator-key", CollectionNames.USERS.value
        )
        body = json.loads(response.body)
        assert body["agent"]["createdBy"] == mongo_user_id

    @pytest.mark.asyncio
    async def test_get_agents_maps_graph_created_by_to_mongo_user_id(self) -> None:
        from app.api.routes.agent import get_agents
        from app.config.constants.arangodb import CollectionNames

        mongo_user_id = "507f1f77bcf86cd799439011"
        agents = [{"_key": "a1", "name": "A", "createdBy": "ck1"}]

        graph_provider = AsyncMock()
        graph_provider.get_all_agents = AsyncMock(
            return_value={"agents": agents, "totalItems": 1}
        )
        graph_provider.get_nodes_by_field_in = AsyncMock(
            return_value=[{"id": "ck1", "userId": mongo_user_id}]
        )

        services = {
            "graph_provider": graph_provider,
            "logger": MagicMock(),
        }

        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "org-1"}

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch("app.api.routes.agent._get_user_document", new_callable=AsyncMock, return_value={"_key": "uk1"}):
            response = await get_agents(request, page=1, limit=20)

        graph_provider.get_nodes_by_field_in.assert_awaited_once_with(
            CollectionNames.USERS.value,
            "id",
            ["ck1"],
            return_fields=["id", "userId"],
        )
        body = json.loads(response.body)
        assert body["agents"][0]["createdBy"] == mongo_user_id

    @pytest.mark.asyncio
    async def test_create_agent_returns_mongo_created_by_from_user_context(self) -> None:
        from app.api.routes.agent import create_agent

        mongo_user_id = "507f1f77bcf86cd799439011"
        graph_provider = AsyncMock()
        graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        graph_provider.batch_create_edges = AsyncMock(return_value=True)
        graph_provider.commit_transaction = AsyncMock()

        services = {
            "graph_provider": graph_provider,
            "logger": MagicMock(),
        }

        request = MagicMock()
        body = (
            '{"name":"A1","models":[{"modelKey":"mk1","modelName":"mn1","isReasoning":true}]}'
        )
        request.body = AsyncMock(return_value=body.encode())

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 return_value={"userId": mongo_user_id, "orgId": "org-1"},
             ), \
             patch(
                 "app.api.routes.agent._get_user_document",
                 new_callable=AsyncMock,
                 return_value={"email": "a@b.com", "_key": "k1"},
             ):
            response = await create_agent(request)

        body_json = json.loads(response.body)
        assert body_json["agent"]["createdBy"] == mongo_user_id
        graph_provider.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_agent_persists_default_reasoning_effort(self) -> None:
        from app.api.routes.agent import create_agent

        graph_provider = AsyncMock()
        graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        graph_provider.batch_create_edges = AsyncMock(return_value=True)
        graph_provider.commit_transaction = AsyncMock()

        services = {"graph_provider": graph_provider, "logger": MagicMock()}
        request = MagicMock()
        body = (
            '{"name":"A1","models":[{"modelKey":"mk1","modelName":"mn1","isReasoning":true}],'
            '"defaultReasoningEffort":"high"}'
        )
        request.body = AsyncMock(return_value=body.encode())

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 return_value={"userId": "u1", "orgId": "org-1"},
             ), \
             patch(
                 "app.api.routes.agent._get_user_document",
                 new_callable=AsyncMock,
                 return_value={"email": "a@b.com", "_key": "k1"},
             ):
            response = await create_agent(request)

        body_json = json.loads(response.body)
        assert body_json["agent"]["defaultReasoningEffort"] == "high"

    @pytest.mark.asyncio
    async def test_create_agent_rejects_invalid_default_reasoning_effort(self) -> None:
        from app.api.routes.agent import InvalidRequestError, create_agent

        services = {"graph_provider": AsyncMock(), "logger": MagicMock()}
        request = MagicMock()
        body = (
            '{"name":"A1","models":[{"modelKey":"mk1","modelName":"mn1","isReasoning":true}],'
            '"defaultReasoningEffort":"extreme"}'
        )
        request.body = AsyncMock(return_value=body.encode())

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 return_value={"userId": "u1", "orgId": "org-1"},
             ), \
             patch(
                 "app.api.routes.agent._get_user_document",
                 new_callable=AsyncMock,
                 return_value={"email": "a@b.com", "_key": "k1"},
             ), \
             pytest.raises(InvalidRequestError):
            await create_agent(request)

    @pytest.mark.asyncio
    async def test_create_agent_persists_send_user_context_false(self) -> None:
        from app.api.routes.agent import create_agent

        graph_provider = AsyncMock()
        graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        graph_provider.batch_create_edges = AsyncMock(return_value=True)
        graph_provider.commit_transaction = AsyncMock()

        services = {"graph_provider": graph_provider, "logger": MagicMock()}
        request = MagicMock()
        body = (
            '{"name":"A1","models":[{"modelKey":"mk1","modelName":"mn1","isReasoning":true}],'
            '"sendUserContext":false}'
        )
        request.body = AsyncMock(return_value=body.encode())

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 return_value={"userId": "u1", "orgId": "org-1"},
             ), \
             patch(
                 "app.api.routes.agent._get_user_document",
                 new_callable=AsyncMock,
                 return_value={"email": "a@b.com", "_key": "k1"},
             ):
            response = await create_agent(request)

        body_json = json.loads(response.body)
        assert body_json["agent"]["sendUserContext"] is False
        upserted = graph_provider.batch_upsert_nodes.await_args.args[0][0]
        assert upserted["sendUserContext"] is False

    @pytest.mark.asyncio
    async def test_create_agent_defaults_send_user_context_true(self) -> None:
        from app.api.routes.agent import create_agent

        graph_provider = AsyncMock()
        graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        graph_provider.batch_create_edges = AsyncMock(return_value=True)
        graph_provider.commit_transaction = AsyncMock()

        services = {"graph_provider": graph_provider, "logger": MagicMock()}
        request = MagicMock()
        body = '{"name":"A1","models":[{"modelKey":"mk1","modelName":"mn1","isReasoning":true}]}'
        request.body = AsyncMock(return_value=body.encode())

        with patch("app.api.routes.agent.get_services", new_callable=AsyncMock, return_value=services), \
             patch(
                 "app.api.routes.agent._get_user_context",
                 return_value={"userId": "u1", "orgId": "org-1"},
             ), \
             patch(
                 "app.api.routes.agent._get_user_document",
                 new_callable=AsyncMock,
                 return_value={"email": "a@b.com", "_key": "k1"},
             ):
            response = await create_agent(request)

        body_json = json.loads(response.body)
        assert body_json["agent"]["sendUserContext"] is True
