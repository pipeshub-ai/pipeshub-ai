"""The plan warm-up: one browse of each kind for a sample user, answers dropped."""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.localKB.handlers import knowledge_hub_service
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.core import org_context
from tests.support.record_access import InMemoryRecordAccess

SAMPLE = {"userId": "u-1", "orgId": "org-1", "appId": "app-1", "groupId": "group-1", "recordId": "record-1"}


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    """No org from the package's fixture: the warm-up binds each sample's own org."""
    yield


@pytest.fixture
def service() -> KnowledgeHubService:
    log = logging.getLogger("test_kh_plan_warmup")
    log.setLevel(logging.CRITICAL)
    svc = KnowledgeHubService(logger=log, graph_provider=AsyncMock())
    svc.get_nodes = AsyncMock()
    return svc


@pytest.mark.asyncio
async def test_without_a_sample_nothing_is_asked(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = []
    assert await service.warm_browse_plans() == 0
    service.get_nodes.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_kind_of_place_is_browsed_as_the_ui_does(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    assert await service.warm_browse_plans() == 11
    calls = [c.kwargs for c in service.get_nodes.await_args_list]
    assert all(c["user_id"] == "u-1" and c["org_id"] == "org-1" for c in calls)
    places = [(c.get("parent_type"), c.get("parent_id"), bool(c.get("only_containers"))) for c in calls]
    assert places == [
        *[(None, None, False)] * 6,
        ("app", "app-1", False), ("app", "app-1", True),
        ("recordGroup", "group-1", False), ("recordGroup", "group-1", True),
        ("record", "record-1", False),
    ]


@pytest.mark.asyncio
async def test_every_root_list_the_web_app_opens_is_browsed(service) -> None:
    """The filters a root list has, and whether it counts, each make another statement: one left out is planned on a person's click."""
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    await service.warm_browse_plans()
    roots = [c.kwargs for c in service.get_nodes.await_args_list if c.kwargs.get("parent_id") is None]
    assert all((c["sort_by"], c["sort_order"]) == ("updatedAt", "desc") for c in roots)
    # A filter without flattened=False would be a search of the tree, not a root list.
    assert all(c.get("flattened") is False for c in roots if c.get("origins") or c.get("node_types"))
    shapes = {(bool(c.get("node_types")), bool(c.get("origins")), "counts" in (c.get("include") or [])) for c in roots}
    assert shapes == {
        (False, False, True),   # the sidebar and All Records
        (False, False, False),  # the chat's mention menu
        (True, True, False),    # the chat's collections and connectors tabs
        (True, True, True),     # the collections page
        (False, True, False),   # the agent builder
    }


@pytest.mark.asyncio
async def test_a_collection_sample_has_no_group_to_browse(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [{**SAMPLE, "groupId": None}]
    assert await service.warm_browse_plans() == 9
    places = [(c.kwargs.get("parent_type"), c.kwargs.get("parent_id")) for c in service.get_nodes.await_args_list]
    assert places == [*[(None, None)] * 6,("app", "app-1"), ("app", "app-1"), ("record", "record-1")]


@pytest.mark.asyncio
async def test_a_failing_request_does_not_stop_the_rest(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    service.get_nodes.side_effect = [RuntimeError("graph unavailable")] + [None] * 10
    assert await service.warm_browse_plans() == 11
    assert service.get_nodes.await_count == 11


@pytest.mark.asyncio
async def test_the_grants_read_of_a_flat_listing_is_warmed_in_the_samples_org(service) -> None:
    """No browse makes this read, so it is run on its own, for the sample's graph user and App."""
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    service._resolve_user = AsyncMock(return_value={"_key": "key-1"})
    bound: list[str | None] = []

    async def warm(_user_key: str, _app_id: str) -> None:
        bound.append(org_context.current_org_id())

    service.graph_provider.kh_warm_flat_reads = AsyncMock(side_effect=warm)
    assert await service.warm_browse_plans() == 11
    service.graph_provider.kh_warm_flat_reads.assert_awaited_once_with("key-1", "app-1")
    assert bound == ["org-1"]


@pytest.mark.asyncio
async def test_a_failing_grants_read_does_not_stop_the_browses(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    service._resolve_user = AsyncMock(return_value={"_key": "key-1"})
    service.graph_provider.kh_warm_flat_reads = AsyncMock(side_effect=RuntimeError("graph unavailable"))
    assert await service.warm_browse_plans() == 11
    service.graph_provider.kh_warm_flat_reads.assert_awaited_once()
    assert service.get_nodes.await_count == 11


@pytest.mark.asyncio
async def test_a_sample_whose_app_its_user_switched_off_is_passed_over(service) -> None:
    """Demo data a user switched off leaves their gate, so every browse under it would be refused: the next App's sample is used."""
    other = {**SAMPLE, "userId": "u-2", "appId": "app-2", "groupId": "group-2", "recordId": "record-2"}
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE, other]
    service._excluded_apps = AsyncMock(side_effect=lambda user, org: frozenset({"app-1"}) if user == "u-1" else frozenset())
    assert await service.warm_browse_plans() == 11
    calls = [c.kwargs for c in service.get_nodes.await_args_list]
    assert {c["user_id"] for c in calls} == {"u-2"}
    assert {c.get("parent_id") for c in calls} == {None, "app-2", "group-2", "record-2"}


@pytest.mark.asyncio
async def test_no_browse_when_every_sample_is_switched_off(service) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    service._excluded_apps = AsyncMock(return_value=frozenset({"app-1"}))
    assert await service.warm_browse_plans() == 0
    service.get_nodes.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_read_is_made_inside_the_samples_own_org(service) -> None:
    """The keeper has no request, so nothing else binds an org: each sample's reads are bound to that sample's org only."""
    other = {**SAMPLE, "userId": "u-2", "orgId": "org-2", "appId": "app-2"}
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE, other]
    bound: list[tuple[str, str | None]] = []

    async def excluded(_user: str, org: str) -> frozenset[str]:
        bound.append((org, org_context.current_org_id()))
        return frozenset({"app-1"})

    async def get_nodes(*, org_id: str, **_kwargs: object) -> None:
        bound.append((org_id, org_context.current_org_id()))

    service._excluded_apps = excluded
    service.get_nodes = AsyncMock(side_effect=get_nodes)

    assert await service.warm_browse_plans() == 11

    assert bound[:2] == [("org-1", "org-1"), ("org-2", "org-2")]
    assert bound[2:] == [("org-2", "org-2")] * 11
    assert org_context.peek() is None


class _Opened(InMemoryRecordAccess):
    """Notes the org each open is bound to; ``hangs``: the open never answers."""

    hangs = False

    async def check_record_access_with_details(
        self, user_id: str, org_id: str, record_id: str, transaction: str | None = None
    ) -> dict[str, Any] | None:
        self.bound = org_context.current_org_id()
        if self.hangs:
            await asyncio.Event().wait()
        return await super().check_record_access_with_details(user_id, org_id, record_id, transaction)


@pytest.fixture
def opened(service) -> _Opened:
    access = _Opened()
    access.readable("u-1", "org-1", "record-1")
    access.serve(service.graph_provider)
    return access


@pytest.mark.asyncio
async def test_opening_a_record_is_warmed_in_the_samples_org(service, opened) -> None:
    """No browse makes the check of opening a record, so the sample's own record is opened for the sample user."""
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    assert await service.warm_browse_plans() == 11
    assert opened.asked_about == [("u-1", "org-1", "record-1")]
    assert opened.bound == "org-1"


@pytest.mark.asyncio
async def test_a_sample_without_a_record_opens_none_and_a_failing_open_stops_nothing(service, opened) -> None:
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [{**SAMPLE, "recordId": None}]
    await service.warm_browse_plans()
    assert opened.asked_about == []

    opened.failure = RuntimeError("graph unavailable")
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    service.get_nodes.reset_mock()
    assert await service.warm_browse_plans() == 11
    assert len(opened.asked_about) == 1
    assert service.get_nodes.await_count == 11


@pytest.mark.asyncio
async def test_a_record_open_that_never_answers_does_not_hold_up_the_browses(service, opened, monkeypatch) -> None:
    monkeypatch.setattr(knowledge_hub_service, "WARM_RECORD_OPEN_TIMEOUT_SECONDS", 0.01)
    service.graph_provider.get_knowledge_hub_warm_samples.return_value = [SAMPLE]
    opened.hangs = True
    assert await service.warm_browse_plans() == 11
