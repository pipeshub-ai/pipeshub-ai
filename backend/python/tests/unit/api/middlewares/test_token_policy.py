"""Unit tests for app.api.middlewares.token_policy."""

import pytest

from app.api.middlewares.token_policy import (
    ACCEPTED_SERVICE_SCOPES,
    AuthTokenType,
    has_service_scope,
    is_service_token,
    scope_value,
    token_scopes,
)
from app.config.constants.service import TokenScopes


def _service_user(**claims):
    return {"token_type": AuthTokenType.SCOPED.value, **claims}


class TestAcceptedServiceScopes:
    def test_allowlist_is_exactly_the_internal_service_flows(self):
        # Widening this set lets another token class authenticate against the
        # Python services, so any change must be deliberate.
        assert ACCEPTED_SERVICE_SCOPES == frozenset(
            {
                "connector:signedUrl",
                "record:content",
                "conversation:create",
                "conversation:permissions",
                # Node's erasure job (E7): a deleted conversation's artifacts.
                "conversation:erase",
                # Node asks for the custom source grants of a removed or changed account to be closed.
                "push_door:close",
                # "Continue privately" (SS3): artifact copies into the forker's conversation.
                "conversation:fork",
                # Node's agent-erasure sweeper (H5): whether an agent's delete committed.
                "agent:erase",
                # Node's usage report and budget notices (WP-51): one org's agent names.
                "agent:names",
                # Node's control plane (CPD-7): one org's legacy capability facts.
                "capabilities:read",
                # Node's control plane (CPD-11): a user's teams and roles.
                "directory:read",
                # Node's citation checks (MEM-V2-CIT-3b): one org's citations against their sources.
                "citation:verify",
                "fetch:config",
                "document:parse",
                "document:classify",
                "entity:user:write",
                # Node user and org deletion (C-14): the principal's personal toolset and MCP instances.
                "principal:erase",
                # Node's projects: grants on a project's files.
                "project-files:grant",
                "entity:user:ensure",
                "project-files:level",
                # Node's memory reconciliation (memory v2 CHAT-3): the org's chat-record nodes.
                "memory:graph",
            }
        )

    @pytest.mark.parametrize(
        "user_held_or_node_only_scope",
        [
            TokenScopes.TOKEN_REFRESH,
            TokenScopes.PASSWORD_RESET,
            TokenScopes.SEND_MAIL,
            TokenScopes.STORAGE_TOKEN,
            TokenScopes.USER_LOOKUP,
            TokenScopes.CALLER_ROLE,
            TokenScopes.CAPABILITIES_SYNC,
            TokenScopes.CONVERSATION_ATTACHMENT_REFS,
            TokenScopes.CONVERSATION_FILE_READERS,
            TokenScopes.CONVERSATION_PURGE,
            TokenScopes.PROJECT_PURGE,
        ],
    )
    def test_node_only_scopes_are_not_accepted(self, user_held_or_node_only_scope):
        assert user_held_or_node_only_scope.value not in ACCEPTED_SERVICE_SCOPES


class TestTokenScopes:
    def test_reads_scopes_list(self):
        assert token_scopes({"scopes": ["a", "b"]}) == frozenset({"a", "b"})

    def test_missing_claim_is_empty(self):
        assert token_scopes({}) == frozenset()

    def test_string_claim_is_not_split(self):
        assert token_scopes({"scopes": "fetch:config record:content"}) == frozenset()

    def test_non_string_members_are_dropped(self):
        assert token_scopes({"scopes": ["fetch:config", 1, None, {"x": 1}]}) == frozenset(
            {"fetch:config"}
        )

    def test_oauth_scope_claims_are_ignored(self):
        claims = {"scope": "fetch:config", "oauthScopes": ["record:content"]}
        assert token_scopes(claims) == frozenset()


class TestScopeValue:
    def test_enum_member(self):
        assert scope_value(TokenScopes.FETCH_CONFIG) == "fetch:config"

    def test_plain_string(self):
        assert scope_value("fetch:config") == "fetch:config"


class TestIsServiceToken:
    def test_scoped_token(self):
        assert is_service_token(_service_user()) is True

    def test_regular_token(self):
        assert is_service_token({"token_type": AuthTokenType.REGULAR.value}) is False

    def test_missing_token_type(self):
        assert is_service_token({}) is False

    def test_none(self):
        assert is_service_token(None) is False


class TestHasServiceScope:
    def test_matching_enum_scope(self):
        user = _service_user(scopes=["record:content"])
        assert has_service_scope(user, TokenScopes.RECORD_CONTENT) is True

    def test_matching_string_scope(self):
        user = _service_user(scopes=["record:content"])
        assert has_service_scope(user, "record:content") is True

    def test_any_of_several(self):
        user = _service_user(scopes=["fetch:config"])
        assert has_service_scope(
            user, TokenScopes.RECORD_CONTENT, TokenScopes.FETCH_CONFIG
        ) is True

    def test_non_matching_scope(self):
        user = _service_user(scopes=["fetch:config"])
        assert has_service_scope(user, TokenScopes.RECORD_CONTENT) is False

    def test_no_scopes_requested(self):
        assert has_service_scope(_service_user(scopes=["fetch:config"])) is False

    def test_regular_token_with_scopes_claim_is_not_a_service(self):
        user = {"token_type": AuthTokenType.REGULAR.value, "scopes": ["record:content"]}
        assert has_service_scope(user, TokenScopes.RECORD_CONTENT) is False

    def test_oauth_scopes_never_grant_service_scope(self):
        user = _service_user(oauthScopes=["connector:signedUrl"])
        assert has_service_scope(user, TokenScopes.CONNECTOR_SIGNED_URL) is False

    def test_none_user(self):
        assert has_service_scope(None, TokenScopes.RECORD_CONTENT) is False


class TestEditionServiceScopes:
    def test_the_built_in_scopes_are_always_accepted(self) -> None:
        from app.api.middlewares.token_policy import accepted_service_scopes

        assert ACCEPTED_SERVICE_SCOPES <= accepted_service_scopes()

    def test_default_hooks_add_no_scope(self, monkeypatch) -> None:
        from app.api.middlewares.token_policy import accepted_service_scopes
        from app.modules.agents import chat_extension

        monkeypatch.setattr(chat_extension, "get_chat_extension", chat_extension.default_chat_extension)
        assert accepted_service_scopes() == ACCEPTED_SERVICE_SCOPES

    def test_a_loaded_plug_in_adds_the_scopes_of_its_own_routes(self, monkeypatch) -> None:
        from app import plugins
        from app.api.middlewares.token_policy import (
            PLUGIN_SERVICE_SCOPES,
            accepted_service_scopes,
        )

        provided = {PLUGIN_SERVICE_SCOPES: frozenset({"a-plugin:scope"})}
        monkeypatch.setattr(plugins, "get_capability", provided.get)
        assert accepted_service_scopes() >= ACCEPTED_SERVICE_SCOPES | {"a-plugin:scope"}
