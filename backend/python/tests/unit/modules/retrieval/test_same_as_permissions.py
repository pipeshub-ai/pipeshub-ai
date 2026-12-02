"""Permission-isolation tests for ``sameAs`` links between named entities and structured organisations.

Every test runs the real ``probe_permitted_entities`` access check over ``EntityGraphFake`` so
unreadable mentioning records or unreadable CRM records can never be bridged via ``sameAs``.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import co_mentions, entity_discovery
from app.agents.actions.knowledge_graph.ops.entity_filters import remember_entities
from app.modules.retrieval import entity_permissions
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
    EntityHit,
    EntityProbe,
    EntityRecordPage,
    EntitySearchHits,
    readable_linked_named_entities,
    readable_linked_organizations,
)
from app.services.graph_db.common.utils import EntityCandidateRows
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ORG = "org-1"
CONN_CRM = "salesforce-1"
CONN_DOCS = "gdrive-1"

NE_ACME = "ne-acme"
CRM_ACME = "crm-acme"
REC_CRM = "rec-crm-1"
REC_SECRET = "rec-secret-1"


def _context(user_key: str = "u-1") -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG,
        user_key=user_key,
        app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({CONN_CRM, CONN_DOCS}),
        record_group_ids=frozenset(),
        app_names={CONN_CRM: "Salesforce", CONN_DOCS: "Google Drive"},
    )


def _linked_graph(
    *,
    permitted_records: set[str],
    stall: frozenset[str] = frozenset(),
    stored_ne_name: str = "Acme Traders",
    secret_spellings: list[str] | None = None,
) -> MagicMock:
    records_by_entity: dict[tuple[str, str], list[dict[str, Any]]] = {
        ("organization", CRM_ACME): [
            {"_key": REC_CRM, "recordName": "Acme Account", "recordType": "FILE", "connectorId": CONN_CRM},
        ],
        ("named_entity", NE_ACME): [
            {"_key": REC_SECRET, "recordName": "Confidential M&A Memo", "recordType": "FILE", "connectorId": CONN_DOCS},
        ],
    }

    async def build(
        refs: list[dict[str, Any]],
        org_id: str,
        *,
        limit_per_entity: int,
        offset: int,
        **_: object,
    ) -> dict[tuple[str, str], EntityCandidateRows]:
        if any(ref["id"] in stall for ref in refs):
            await asyncio.Event().wait()
        return {
            (ref["type"], ref["id"]): EntityCandidateRows(
                records_by_entity.get((ref["type"], ref["id"]), [])[offset: offset + limit_per_entity],
            )
            for ref in refs
        }

    spellings = ["Acme Traders"] if secret_spellings is None else list(secret_spellings)

    async def mentions_in_records(org_id: str, entity_ids: list[str], record_ids: list[str]) -> list[dict[str, Any]]:
        if org_id != ORG or NE_ACME not in entity_ids or REC_SECRET not in record_ids or not spellings:
            return []
        return [{"recordId": REC_SECRET, "entityId": NE_ACME, "extractedNames": list(spellings)}]

    graph = entity_graph(build, permitted=permitted_records)
    graph.get_linked_organizations_for_named_entities = AsyncMock(
        side_effect=lambda org_id, eids: (
            [{"entityId": NE_ACME, "organizationId": CRM_ACME, "name": "Acme Corp.", "normalizedName": "acme"}]
            if org_id == ORG and NE_ACME in eids
            else []
        ),
    )
    graph.get_named_entities_for_organizations = AsyncMock(
        side_effect=lambda org_id, oids: (
            [{"organizationId": CRM_ACME, "entityId": NE_ACME, "kind": "organization", "name": stored_ne_name, "normKey": "name:organization:acme traders"}]
            if org_id == ORG and CRM_ACME in oids
            else []
        ),
    )
    graph.get_named_entity_mentions_in_records = AsyncMock(side_effect=mentions_in_records)
    return graph


class TestSameAsPermissionIsolation:
    async def test_same_as_never_exposes_named_entity_without_readable_mentioning_record(self) -> None:
        """Issue #6825: a caller who reads the CRM organisation must never see the linked named
        entity when they have no readable record that mentions it."""
        ctx = _context()
        # Caller can read the CRM record for crm-acme, NOT the secret doc mentioning ne-acme.
        crm_only_graph = _linked_graph(permitted_records={REC_CRM})
        assert await readable_linked_named_entities(crm_only_graph, ctx, [CRM_ACME]) == {}
        assert await readable_linked_organizations(crm_only_graph, ctx, [NE_ACME]) == {}

        # Caller who can read BOTH sees both sides linked cleanly.
        both_graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        assert await readable_linked_named_entities(both_graph, ctx, [CRM_ACME]) == {
            CRM_ACME: [{
                "entityId": NE_ACME,
                "entityType": "named_entity",
                "kind": "organization",
                "name": "Acme Traders",
            }],
        }
        assert await readable_linked_organizations(both_graph, ctx, [NE_ACME]) == {
            NE_ACME: [{
                "entityId": CRM_ACME,
                "entityType": "organization",
                "name": "Acme Corp.",
                "normalizedName": "acme",
            }],
        }

    async def test_named_entity_reader_without_crm_access_never_sees_linked_external_org(self) -> None:
        """Converse isolation: reading a doc mentioning ne-acme must never disclose a CRM account
        whose own records are unreadable to this caller."""
        ctx = _context()
        docs_only_graph = _linked_graph(permitted_records={REC_SECRET})
        assert await readable_linked_organizations(docs_only_graph, ctx, [NE_ACME]) == {}

    async def test_timeout_and_outage_fail_closed(self) -> None:
        ctx = _context()
        timed_out_graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET}, stall=frozenset({NE_ACME}))

        async def short_probe(
            graph_provider: IGraphDBProvider, context: EntityAccessContext, entities: list[tuple[str, str]],
        ) -> EntityProbe:
            return await entity_permissions.probe_permitted_entities(
                graph_provider, context, entities, deadline_seconds=0.01,
            )

        # Unverified target after probe timeout is withheld rather than guessed.
        assert await readable_linked_named_entities(
            timed_out_graph, ctx, [CRM_ACME], probe=short_probe,
        ) == {}

        # Graph outage raises EntityAccessError, never returns {}.
        broken_graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        broken_graph.get_named_entities_for_organizations = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(EntityAccessError):
            await readable_linked_named_entities(broken_graph, ctx, [CRM_ACME])

        broken_graph.get_linked_organizations_for_named_entities = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(EntityAccessError):
            await readable_linked_organizations(broken_graph, ctx, [NE_ACME])

    async def test_linked_named_entity_uses_readable_spelling_never_private_stored_name(self) -> None:
        ctx = _context()
        # Stored entity name came from a private/another record, while caller's readable record says "Acme Public".
        graph = _linked_graph(
            permitted_records={REC_CRM, REC_SECRET},
            stored_ne_name="Private Holding Co",
            secret_spellings=["Acme Public"],
        )
        linked = await readable_linked_named_entities(graph, ctx, [CRM_ACME])
        assert linked == {
            CRM_ACME: [{
                "entityId": NE_ACME,
                "entityType": "named_entity",
                "kind": "organization",
                "name": "Acme Public",
            }],
        }

        # No readable record supplies a spelling -> link is omitted rather than leaking stored name.
        unspelled_graph = _linked_graph(
            permitted_records={REC_CRM, REC_SECRET},
            stored_ne_name="Private Holding Co",
            secret_spellings=[],
        )
        assert await readable_linked_named_entities(unspelled_graph, ctx, [CRM_ACME]) == {}


class TestEntityDiscoveryAndCoMentionsWithSameAs:
    async def test_search_entities_enriches_only_permitted_same_as_links(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        crm_row = {"_key": REC_CRM, "recordName": "Acme Account", "recordType": "FILE", "connectorId": CONN_CRM}
        doc_row = {"_key": REC_SECRET, "recordName": "Acme Memo", "recordType": "FILE", "connectorId": CONN_DOCS}

        monkeypatch.setattr(entity_discovery, "_named_entities_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr("app.agents.actions.knowledge_graph.ops.entity_filters.get_entity_access_context", AsyncMock(return_value=_context()))

        # Case 1: caller sees ONLY the CRM org (no readable mentioning doc) -> no linkedNamedEntities leaked.
        crm_only_graph = _linked_graph(permitted_records={REC_CRM})
        monkeypatch.setattr(
            entity_discovery,
            "search_entities_for_user",
            AsyncMock(return_value=EntitySearchHits([
                EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [crm_row], False),
            ])),
        )
        state = {"org_id": ORG, "user_id": "u-1", "graph_provider": crm_only_graph, "entity_vector_store": MagicMock()}
        ok, raw = await entity_discovery.execute_search_entities(state, "Acme", entity_types=["organization"])
        payload = json.loads(raw)
        assert ok and len(payload["results"]) == 1
        assert "linkedNamedEntities" not in payload["results"][0]

        # Case 2: caller sees both CRM org and consolidated named entity -> bidirectional links shown.
        both_graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        monkeypatch.setattr(
            entity_discovery,
            "search_entities_for_user",
            AsyncMock(return_value=EntitySearchHits([
                EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [crm_row], False),
                EntityHit(NE_ACME, "named_entity", "Acme Traders", 0.85, [doc_row], False, kind="organization"),
            ])),
        )
        state_both = {"org_id": ORG, "user_id": "u-1", "graph_provider": both_graph, "entity_vector_store": MagicMock()}
        ok2, raw2 = await entity_discovery.execute_search_entities(state_both, "Acme")
        payload2 = json.loads(raw2)
        assert ok2
        by_id = {r["entityId"]: r for r in payload2["results"]}
        assert by_id[CRM_ACME]["linkedNamedEntities"] == [{
            "entityId": NE_ACME,
            "kind": "organization",
            "name": "Acme Traders",
        }]
        assert by_id[NE_ACME]["linkedOrganizations"] == [{
            "entityId": CRM_ACME,
            "name": "Acme Corp.",
        }]

    async def test_search_entities_linked_lookup_failure_returns_retryable_error(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(entity_discovery, "_named_entities_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr("app.agents.actions.knowledge_graph.ops.entity_filters.get_entity_access_context", AsyncMock(return_value=_context()))
        monkeypatch.setattr(
            entity_discovery,
            "search_entities_for_user",
            AsyncMock(return_value=EntitySearchHits([
                EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [], False),
            ])),
        )
        graph = _linked_graph(permitted_records={REC_CRM})
        graph.get_named_entities_for_organizations = AsyncMock(side_effect=RuntimeError("outage"))
        state = {"org_id": ORG, "user_id": "u-1", "graph_provider": graph, "entity_vector_store": MagicMock()}
        ok, raw = await entity_discovery.execute_search_entities(state, "Acme")
        payload = json.loads(raw)
        assert not ok and payload["retryable"] is True

    async def test_search_entities_linked_lookup_timeout_returns_retryable_error(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(entity_discovery, "_named_entities_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr("app.agents.actions.knowledge_graph.ops.entity_filters.get_entity_access_context", AsyncMock(return_value=_context()))
        monkeypatch.setattr(entity_discovery, "SEARCH_DEADLINE_SECONDS", 0.02)
        monkeypatch.setattr(
            entity_discovery,
            "search_entities_for_user",
            AsyncMock(return_value=EntitySearchHits([
                EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [], False),
            ])),
        )
        events: list[str] = []

        async def stalled_lookup(*_args: object, **_kwargs: object) -> list[dict[str, Any]]:
            events.append("started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("cancelled")
                raise
            return []

        graph = _linked_graph(permitted_records={REC_CRM})
        graph.get_named_entities_for_organizations = stalled_lookup
        state = {"org_id": ORG, "user_id": "u-1", "graph_provider": graph, "entity_vector_store": MagicMock()}
        ok, raw = await entity_discovery.execute_search_entities(state, "Acme")
        payload = json.loads(raw)
        assert not ok and payload["retryable"] is True
        assert "timed out" in payload["message"].lower()
        assert events == ["started", "cancelled"]

    async def test_co_mentions_excludes_same_as_linked_named_entity_of_org_subject(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(co_mentions, "load_entity_access_context", AsyncMock(return_value=_context()))
        monkeypatch.setattr(co_mentions, "_named_entities_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(co_mentions, "resolve_frontend_url", AsyncMock(return_value=None))
        monkeypatch.setattr(
            co_mentions,
            "list_accessible_entity_records",
            AsyncMock(return_value=EntityRecordPage(
                records=[{"_key": REC_SECRET, "virtualRecordId": "v-sec", "recordName": "Memo", "recordType": "FILE"}],
                next_cursor=None,
            )),
        )
        monkeypatch.setattr(co_mentions, "record_line", lambda row, *_: f"- {row['_key']}")
        monkeypatch.setattr(
            co_mentions,
            "readable_linked_named_entities",
            AsyncMock(return_value={
                CRM_ACME: [{"entityId": NE_ACME, "entityType": "named_entity", "kind": "organization", "name": "Acme Traders"}],
            }),
        )
        graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        graph.get_record_organizations = AsyncMock(return_value=[{"id": CRM_ACME, "name": "Legacy Holdings"}])
        graph.resolve_named_entity_redirects = AsyncMock(return_value={})
        graph.get_named_entity_mentions_from_records = AsyncMock(return_value=[
            {"recordId": REC_SECRET, "entityId": NE_ACME, "kind": "organization", "extractedNames": ["Acme Traders"]},
            {"recordId": REC_SECRET, "entityId": "p-jane", "kind": "person", "extractedNames": ["Jane Doe"]},
        ])
        state = {"graph_provider": graph, "org_id": ORG}
        remember_entities(
            state,
            [{"entityId": CRM_ACME, "entityType": "organization", "name": "Legacy Holdings"}],
        )
        ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[CRM_ACME])
        assert ok
        assert NE_ACME not in body
        assert "Jane Doe" in body

    async def test_co_mentions_linked_subject_lookup_respects_deadline_without_exposing_unreadable(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(co_mentions, "load_entity_access_context", AsyncMock(return_value=_context()))
        monkeypatch.setattr(co_mentions, "_named_entities_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(co_mentions, "resolve_frontend_url", AsyncMock(return_value=None))
        monkeypatch.setattr(
            co_mentions,
            "list_accessible_entity_records",
            AsyncMock(return_value=EntityRecordPage(
                records=[{"_key": REC_SECRET, "virtualRecordId": "v-sec", "recordName": "Memo", "recordType": "FILE"}],
                next_cursor=None,
            )),
        )
        monkeypatch.setattr(co_mentions, "record_line", lambda row, *_: f"- {row['_key']}")

        events: list[str] = []

        async def slow_links(*_a: object, **_kw: object) -> dict[str, list[dict[str, str]]]:
            events.append("started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("cancelled")
                raise
            return {}

        monkeypatch.setattr(co_mentions, "readable_linked_named_entities", slow_links)
        monkeypatch.setattr(co_mentions, "DEADLINE_SECONDS", 0.05)

        graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        graph.get_record_organizations = AsyncMock(return_value=[{"id": CRM_ACME, "name": "Legacy Holdings"}])
        graph.resolve_named_entity_redirects = AsyncMock(return_value={})
        graph.get_named_entity_mentions_from_records = AsyncMock(return_value=[
            {"recordId": REC_SECRET, "entityId": "p-jane", "kind": "person", "extractedNames": ["Jane Doe"]},
        ])
        state = {"graph_provider": graph, "org_id": ORG}
        remember_entities(
            state,
            [{"entityId": CRM_ACME, "entityType": "organization", "name": "Legacy Holdings"}],
        )
        ok, body = await co_mentions.execute_find_co_mentioned_entities(state, entity_ids=[CRM_ACME])
        assert ok
        assert "Jane Doe" in body
        assert events == ["started", "cancelled"]

    async def test_search_route_never_returns_unpermitted_linked_entity_in_response(self) -> None:
        from app.core.org_context import OrgContext, bind
        from tests.unit.api.routes.test_knowledge_search import _search_answer

        ctx = _context()
        crm_only_graph = _linked_graph(permitted_records={REC_CRM})
        crm_row = {"_key": REC_CRM, "recordName": "Acme Account", "recordType": "FILE", "connectorId": CONN_CRM}
        with bind(OrgContext(ORG, "u-1", "user", "jwt", "req-1")):
            payload, _ = await _search_answer(
                [EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [crm_row], False)],
                named=True,
                graph=crm_only_graph,
                context=ctx,
            )
        assert len(payload["results"]) == 1
        assert "linkedNamedEntities" not in payload["results"][0]

        # Control: when record-level permissions grant both salesforce-1 and gdrive-1 records, NE_ACME appears.
        both_graph = _linked_graph(permitted_records={REC_CRM, REC_SECRET})
        with bind(OrgContext(ORG, "u-1", "user", "jwt", "req-1")):
            payload_both, _ = await _search_answer(
                [EntityHit(CRM_ACME, "organization", "Acme Corp.", 0.9, [crm_row], False)],
                named=True,
                graph=both_graph,
                context=ctx,
            )
        assert payload_both["results"][0]["linkedNamedEntities"] == [{
            "entityId": NE_ACME,
            "kind": "organization",
            "name": "Acme Traders",
        }]

    async def test_readable_spellings_and_linked_named_entities_support_legacy_extracted_name(self) -> None:
        assert entity_permissions.spellings_on([
            {"recordId": "r1", "entityId": "e-legacy", "extractedName": "Legacy Acme"},
            {"recordId": "r2", "entityId": "e-mixed", "extractedNames": [], "extractedName": "Fallback Co"},
        ]) == {"e-legacy": "Legacy Acme", "e-mixed": "Fallback Co"}

        ctx = _context()
        # Legacy edge has singular extractedName instead of extractedNames.
        graph_permitted = _linked_graph(permitted_records={REC_CRM, REC_SECRET}, secret_spellings=[])
        graph_permitted.get_named_entity_mentions_in_records = AsyncMock(
            return_value=[{"recordId": REC_SECRET, "entityId": NE_ACME, "extractedName": "Legacy Traders"}],
        )
        assert await readable_linked_named_entities(graph_permitted, ctx, [CRM_ACME]) == {
            CRM_ACME: [{
                "entityId": NE_ACME,
                "entityType": "named_entity",
                "kind": "organization",
                "name": "Legacy Traders",
            }],
        }

        # Still fails closed when the caller cannot read the mentioning record.
        graph_denied = _linked_graph(permitted_records={REC_CRM}, secret_spellings=[])
        graph_denied.get_named_entity_mentions_in_records = AsyncMock(
            return_value=[{"recordId": REC_SECRET, "entityId": NE_ACME, "extractedName": "Legacy Traders"}],
        )
        assert await readable_linked_named_entities(graph_denied, ctx, [CRM_ACME]) == {}
