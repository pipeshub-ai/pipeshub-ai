"""The ``search_entities`` tool and the kinds a domain pack declares (the
``kind_pack_fakes`` pack: dataset, incident, recording, runbook).

A declared kind named in ``entity_types`` is passed to the permission layer
as a custom kind rather than refused as an unknown type. The kept hits are
rendered with the details that tell same-named ones apart, read in one rows
call, and a container is named only when the user may open it. Without a
pack the kinds are unknown types, and the tool's declared description never
names one; the per-request surface does."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.entity_search_surface import (
    MAX_DESCRIBED_KINDS,
    with_entity_kinds,
)
from app.agents.actions.knowledge_graph.ops import entity_discovery, entity_filters
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    execute_search_entities,
)
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphPolicy,
)
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.retrieval.entity_permissions import EntityAccessContext, EntityHit
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.unit.modules.retrieval.kind_pack_fakes import OPS_KINDS, use_ops_pack

if TYPE_CHECKING:
    from app.agent_loop_lib.tools.decorators import ToolMeta

DESK, WIKI = "desk-1", "wiki-1"
VIEWER = EntityAccessContext(
    org_id="org-ops", user_key="viewer", app_level_app_ids=frozenset({DESK, WIKI}),
    record_level_app_ids=frozenset(), record_group_ids=frozenset({"grp-open"}),
    app_names={DESK: "ServiceNow", WIKI: "Confluence"}, app_types={DESK: "SERVICENOW", WIKI: "CONFLUENCE"},
)
JAN_FIRST = 1_767_225_600_000  # 2026-01-01
GROUP_NAMES = {"grp-open": "Platform ops", "grp-closed": "Vendor escalations"}


@pytest.fixture(autouse=True)
def _ops_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    use_ops_pack(monkeypatch)


@pytest.fixture
def permission_layer(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(entity_filters, "get_entity_access_context", AsyncMock(return_value=VIEWER))
    layer = AsyncMock(return_value=[])
    monkeypatch.setattr(entity_discovery, "search_entities_for_user", layer)
    return layer


def _kind_hit(entity_id: str, kind: str = "incident", app: str = DESK) -> EntityHit:
    return EntityHit(
        entity_id=entity_id, entity_type="record", name="Disk full", score=0.9, more_records=False,
        records=[{"_key": entity_id, "connectorId": app, "recordName": "Disk full", "recordType": "TICKET"}],
        custom_kind=kind, custom_kind_app_id=app,
    )


def _ticket_row(key: str, group: str, *, status: str, category: str, owner: str | None = None) -> dict[str, Any]:
    people = [{"role": "LEAD_BY", "id": f"u-{key}", "name": owner}] if owner else []
    return {"_key": key, "recordGroupId": group, "connectorId": DESK, "updatedAt": JAN_FIRST,
            "ticket": {"status": status, "stateCategory": category}, "people": people}


def _provider(rows: list[dict[str, Any]], *, open_groups: frozenset[str] = frozenset({"grp-open"})) -> MagicMock:
    provider = MagicMock()
    provider.get_record_query_rows = AsyncMock(return_value=rows)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={})

    async def check_access(user_key: str, org_id: str, *, node_ids=(), **_: object) -> AccessCheck:
        # The kind hits are records the search admitted; containers are admitted only when open.
        return AccessCheck(node_ids=frozenset(n for n in node_ids if n in open_groups or not n.startswith("grp-")),
                           node_ids_in_scope=frozenset())

    provider.check_access = AsyncMock(side_effect=check_access)
    provider.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, field, ids, **k: [
        {"id": i, "groupName": GROUP_NAMES[i]} for i in ids
    ])
    return provider


def _tool_state(provider: MagicMock, kinds: tuple[str, ...] = OPS_KINDS) -> dict:
    return {"org_id": "org-ops", "user_id": "user-1", "graph_provider": provider,
            "entity_vector_store": MagicMock(), "apps": [DESK, WIKI], "kb": [],
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(entity_kinds=kinds)}


async def _call(provider: MagicMock, query: str = "disk full", **kw: Any) -> tuple[bool, str]:  # noqa: ANN401
    kinds = kw.pop("kinds", OPS_KINDS)
    return await execute_search_entities(_tool_state(provider, kinds), query, **kw)


def _results(text: str) -> list[dict[str, Any]]:
    return json.loads(text)["results"]


# ---------------------------------------------------------------- what reaches the permission layer


@pytest.mark.parametrize("kind", OPS_KINDS)
async def test_each_declared_kind_is_searched_as_a_custom_kind(permission_layer: AsyncMock, kind: str) -> None:
    ok, _ = await _call(_provider([]), entity_types=[kind])
    assert ok
    assert permission_layer.call_args.kwargs["custom_kinds"] == [kind]
    assert permission_layer.call_args.kwargs["entity_types"] is None


async def test_a_kind_and_an_entity_type_in_one_call_are_split(permission_layer: AsyncMock) -> None:
    await _call(_provider([]), entity_types=["Runbook", "topic"])
    # Later calls look for matches of other types; the first is the search asked for.
    first = permission_layer.call_args_list[0].kwargs
    assert (first["custom_kinds"], first["entity_types"]) == (["runbook"], ["topic"])


async def test_a_kind_without_a_pack_is_an_unsupported_type(permission_layer: AsyncMock) -> None:
    ok, text = await _call(_provider([]), entity_types=["runbook"], kinds=())
    assert not ok and "Unsupported entity_types" in text
    permission_layer.assert_not_called()


async def test_an_unknown_type_error_lists_the_declared_kinds(permission_layer: AsyncMock) -> None:
    ok, text = await _call(_provider([]), entity_types=["matter"])
    assert not ok and "runbook" in json.loads(text)["message"]


# ---------------------------------------------------------------- rendering kept hits


async def test_hits_of_one_name_carry_the_details_that_tell_them_apart(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [_kind_hit("inc-1"), _kind_hit("inc-2")]
    provider = _provider([
        _ticket_row("inc-1", "grp-open", status="In progress", category="IN_PROGRESS", owner="Ann Lee"),
        _ticket_row("inc-2", "grp-closed", status="New", category="NOT_STARTED"),
    ])

    ok, text = await _call(provider, entity_types=["incident"])

    assert ok
    first, second = _results(text)
    assert first == {
        "entityId": "inc-1", "entityType": "record", "name": "Disk full", "apps": ["ServiceNow"],
        "foundAs": "incident", "origin": "native", "stateCategory": "IN_PROGRESS", "status": "In progress",
        "lead": "Ann Lee", "updated": "2026-01-01", "container": "Platform ops",
    }
    assert "lead" not in second and second["status"] == "New"
    provider.get_record_query_rows.assert_awaited_once()
    assert provider.get_record_query_rows.call_args.kwargs["admitted"].ids == ("inc-1", "inc-2")


async def test_a_row_with_project_fields_gives_its_health_and_lead_name(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [_kind_hit("ds-1", "dataset")]
    row = {"_key": "ds-1", "recordGroupId": None, "connectorId": DESK, "updatedAt": JAN_FIRST, "ticket": None,
           "project": {"status": "active", "health": "ON_TRACK", "leadName": "Bo Chen", "stateCategory": "IN_PROGRESS"},
           "people": [{"role": "LEAD_BY", "id": "u9", "name": "Someone else"}]}

    _, text = await _call(_provider([row]), entity_types=["dataset"])

    (item,) = _results(text)
    assert (item["health"], item["lead"], item["status"]) == ("ON_TRACK", "Bo Chen", "active")


async def test_a_container_the_user_cannot_open_is_neither_named_nor_read(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [_kind_hit("inc-2")]
    provider = _provider([_ticket_row("inc-2", "grp-closed", status="New", category="NOT_STARTED")])

    _, text = await _call(provider, entity_types=["incident"])

    (item,) = _results(text)
    assert "container" not in item and "Vendor escalations" not in text
    assert all("grp-closed" not in c.args[2] for c in provider.get_nodes_by_field_in.call_args_list)


async def test_the_container_shown_is_among_what_was_read_and_no_other(permission_layer: AsyncMock) -> None:
    """Opening a record is not opening its container, so a reader of the answer needs both."""
    permission_layer.return_value = [_kind_hit("inc-1"), _kind_hit("inc-2")]
    state = _tool_state(_provider([
        _ticket_row("inc-1", "grp-open", status="New", category="NOT_STARTED"),
        _ticket_row("inc-2", "grp-closed", status="New", category="NOT_STARTED"),
    ]))

    await execute_search_entities(state, "disk full", entity_types=["incident"])

    assert sources_read_of_state(state) == {"recordIds": ["grp-open", "inc-1", "inc-2"], "complete": True}


async def _call_naming(provider: MagicMock, named: tuple[str, ...]) -> tuple[bool, str]:
    """A run others read, which may name only ``named`` (the agent's knowledge entries)."""
    from app.modules.agents.context.named_sources import NAMED_SOURCES_KEY, NamedSources

    state = _tool_state(provider)
    state[NAMED_SOURCES_KEY] = NamedSources(knowledge=tuple({"connectorId": c} for c in named), limited=True)
    return await execute_search_entities(state, "disk full", entity_types=["incident"])


async def test_a_container_the_run_may_not_name_is_left_out(permission_layer: AsyncMock) -> None:
    """The user may open the collection, but the run did not pick it: its name must not reach the answer."""
    permission_layer.return_value = [_kind_hit("inc-1", app=WIKI)]
    row = {**_ticket_row("inc-1", "grp-open", status="New", category="NOT_STARTED"), "connectorId": WIKI}

    ok, text = await _call_naming(_provider([row]), named=(DESK,))

    (item,) = _results(text)
    assert ok and "container" not in item and "Platform ops" not in text
    assert item["status"] == "New"


@pytest.mark.parametrize("named", [(DESK,), ("grp-open",)])
async def test_a_container_the_run_names_is_named(permission_layer: AsyncMock, named: tuple[str, ...]) -> None:
    """Named by the record's source, or by the collection itself."""
    permission_layer.return_value = [_kind_hit("inc-1")]

    _, text = await _call_naming(_provider([_ticket_row("inc-1", "grp-open", status="New", category="NOT_STARTED")]),
                                 named=named)

    (item,) = _results(text)
    assert item["container"] == "Platform ops"


async def test_a_group_hit_names_the_app_whose_rule_found_it(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [EntityHit(
        entity_id="kb-desk", entity_type="record_group", name="Ops KB", score=0.9, records=[], more_records=False,
        custom_kind="runbook", custom_kind_app_id=DESK,
    )]
    provider = _provider([])

    _, text = await _call(provider, "ops kb", entity_types=["runbook"])

    (item,) = _results(text)
    assert (item["foundAs"], item["apps"], item["origin"]) == ("runbook", ["ServiceNow"], "native")
    provider.get_record_query_rows.assert_not_called()


async def test_a_hit_of_no_declared_kind_costs_no_rows_read(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [EntityHit(
        entity_id="r1", entity_type="record", name="Disk notes", score=0.9, records=[], more_records=False,
    )]
    provider = _provider([])
    _, text = await _call(provider)
    assert "foundAs" not in text
    provider.get_record_query_rows.assert_not_called()


async def test_hits_survive_a_failed_rows_read(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [_kind_hit("inc-1")]
    provider = _provider([])
    provider.get_record_query_rows = AsyncMock(side_effect=RuntimeError("graph unreachable"))

    ok, text = await _call(provider, entity_types=["incident"])

    (item,) = _results(text)
    assert ok and item["foundAs"] == "incident" and "container" not in item


async def test_a_store_that_cannot_serve_the_rows_read_is_not_asked(permission_layer: AsyncMock) -> None:
    permission_layer.return_value = [_kind_hit("inc-1")]
    provider = _provider([_ticket_row("inc-1", "grp-open", status="In progress", category="IN_PROGRESS")])
    provider.serves = MagicMock(side_effect=lambda method: method != "get_record_query_rows")

    ok, text = await _call(provider, entity_types=["incident"])

    (item,) = _results(text)
    assert ok and item["foundAs"] == "incident" and "status" not in item
    provider.get_record_query_rows.assert_not_called()


# ---------------------------------------------------------------- the tool description


def _declared_meta() -> ToolMeta:
    from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
    from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph

    return getattr(KnowledgeGraph.search_entities, TOOL_META_ATTR)


def _entity_types_text(meta: ToolMeta) -> str:
    return {p.name: p for p in meta.parameters}["entity_types"].description


def test_the_declared_tool_names_no_kind() -> None:
    meta = _declared_meta()
    assert "foundAs" not in meta.description
    assert "Also:" not in _entity_types_text(meta)


def test_the_per_request_surface_names_the_orgs_kinds_before_the_next_steps() -> None:
    meta = with_entity_kinds(_declared_meta(), OPS_KINDS)
    named = "'dataset', 'incident', 'recording', 'runbook'"
    assert f"{named}. A hit of one comes back with foundAs" in meta.description
    assert meta.description.index("foundAs") < meta.description.index("Next steps:")
    assert _entity_types_text(meta).endswith(f"Also: {named}.")


def test_kinds_past_the_bound_are_counted_not_named() -> None:
    many = tuple(f"k{i:02d}" for i in range(MAX_DESCRIBED_KINDS + 5))
    meta = with_entity_kinds(_declared_meta(), many)
    last = f"k{MAX_DESCRIBED_KINDS - 1:02d}"
    assert f"'{last}' and 5 more." in meta.description
    assert f"k{MAX_DESCRIBED_KINDS:02d}" not in meta.description
