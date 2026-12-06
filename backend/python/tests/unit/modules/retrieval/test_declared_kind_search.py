"""``search_entities_for_user`` with ``custom_kinds``: a pack's kind rules
become one facet request per rule shape, scoped to the apps whose rules name
it, and every hit's kind is read again from its graph node before it is
kept. An app whose facet backfill has not finished is searched without facet
filters, so its hits are only as good as the candidates checked; the answer
says when that may have hidden one. The pack is ``kind_pack_fakes``."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityRecord
from app.modules.indexing.entity_facets import ENTITY_FACETS_MARKER, EntityFacetsState
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
    search_entities_for_user,
)
from app.modules.transformers.entity_vectorstore import (
    EntityFacetRequest,
    EntityVectorStore,
)
from tests.support.embedding_config import config_service
from tests.support.entity_vector_db import (
    FakeEmbeddingModel,
    FakeEntityVectorDB,
    embedding_models,
    recreate_lock_redis,
)
from tests.unit.modules.retrieval.entity_access_fakes import entity_graph
from tests.unit.modules.retrieval.kind_pack_fakes import use_ops_pack
from tests.unit.modules.retrieval.test_entity_permissions import _hit, _row, _store

if TYPE_CHECKING:
    from collections.abc import Iterator

ORG = "org-ops"
DESK, WIKI = "desk-1", "wiki-1"
EVERY_APP = frozenset({DESK, WIKI})

_NODES: dict[str, dict[str, Any]] = {
    "w-disk": _row("w-disk", WIKI, recordType="WEBPAGE"),
    "w-disk-old": _row("w-disk-old", WIKI, recordType="WEBPAGE"),
    "c-disk": _row("c-disk", WIKI, recordType="CONFLUENCE_PAGE"),
    "i-disk": _row("i-disk", DESK, recordType="TICKET"),
    "q-disk": _row("q-disk", DESK, recordType="TICKET"),
    "m-disk": _row("m-disk", DESK, recordType="MEETING"),
}
_GROUP_NODES = {
    "kb-desk": {"groupType": "KB", "connectorId": DESK},
    "kb-wiki": {"groupType": "KB", "connectorId": WIKI},
}
_ITEM_TYPES = {"i-disk": "Incident", "q-disk": "Question"}


@pytest.fixture(autouse=True)
def _ops_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    use_ops_pack(monkeypatch)


def _viewer() -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG, user_key="viewer", app_level_app_ids=EVERY_APP, record_level_app_ids=frozenset(),
        record_group_ids=frozenset(_GROUP_NODES), app_names={DESK: "ServiceNow", WIKI: "Confluence"},
        app_types={DESK: "SERVICENOW", WIKI: "CONFLUENCE"},
    )


class _Graph:
    """The graph the search reads: candidate rows and access through ``entity_graph``, then
    which apps finished their facet backfill, the KB groups and the tickets' item types."""

    def __init__(self, *, backfilled: frozenset[str] = EVERY_APP, hidden: tuple[str, ...] = ()) -> None:
        self.backfilled = backfilled
        self.lookups: list[tuple[str, list[str]]] = []
        self.provider = entity_graph(
            lambda refs, org, **k: {r["id"]: [_NODES[r["id"]]] for r in refs if r["id"] in _NODES},
            app_level=tuple(sorted(EVERY_APP)), denied=hidden,
        )
        self.provider.get_nodes_by_field_in = AsyncMock(side_effect=self._lookup)

    async def _lookup(self, collection: str, field: str, values: list[str], return_fields=None, transaction=None,
                      *, raise_on_error: bool = False) -> list[dict]:
        self.lookups.append((collection, list(values)))
        if collection == CollectionNames.APPS.value:
            return [{"id": v, EntityFacetsState.STATE: ENTITY_FACETS_MARKER} for v in values if v in self.backfilled]
        if collection == CollectionNames.RECORD_GROUPS.value:
            return [{"id": v, **_GROUP_NODES[v]} for v in values if v in _GROUP_NODES]
        if collection == CollectionNames.TICKETS.value:
            return [{"id": v, "type": _ITEM_TYPES[v]} for v in values if v in _ITEM_TYPES]
        raise AssertionError(f"unexpected lookup in {collection}")

    def ticket_lookups(self) -> list[list[str]]:
        return [ids for collection, ids in self.lookups if collection == CollectionNames.TICKETS.value]


async def _search(store: Any, graph: _Graph, kinds: list[str], **kw: Any) -> Any:  # noqa: ANN401
    return await search_entities_for_user(store, graph.provider, _viewer(), "disk full", custom_kinds=kinds, **kw)


def _asked(store: Any) -> list[EntityFacetRequest]:  # noqa: ANN401
    return store.search_entities_passes.call_args.kwargs["facet_requests"]


def _kept(hits: list) -> list[tuple[str, str, str]]:
    return [(h.entity_id, h.entity_type, h.custom_kind) for h in hits]


# ---------------------------------------------------------------- facet requests


async def test_a_kind_with_a_record_rule_and_a_group_rule_asks_for_both_each_in_its_own_apps() -> None:
    store = _store([])
    await _search(store, _Graph(), ["runbook"])
    assert _asked(store) == [
        EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),), EVERY_APP),
        # Only ServiceNow's rule names KB groups; Confluence's are searched for no kind.
        EntityFacetRequest("record_group", (("groupType", ("KB",)),), frozenset({DESK})),
    ]
    assert store.search_entities_passes.call_args.kwargs["entity_types"] is None


@pytest.mark.parametrize(("kind", "facet"), [
    ("incident", ("itemType", ("INCIDENT", "PROBLEM"))),
    ("recording", ("recordType", ("MEETING",))),
    ("dataset", ("recordType", ("SQL_TABLE",))),
])
async def test_a_record_only_kind_is_one_record_request(kind: str, facet: tuple) -> None:
    store = _store([])
    await _search(store, _Graph(), [kind])
    assert _asked(store) == [EntityFacetRequest("record", (facet,), EVERY_APP)]


async def test_apps_that_map_a_kind_to_different_types_get_their_own_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One request over both apps would let Confluence's tickets and ServiceNow's pages, which no rule of
    theirs makes the kind, fill the bounded candidates ahead of the ones that are."""
    from app.modules.record_index.pack_api import KindRule

    pack = use_ops_pack(monkeypatch)
    monkeypatch.setattr(pack, "kinds", lambda _org, name, _app: [
        KindRule("playbook", record_types={"TICKET"} if name.upper() == "SERVICENOW" else {"WEBPAGE"}),
    ])
    store = _store([])

    await _search(store, _Graph(), ["playbook"])

    assert _asked(store) == [
        EntityFacetRequest("record", (("recordType", ("TICKET",)),), frozenset({DESK})),
        EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),), frozenset({WIKI})),
    ]


async def test_entity_types_asked_for_are_searched_beside_the_kind() -> None:
    store = _store([_hit("topic-1", "topic", 0.9)])
    await _search(store, _Graph(), ["recording"], entity_types=["topic"])
    kwargs = store.search_entities_passes.call_args.kwargs
    assert kwargs["entity_types"] == ["topic"]
    assert kwargs["facet_requests"] == [EntityFacetRequest("record", (("recordType", ("MEETING",)),), EVERY_APP)]


async def test_a_kind_is_not_searched_where_records_are_not_allowed() -> None:
    store = _store([])
    hits = await _search(store, _Graph(), ["recording"], allowed_types=frozenset({"topic"}))
    assert hits == []
    store.search_entities_passes.assert_not_called()


# ---------------------------------------------------------------- an app whose facets are pending


async def test_only_the_pending_app_loses_its_filter_and_its_rows_pick_the_hits() -> None:
    store = _store([
        _hit("c-disk", "record", 0.95), _hit("w-disk", "record", 0.9), _hit("i-disk", "record", 0.8),
    ])
    hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])

    record_requests = [r for r in _asked(store) if r.entity_type == "record"]
    assert sorted(record_requests, key=lambda r: bool(r.facets)) == [
        EntityFacetRequest("record", (), frozenset({WIKI})),
        EntityFacetRequest("record", (("recordType", ("WEBPAGE",)),), frozenset({DESK})),
    ]
    # The Confluence page and the ticket came back unfiltered; their rows say neither is a runbook.
    assert _kept(hits) == [("w-disk", "record", "runbook")]


async def test_an_item_type_kind_is_decided_by_each_tickets_stored_type() -> None:
    graph = _Graph(backfilled=frozenset())
    hits = await _search(_store([_hit("q-disk", "record", 0.95), _hit("i-disk", "record", 0.9)]), graph, ["incident"])
    assert _kept(hits) == [("i-disk", "record", "incident")]
    assert graph.ticket_lookups() == [["i-disk", "q-disk"]]


async def test_an_app_without_the_backfill_marker_is_searched_unfiltered() -> None:
    store = _store([])
    await _search(store, _Graph(backfilled=frozenset()), ["recording"])
    assert _asked(store) == [EntityFacetRequest("record", (), EVERY_APP)]


async def test_the_search_fails_when_the_backfill_state_cannot_be_read() -> None:
    graph = _Graph()
    graph.provider.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph unreachable"))
    with pytest.raises(EntityAccessError):
        await _search(_store([]), graph, ["runbook"])


def _reporting_store(hits: list[dict], is_full: Any) -> Any:  # noqa: ANN401
    """A store answering ``hits`` on its first pass and marking full the facet requests ``is_full`` accepts."""

    class _Answer(list):
        def __init__(self, found: list[dict], full: frozenset[int]) -> None:
            super().__init__(found)
            self.full_facet_requests = full

    async def passes(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
        requests = list(kwargs.get("facet_requests") or [])
        full = frozenset(i for i, request in enumerate(requests) if is_full(request))
        return [_Answer(hits, full) if i == 0 else _Answer([], frozenset()) for i in range(len(passes))]

    store = _store([])
    store.search_entities_passes = AsyncMock(side_effect=passes)
    return store


def _no_facets(request: EntityFacetRequest) -> bool:
    return not request.facets


class TestWhenUnfilteredCandidatesFillTheirRequest:
    """Unfiltered candidates of a pending app that fill their request may push one of the kind out
    of reach, so the result must not read as a confident "none"."""

    async def test_no_hit_of_the_kind_is_reported_as_incomplete_and_preparing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for i in range(5):
            monkeypatch.setitem(_NODES, f"c-{i}", _row(f"c-{i}", WIKI, recordType="CONFLUENCE_PAGE"))
        store = _reporting_store([_hit(f"c-{i}", "record", 0.99 - i / 100) for i in range(5)], _no_facets)
        hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert hits == []
        assert (hits.incomplete, hits.preparing) == (True, True)

    async def test_hits_found_among_them_are_kept_and_still_flagged(self) -> None:
        store = _reporting_store([_hit("c-disk", "record", 0.95), _hit("w-disk", "record", 0.9)], _no_facets)
        hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert _kept(hits) == [("w-disk", "record", "runbook")]
        assert (hits.incomplete, hits.preparing) == (True, True)

    async def test_a_pending_request_that_did_not_fill_is_a_complete_answer(self) -> None:
        store = _reporting_store([_hit("c-disk", "record", 0.95)], lambda request: False)
        hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert hits == []
        assert (hits.incomplete, hits.preparing) == (False, False)

    async def test_a_filtered_request_that_filled_is_complete(self) -> None:
        """Every point a filtered request returns is of the kind and was checked."""
        store = _reporting_store([_hit("c-disk", "record", 0.95)], lambda request: bool(request.facets))
        hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert (hits.incomplete, hits.preparing) == (False, False)

    async def test_unfiltered_candidates_cut_by_the_probe_cap_are_flagged_though_the_request_was_not_full(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The candidates past the cap were never checked: the only one of the kind may be among them."""
        from app.modules.retrieval.entity_permissions import MAX_EVALUATED_HITS

        count = MAX_EVALUATED_HITS + 5
        for i in range(count):
            monkeypatch.setitem(_NODES, f"c-{i}", _row(f"c-{i}", WIKI, recordType="CONFLUENCE_PAGE"))
        store = _reporting_store([_hit(f"c-{i}", "record", 0.99 - i / 1000) for i in range(count)], lambda r: False)

        hits = await _search(store, _Graph(backfilled=frozenset({DESK})), ["runbook"])

        assert hits == []
        assert hits.preparing is True

    async def test_a_cut_of_filtered_candidates_only_is_not_preparing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.modules.retrieval.entity_permissions import MAX_EVALUATED_HITS

        count = MAX_EVALUATED_HITS + 5
        for i in range(count):
            monkeypatch.setitem(_NODES, f"w-{i}", _row(f"w-{i}", WIKI, recordType="WEBPAGE"))
        store = _reporting_store([_hit(f"w-{i}", "record", 0.99 - i / 1000) for i in range(count)], lambda r: False)

        hits = await _search(store, _Graph(), ["runbook"])

        assert hits.preparing is False

    async def test_nothing_is_preparing_once_every_app_is_backfilled(self) -> None:
        store = _reporting_store([_hit("w-disk", "record", 0.9)], lambda request: True)
        hits = await _search(store, _Graph(), ["runbook"])
        assert _kept(hits) == [("w-disk", "record", "runbook")]
        assert (hits.incomplete, hits.preparing) == (False, False)


class TestOnTheEntityVectorStore:
    """The same case through ``EntityVectorStore``: many better-scoring pages of a pending app hide its
    one runbook from the candidates checked."""

    @pytest.fixture(autouse=True)
    def _embeddings(self) -> Iterator[None]:
        with embedding_models({}), recreate_lock_redis(), \
                patch("app.utils.llm.get_default_embedding_model", return_value=FakeEmbeddingModel(1.0, 4)):
            yield

    async def _seeded(self, monkeypatch: pytest.MonkeyPatch, pages: int) -> EntityVectorStore:
        store = EntityVectorStore(
            logger=logging.getLogger("declared-kind-search-test"), config_service=config_service(),
            vector_db_service=FakeEntityVectorDB(), recreate_on_dimension_mismatch=True,
        )
        points = []
        for i in range(pages):
            monkeypatch.setitem(_NODES, f"c-{i}", _row(f"c-{i}", WIKI, recordType="CONFLUENCE_PAGE"))
            points.append(EntityRecord.for_record(
                f"c-{i}", f"Disk full notes {i}", ORG, WIKI, None, record_type="CONFLUENCE_PAGE"))
        monkeypatch.setitem(_NODES, "w-last", _row("w-last", WIKI, recordType="WEBPAGE"))
        # Written last, so it ranks last among equal scores.
        points.append(EntityRecord.for_record("w-last", "Disk full", ORG, WIKI, None, record_type="WEBPAGE"))
        await store.upsert_entities_batch(points, merge_membership=False)
        return store

    async def test_a_runbook_ranked_below_sixty_pages_is_not_answered_as_none(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hits = await _search(await self._seeded(monkeypatch, 60), _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert hits == []
        assert (hits.incomplete, hits.preparing) == (True, True)

    async def test_with_few_points_the_runbook_is_found_and_the_answer_is_complete(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hits = await _search(await self._seeded(monkeypatch, 3), _Graph(backfilled=frozenset({DESK})), ["runbook"])
        assert _kept(hits) == [("w-last", "record", "runbook")]
        assert (hits.incomplete, hits.preparing) == (False, False)


# ---------------------------------------------------------------- the node, not the point, says the kind


async def test_a_kb_group_is_a_runbook_only_in_the_app_whose_rule_names_it() -> None:
    store = _store([_hit("kb-wiki", "record_group", 0.95), _hit("kb-desk", "record_group", 0.9)])
    hits = await _search(store, _Graph(), ["runbook"])
    assert _kept(hits) == [("kb-desk", "record_group", "runbook")]
    assert hits[0].custom_kind_app_id == DESK


async def test_a_stale_facet_on_the_point_is_overruled_by_the_record_row() -> None:
    # The point still says WEBPAGE; the record is a Confluence page now.
    hits = await _search(_store([_hit("c-disk", "record", 0.95, recordType="WEBPAGE")]), _Graph(), ["runbook"])
    assert hits == []


async def test_records_and_groups_of_one_kind_and_name_are_all_returned() -> None:
    store = _store([_hit("w-disk", "record", 0.9), _hit("w-disk-old", "record", 0.89),
                    _hit("kb-desk", "record_group", 0.88)])
    hits = await _search(store, _Graph(), ["runbook"])
    assert {(h.entity_id, h.custom_kind) for h in hits} == {
        ("w-disk", "runbook"), ("w-disk-old", "runbook"), ("kb-desk", "runbook"),
    }


# ---------------------------------------------------------------- access


async def test_a_hidden_record_of_the_kind_reads_exactly_as_one_that_does_not_exist() -> None:
    with_hidden = await _search(_store([_hit("w-disk", "record", 0.95), _hit("w-disk-old", "record", 0.9)]),
                                _Graph(hidden=("w-disk",)), ["runbook"])
    without = await _search(_store([_hit("w-disk-old", "record", 0.9)]), _Graph(), ["runbook"])
    assert _kept(with_hidden) == _kept(without) == [("w-disk-old", "record", "runbook")]


async def test_a_hidden_group_is_never_returned_as_the_kind() -> None:
    hits = await _search(_store([_hit("kb-desk", "record_group", 0.9)]), _Graph(hidden=("kb-desk",)), ["runbook"])
    assert hits == []


async def test_a_hidden_ticket_is_never_read_for_its_item_type() -> None:
    graph = _Graph(hidden=("i-disk",))
    await _search(_store([_hit("i-disk", "record", 0.95), _hit("q-disk", "record", 0.9)]), graph, ["incident"])
    assert all("i-disk" not in ids for ids in graph.ticket_lookups())
