"""`KnowledgeGraphPolicy`: the knowledge-graph mode a request runs with, decided
once from the Labs flags before tools load.

`KNOWLEDGE_GRAPH_TOOLS` (default on) and `KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES`
(default on) pick `off`, `taxonomy` or `full`; the named-entity flag and the
`ENTITY_SEARCH_TOOL` switch decide the rest. One settings read decides it all.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.agents.agent_loop.knowledge_graph_policy import (
    ENTITY_SEARCH_TOOL_ENV_VAR,
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
    decide_knowledge_graph_policy,
    entity_tools_granted,
    knowledge_graph_policy_in,
)
from app.core import org_context
from app.services.featureflag import platform_settings
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.log_capture import assert_not_logged

_TAXONOMY = {"department", "category", "subcategory", "topic", "language"}


class _Store:
    """A graph store that answers the record query, or (``serves=False``) refuses it."""

    def __init__(self, *, serves: bool = True) -> None:
        self._serves = serves
        self.asked: list[str] = []

    def serves(self, method: str) -> bool:
        self.asked.append(method)
        return self._serves


class _Settings:
    """A `ConfigurationService` holding the Labs settings blob."""

    def __init__(self, flags: dict[str, bool] | None = None, *, fail: bool = False) -> None:
        self.flags = dict(flags or {})
        self.fail = fail
        self.reads = 0

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, **_: Any) -> Any:  # noqa: ANN401
        assert key == PLATFORM_SETTINGS_KEY
        self.reads += 1
        if self.fail:
            raise RuntimeError("store unreachable")
        return {"featureFlags": dict(self.flags)}


def _flags(tools: bool | None, people: bool | None, ner: bool | None = None) -> dict[str, bool]:
    named = (
        (CONFIG.KNOWLEDGE_GRAPH_TOOLS, tools),
        (CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES, people),
        (CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION, ner),
    )
    return {key: value for key, value in named if value is not None}


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENTITY_SEARCH_TOOL_ENV_VAR, raising=False)
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)


class TestTheFlagKeys:
    def test_the_flags_have_these_exact_keys(self) -> None:
        assert CONFIG.KNOWLEDGE_GRAPH_TOOLS == "KNOWLEDGE_GRAPH_TOOLS"
        assert CONFIG.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES == "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES"


class TestDecision:
    @pytest.mark.parametrize(("tools", "people", "mode"), [
        (None, None, KnowledgeGraphMode.FULL),
        (True, None, KnowledgeGraphMode.FULL),
        (True, False, KnowledgeGraphMode.TAXONOMY),
        (True, True, KnowledgeGraphMode.FULL),
        (None, True, KnowledgeGraphMode.FULL),
        (False, None, KnowledgeGraphMode.OFF),
        (False, True, KnowledgeGraphMode.OFF),
    ])
    async def test_the_two_flags_pick_the_mode(
        self, tools: bool | None, people: bool | None, mode: KnowledgeGraphMode,
    ) -> None:
        state: dict[str, Any] = {"config_service": _Settings(_flags(tools, people))}
        policy = await decide_knowledge_graph_policy(state)
        assert policy.mode is mode
        assert state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY] is policy

    @pytest.mark.parametrize(("tools", "people", "named"), [
        (True, True, True), (True, False, False), (False, True, False),
    ])
    async def test_named_entities_come_only_with_the_full_mode(
        self, tools: bool, people: bool, named: bool,
    ) -> None:
        """Extracted organisations and people are companies and colleagues by
        another route, so the taxonomy mode goes without them too."""
        state: dict[str, Any] = {"config_service": _Settings(_flags(tools, people, ner=True))}
        assert (await decide_knowledge_graph_policy(state)).named_entities is named

    async def test_high_accuracy_mode_turns_named_entities_on_in_the_full_mode(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("HIGH_ACCURACY_MODE", "true")
        state: dict[str, Any] = {"config_service": _Settings(_flags(True, True))}
        assert (await decide_knowledge_graph_policy(state)).named_entities is True

    @pytest.mark.parametrize(("switch", "store", "ner", "offered"), [
        ("true", True, True, True),
        (None, True, True, False),
        ("true", False, True, False),
        ("true", True, False, False),
    ])
    async def test_search_by_entities_needs_the_switch_the_store_and_named_entities(
        self, monkeypatch: pytest.MonkeyPatch, switch: str | None, store: bool, ner: bool, offered: bool,
    ) -> None:
        if switch:
            monkeypatch.setenv(ENTITY_SEARCH_TOOL_ENV_VAR, switch)
        state: dict[str, Any] = {"config_service": _Settings(_flags(True, True, ner=ner))}
        if store:
            state["entity_vector_store"] = object()
        assert (await decide_knowledge_graph_policy(state)).search_by_entities is offered

    async def test_one_settings_read_decides_every_flag(self) -> None:
        settings = _Settings(_flags(True, True, ner=True))
        await decide_knowledge_graph_policy({"config_service": settings})
        assert settings.reads == 1

    async def test_a_second_call_keeps_the_first_decision_without_reading_again(self) -> None:
        settings = _Settings(_flags(True, True))
        state: dict[str, Any] = {"config_service": settings}
        first = await decide_knowledge_graph_policy(state)
        settings.flags = _flags(False, False)
        assert await decide_knowledge_graph_policy(state) is first
        assert settings.reads == 1

    async def test_an_unreadable_store_with_no_earlier_read_turns_the_tools_off(self) -> None:
        # Rule (knowledge_graph_flags): a failed read never widens exposure, and an org never read has all three off.
        state: dict[str, Any] = {"config_service": _Settings(fail=True), "org_id": "org-new"}
        policy = await decide_knowledge_graph_policy(state)
        assert policy.mode is KnowledgeGraphMode.OFF
        assert policy.named_entities is False and policy.record_query is False

    async def test_an_unreadable_store_keeps_what_the_org_last_read(self) -> None:
        # The org turned the tools off: the outage must not bring them back; and an org that had them on keeps them.
        for saved, mode in ((_flags(False, True), KnowledgeGraphMode.OFF), (_flags(True, False), KnowledgeGraphMode.TAXONOMY)):
            platform_settings.reset_last_read_knowledge_graph_flags()
            with org_context.for_org("org-1", job="test"):
                await decide_knowledge_graph_policy({"config_service": _Settings(saved)})
                down: dict[str, Any] = {"config_service": _Settings(fail=True)}
                assert (await decide_knowledge_graph_policy(down)).mode is mode

    async def test_a_payload_org_id_never_picks_the_last_read(self) -> None:
        # Only the bound org may answer a failed read: a payload naming another org gets the closed policy.
        platform_settings.reset_last_read_knowledge_graph_flags()
        with org_context.for_org("org-1", job="test"):
            await decide_knowledge_graph_policy({"config_service": _Settings(_flags(True, True))})
        down: dict[str, Any] = {"config_service": _Settings(fail=True), "org_id": "org-1"}
        assert (await decide_knowledge_graph_policy(down)).mode is KnowledgeGraphMode.OFF

    async def test_no_config_service_turns_the_tools_off_rather_than_answering_the_release_defaults(self) -> None:
        policy = await decide_knowledge_graph_policy({"org_id": "org-1"})
        assert policy.mode is KnowledgeGraphMode.OFF

    async def test_it_is_logged_once_with_the_conversation_and_no_content(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        state: dict[str, Any] = {
            "config_service": _Settings(_flags(True, True)),
            "conversation_id": "conv-7", "query": "who owns the Contoso renewal",
        }
        with org_context.for_org("org-9", job="test"), \
                caplog.at_level(logging.INFO, logger="app.agents.agent_loop.knowledge_graph_policy"):
            await decide_knowledge_graph_policy(state)
            await decide_knowledge_graph_policy(state)
        lines = [r.getMessage() for r in caplog.records if "knowledge graph policy" in r.getMessage()]
        assert len(lines) == 1
        assert "mode=full" in lines[0] and "conversation_id=conv-7" in lines[0] and "org_id=org-9" in lines[0]
        assert "Contoso" not in lines[0]


class TestEntityTypes:
    def test_off_allows_no_entity_type(self) -> None:
        policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.OFF)
        assert policy.entity_types == frozenset()
        assert policy.entity_tools is False

    def test_taxonomy_is_the_graph_before_people_and_companies(self) -> None:
        policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY)
        assert policy.entity_types == frozenset({*_TAXONOMY, "record", "record_group"})
        assert not policy.allows("person") and not policy.allows("organization")
        assert not policy.allows("named_entity")
        assert policy.people_and_companies is False

    @pytest.mark.parametrize("named", [True, False])
    def test_full_adds_people_companies_and_named_entities_when_extracted(self, named: bool) -> None:
        policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, named_entities=named)
        expected = {*_TAXONOMY, "record", "record_group", "person", "organization"}
        assert policy.entity_types == frozenset(expected | ({"named_entity"} if named else set()))
        assert policy.people_and_companies is True

    def test_it_is_immutable(self) -> None:
        policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL)
        with pytest.raises(AttributeError):
            policy.mode = KnowledgeGraphMode.OFF  # type: ignore[misc]


class TestReadingItBack:
    def test_a_request_that_never_decided_gets_the_closed_policy_never_the_defaults(self) -> None:
        # The suite's conftest swaps the closed policy for the defaults; a private copy of the module has the real one.
        from app.agents.agent_loop import knowledge_graph_policy as module
        from tests.support.fresh_module import fresh_copy

        real = fresh_copy(module)
        for state in ({}, None, {"unrelated": 1}, {KNOWLEDGE_GRAPH_POLICY_STATE_KEY: "full"}):
            policy = real.knowledge_graph_policy_in(state)
            assert policy.mode.value == "off" and not policy.record_query and not policy.named_entities
            assert not policy.entity_tools and not policy.people_and_companies and not policy.allows("topic")
        assert real.entity_tools_granted({"entity_vector_store": object()}) is False

    def test_a_decided_policy_is_read_back_as_decided(self) -> None:
        decided = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.TAXONOMY)
        assert knowledge_graph_policy_in({KNOWLEDGE_GRAPH_POLICY_STATE_KEY: decided}) is decided

    def test_every_graph_store_offers_record_query(self) -> None:
        from app.agents.agent_loop.knowledge_graph_policy import _serves_record_query
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        for provider in (Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider):
            assert _serves_record_query(provider.__new__(provider)) is True, provider.__name__

    def test_a_graph_store_without_serves_does_not_offer_record_query(self) -> None:
        from app.agents.agent_loop.knowledge_graph_policy import _serves_record_query

        class _NoServes:
            pass

        class _NotCallable:
            serves = True

        assert _serves_record_query(None) is False
        assert _serves_record_query(_NoServes()) is False
        assert _serves_record_query(_NotCallable()) is False

    @pytest.mark.parametrize(("mode", "store", "granted"), [
        (KnowledgeGraphMode.FULL, True, True),
        (KnowledgeGraphMode.TAXONOMY, True, True),
        (KnowledgeGraphMode.OFF, True, False),
        (KnowledgeGraphMode.FULL, False, False),
    ])
    def test_entity_tools_need_the_store_and_a_mode_that_has_them(
        self, mode: KnowledgeGraphMode, store: bool, granted: bool,
    ) -> None:
        state: dict[str, Any] = {KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=mode)}
        if store:
            state["entity_vector_store"] = object()
        assert entity_tools_granted(state) is granted


class TestRecordQuery:
    """`KNOWLEDGE_GRAPH_RECORD_QUERY` (default on) swaps `find_records_by_entity`
    for `find_records`, the exact filter and count tool (`docs/record-query.md`)."""

    def test_the_flag_has_this_exact_key(self) -> None:
        assert CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY == "KNOWLEDGE_GRAPH_RECORD_QUERY"

    @pytest.mark.parametrize(("tools", "people", "query", "on", "mode"), [
        (True, True, None, True, "full+query"),
        (True, True, True, True, "full+query"),
        (True, True, False, False, "full"),
        (True, False, True, True, "taxonomy+query"),
        (True, None, True, True, "full+query"),
        (False, True, True, False, "off"),
        (False, True, None, False, "off"),
    ])
    async def test_it_is_on_by_default_and_needs_the_entity_tools(
        self, tools: bool | None, people: bool | None, query: bool | None, on: bool, mode: str,
    ) -> None:
        flags = _flags(tools, people)
        if query is not None:
            flags[CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY] = query
        policy = await decide_knowledge_graph_policy({"config_service": _Settings(flags), "graph_provider": _Store()})
        assert (policy.record_query, policy.label) == (on, mode)

    @pytest.mark.parametrize("graph", [_Store(serves=False), None])
    async def test_it_stays_off_where_the_store_cannot_answer_it(self, graph: Any) -> None:  # noqa: ANN401
        flags = {**_flags(True, True), CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY: True}
        policy = await decide_knowledge_graph_policy({"config_service": _Settings(flags), "graph_provider": graph})
        assert (policy.record_query, policy.label) == (False, "full")
        if graph is not None:
            assert graph.asked == ["get_record_query_candidates"]


class _Apps:
    """A graph store listing the org's apps, counting the reads."""

    def __init__(self, apps: list[dict[str, Any]] | None = None, *, fail: bool = False) -> None:
        self.apps = apps or []
        self.fail = fail
        self.reads = 0

    def serves(self, method: str) -> bool:
        return True

    async def get_org_apps(self, org_id: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        self.reads += 1
        if self.fail:
            raise RuntimeError("store unreachable")
        return self.apps


class TestDomainPackKinds:
    """The kinds the domain packs declare in the org's apps, decided once with the mode."""

    @pytest.fixture
    def kinds_pack(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from tests.unit.modules.retrieval.kind_pack_fakes import use_ops_pack

        use_ops_pack(monkeypatch)

    async def _decide(self, graph: _Apps, flags: dict[str, bool] | None = None) -> KnowledgeGraphPolicy:
        state: dict[str, Any] = {"config_service": _Settings(flags or {}), "graph_provider": graph}
        with org_context.for_org("org-1", job="test"):
            return await decide_knowledge_graph_policy(state)

    async def test_without_packs_nothing_is_read_and_no_kind_is_offered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.record_index import packs

        # Whatever domain_packs is set to, this test starts with no pack loaded.
        monkeypatch.setitem(packs._loaded, "packs", packs.PackRegistry())
        graph = _Apps([{"id": "jira-1", "type": "JIRA"}])
        policy = await self._decide(graph)
        assert policy.entity_kinds == () and graph.reads == 0

    @pytest.mark.usefixtures("kinds_pack")
    async def test_the_kinds_of_the_orgs_apps_are_offered(self) -> None:
        graph = _Apps([{"id": "desk-1", "type": "SERVICENOW"}, {"_key": "wiki-1", "type": "CONFLUENCE"}])
        policy = await self._decide(graph)
        assert policy.entity_kinds == ("dataset", "incident", "recording", "runbook") and graph.reads == 1

    @pytest.mark.usefixtures("kinds_pack")
    async def test_an_org_without_apps_has_no_kinds(self) -> None:
        assert (await self._decide(_Apps([]))).entity_kinds == ()

    @pytest.mark.usefixtures("kinds_pack")
    async def test_with_entity_tools_off_nothing_is_read(self) -> None:
        graph = _Apps([{"id": "jira-1", "type": "JIRA"}])
        policy = await self._decide(graph, _flags(False, None))
        assert policy.entity_kinds == () and graph.reads == 0

    @pytest.mark.usefixtures("kinds_pack")
    async def test_an_unreadable_app_list_leaves_the_kinds_out(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            policy = await self._decide(_Apps(fail=True))
        assert policy.entity_kinds == ()
        assert "domain-pack kinds left out" in caplog.text
        assert_not_logged(caplog.records, "store unreachable")

    async def test_a_kind_named_as_an_entity_type_stays_that_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.record_index import packs
        from app.modules.record_index.pack_api import KindRule
        from tests.unit.modules.retrieval.kind_pack_fakes import OpsHandbookPack

        class Clashing(OpsHandbookPack):
            name = "clashing"

            def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
                return [KindRule("topic", record_types={"TICKET"}), KindRule("matter", record_types={"CASE"})]

        registry = packs.PackRegistry()
        registry.register(Clashing())
        monkeypatch.setitem(packs._loaded, "packs", registry)
        assert (await self._decide(_Apps([{"id": "sf-1", "type": "SALESFORCE"}]))).entity_kinds == ("matter",)


@pytest.mark.parametrize("mode", list(KnowledgeGraphMode))
def test_a_record_group_narrows_a_search_in_every_mode_and_opens_no_listing_when_off(mode: KnowledgeGraphMode) -> None:
    policy = KnowledgeGraphPolicy(mode=mode)
    assert "record_group" in policy.scope_types
    if mode is KnowledgeGraphMode.OFF:
        assert policy.scope_types == {"record_group"} and policy.entity_types == frozenset()
    else:
        assert policy.scope_types == policy.entity_types
