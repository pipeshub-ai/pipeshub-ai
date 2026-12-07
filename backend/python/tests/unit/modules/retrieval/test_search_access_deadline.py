"""Access-deadline isolation tests for ``RetrievalService``."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import retrieval_service as mod
from app.modules.retrieval.retrieval_service import (
    PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
    RetrievalService,
)
from app.services.graph_db.interface.graph_db_provider import (
    AccessCheck,
    AccessibleContainers,
)
from app.services.vector_db.models import VectorDBCapabilities
from app.utils.stage_timer import collect_spans
from tests.support.settle import settle

pytestmark = pytest.mark.asyncio

_RECORD: dict[str, object] = {
    "_key": "rec1",
    "id": "rec1",
    "recordName": "Runbook",
    "origin": "CONNECTOR",
    "connectorName": "Drive",
    "recordType": "FILE",
    "mimeType": "text/plain",
    "virtualRecordId": "vr1",
    "indexingStatus": "COMPLETED",
    "createdAtTimestamp": 1,
    "updatedAtTimestamp": 1,
    "sourceCreatedAtTimestamp": 1,
    "sourceLastModifiedTimestamp": 1,
}


def _point(vrid: str = "vr1") -> SimpleNamespace:
    return SimpleNamespace(
        id=f"pt-{vrid}",
        score=0.9,
        payload={
            "orgId": "o1",
            "virtualRecordId": vrid,
            "blockIndex": 0,
            "page_content": "how to roll back",
            "metadata": {
                "orgId": "o1",
                "recordId": "rec1",
                "virtualRecordId": vrid,
                "blockIndex": 0,
            },
        },
        degraded=None,
    )


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    mod._user_cache.clear()
    monkeypatch.delenv("SEARCH_ACCESS_DEADLINE_SECONDS", raising=False)
    monkeypatch.delenv("SEARCH_NARROW_ACCESS_FALLBACK", raising=False)
    yield
    mod._user_cache.clear()


@pytest.fixture
def service(
    mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store,
) -> RetrievalService:
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        registry = MagicMock()
        registry.strategy_name = "single"
        registry.resolve_for_query = AsyncMock(return_value=["records"])
        svc = RetrievalService(
            logger=logging.getLogger("test.search_access_deadline"),
            config_service=mock_config_service,
            collection_registry=registry,
            vector_db_service=mock_vector_db_service,
            graph_provider=mock_graph_provider,
            blob_store=mock_blob_store,
        )
    dense = AsyncMock()
    dense.aembed_query = AsyncMock(return_value=[0.1])
    svc.get_embedding_model_instance = AsyncMock(return_value=dense)
    mock_graph_provider.get_user_by_user_id.return_value = {
        "_key": "user-key", "email": "test@example.com",
    }
    mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
        return_value={"vr1": "rec1"},
    )
    mock_graph_provider.get_knowledge_hub_access_v3 = AsyncMock(
        return_value={"gated_app_ids": ["app1"]},
    )
    mock_graph_provider.get_records_by_record_ids = AsyncMock(
        return_value=[dict(_RECORD)],
    )
    mock_graph_provider.get_record_parent_adjacency = AsyncMock(return_value={})
    mock_graph_provider.check_access = AsyncMock(
        side_effect=lambda _user_key, _org_id, *, node_ids=(), virtual_record_ids=(), **_kwargs: AccessCheck(
            node_ids=frozenset(node_ids),
            records_by_vrid={v: "rec1" for v in virtual_record_ids if v == "vr1"},
        )
    )
    return svc


async def _search(svc: RetrievalService) -> dict[str, object]:
    return await svc.search_with_filters(
        queries=["how do I roll back"], user_id="u1", org_id="o1",
    )


async def test_hung_container_access_read_fails_fast_with_503_and_records_access_span(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    never = asyncio.Event()

    async def hung_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        await never.wait()
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_containers)
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])

    with collect_spans() as spans:
        result = await settle(_search(service))

    assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert result["status_code"] == 503
    assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
    assert mock_vector_db_service.query_nearest_points.await_count == 0
    assert "access" in spans


async def test_container_query_failed_fails_closed_without_legacy_vrid_fallback(
    service: RetrievalService, mock_vector_db_service,
) -> None:
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(fallback_reason="query_failed"),
    )
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(
        return_value={"vr1": "rec1"},
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])

    result = await _search(service)

    assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert result["status_code"] == 503
    assert service.graph_provider.get_accessible_virtual_record_ids.await_count == 0
    assert mock_vector_db_service.query_nearest_points.await_count == 0


async def test_container_backfill_gap_passes_timeout_to_vrid_and_fails_fast_on_timeout(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_timeouts: list[float | None] = []
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(fallback_reason="membership_not_backfilled:app1"),
    )

    async def vrid_with_timeout(
        *_args: object, timeout: float | None = None, **_kwargs: object,
    ) -> dict[str, str]:
        seen_timeouts.append(timeout)
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(
        side_effect=vrid_with_timeout,
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])

    ok_result = await _search(service)

    assert ok_result["status"] == Status.SUCCESS.value
    assert len(ok_result["searchResults"]) == 1
    assert ok_result["searchResults"][0]["metadata"]["virtualRecordId"] == "vr1"
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] is not None and 0 < seen_timeouts[0] <= 15.0

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    never = asyncio.Event()

    async def hung_vrid(*_args: object, **_kwargs: object) -> dict[str, str]:
        await never.wait()
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=hung_vrid)
    mock_vector_db_service.query_nearest_points.reset_mock()

    timed_out = await settle(_search(service))

    assert timed_out["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert timed_out["status_code"] == 503
    assert mock_vector_db_service.query_nearest_points.await_count == 0


async def test_hung_post_vector_check_access_returns_503_with_access_span(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])
    never = asyncio.Event()

    async def hung_check(*_args: object, **_kwargs: object) -> AccessCheck:
        await never.wait()
        return AccessCheck(node_ids=frozenset())

    service.graph_provider.check_access = AsyncMock(side_effect=hung_check)

    with collect_spans() as spans:
        spans_at_vector: list[int] = []

        async def vector_hits(*_args: object, **_kwargs: object) -> list[list[SimpleNamespace]]:
            spans_at_vector.append(len(spans["access"]))
            return [[_point()]]

        mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=vector_hits)
        result = await settle(_search(service))

    assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert result["status_code"] == 503
    assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
    assert service.graph_provider.check_access.await_count == 1
    assert "access" in spans
    assert spans_at_vector and len(spans["access"]) > spans_at_vector[0]


async def test_hung_search_lexical_access_budget_raises_permission_unavailable(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    service._capabilities = VectorDBCapabilities(supports_server_side_text_search=True)
    never = asyncio.Event()

    async def hung_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        await never.wait()
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_containers)

    with pytest.raises(PermissionVerificationUnavailableError):
        await settle(service.search_lexical(["rollback"], user_id="u1", org_id="o1"))


async def test_search_lexical_does_not_charge_sparse_embedding_to_access_budget(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    service._capabilities = VectorDBCapabilities(supports_server_side_text_search=True)
    now = [100.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])

    async def slow_legs(_queries: list[str]) -> list[tuple[object, str]]:
        now[0] += 10.0
        return [(None, "rollback")]

    seen_timeouts: list[float | None] = []

    async def containers_with_timeout(
        *_args: object, timeout: float | None = None, **_kwargs: object,
    ) -> AccessibleContainers:
        seen_timeouts.append(timeout)
        return AccessibleContainers(app_ids=frozenset({"app1"}))

    service._lexical_legs = AsyncMock(side_effect=slow_legs)  # type: ignore[method-assign]
    service._lexical_fan_out = AsyncMock(return_value=([("records", [[_point()]])], 0))  # type: ignore[method-assign]
    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=containers_with_timeout)
    service.graph_provider.filter_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})

    result = await service.search_lexical(["rollback"], user_id="u1", org_id="o1")

    assert len(result.hits) == 1 and [h.virtual_record_id for h in result.hits[0]] == ["vr1"]
    assert seen_timeouts == [pytest.approx(0.05)]


async def test_resolve_selection_cold_caller_timeout_returns_503_permission_unavailable(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    never = asyncio.Event()

    async def hung_user(*_args: object, **_kwargs: object) -> object:
        await never.wait()
        return None

    service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=hung_user)

    with collect_spans() as spans:
        result = await settle(service.search_with_filters(
            queries=["how do I roll back"],
            user_id="u1",
            org_id="o1",
            filter_groups={"recordGroups": ["rg1"]},
        ))

    assert result["status_code"] == 503
    assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
    assert "access" in spans


async def test_record_id_retry_uses_post_vector_allowance_after_pre_budget_spent(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "1.0")
    now = [100.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(deadline_mod.time, "monotonic", lambda: now[0])

    async def scope_spending_pre_budget(
        *_args: object, **_kwargs: object,
    ) -> AccessibleContainers:
        now[0] += 1.0  # Spend the entire pre-vector deadline during scope resolution.
        return AccessibleContainers(app_ids=frozenset({"app1"}))

    seen_vrid_timeouts: list[float | None] = []

    async def vrid_retry(
        *_args: object, timeout: float | None = None, **_kwargs: object,
    ) -> dict[str, str]:
        seen_vrid_timeouts.append(timeout)
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=scope_spending_pre_budget)
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=vrid_retry)
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"}),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    with (
        deadline_mod.deadline_after(15.0),
        patch.object(RetrievalService, "_narrow_shortfall", staticmethod(lambda **_kw: True)),
    ):
        result = await _search(service)

    assert result["status"] == Status.SUCCESS.value
    assert len(result["searchResults"]) == 1
    assert seen_vrid_timeouts and seen_vrid_timeouts[0] is not None and seen_vrid_timeouts[0] > 0


async def test_record_id_notices_do_not_starve_or_fail_search_on_timeout(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.0")
    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 0.05)

    order: list[str] = []
    never = asyncio.Event()

    async def check_then_record(*_args: object, **_kwargs: object) -> AccessCheck:
        order.append("check_access")
        return AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"})

    async def hung_notice_gate(*_args: object, **_kwargs: object) -> dict[str, object]:
        order.append("notice_gate")
        await never.wait()
        return {"gated_app_ids": ["app1"]}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})
    service.graph_provider.check_access = AsyncMock(side_effect=check_then_record)
    service.graph_provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=hung_notice_gate)
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    with deadline_mod.deadline_after(15.0):
        result = await settle(service.search_with_filters(
            queries=["how do I roll back"],
            user_id="u1",
            org_id="o1",
            time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
        ))

    assert result["status"] == Status.SUCCESS.value
    assert len(result["searchResults"]) == 1
    assert "accessNotices" not in result
    assert order == ["check_access", "notice_gate"]


async def test_optional_notice_hung_cleanup_detaches_outside_response_path(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.permissions import access_status
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.0")
    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 0.05)

    allow_cleanup = asyncio.Event()
    gate_cancelled = asyncio.Event()
    apps_cancelled = asyncio.Event()

    async def hung_cleanup_gate(*_args: object, **_kwargs: object) -> dict[str, object]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            gate_cancelled.set()
            await allow_cleanup.wait()
            raise
        return {}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"}),
    )
    service.graph_provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=hung_cleanup_gate)
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    try:
        with deadline_mod.deadline_after(15.0):
            result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
            ))
        assert result["status"] == Status.SUCCESS.value
        assert len(result["searchResults"]) == 1
        assert "accessNotices" not in result
        assert len(mod._BACKGROUND_NOTICE_TASKS) >= 1
        await asyncio.sleep(0)
        assert gate_cancelled.is_set()
    finally:
        allow_cleanup.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert mod._BACKGROUND_NOTICE_TASKS == set()

    # Verify _notice_apps also stops at its wait budget without awaiting cancellation cleanup.
    allow_cleanup.clear()

    async def hung_cleanup_apps(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            apps_cancelled.set()
            await allow_cleanup.wait()
            raise
        return []

    service.graph_provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={"gated_app_ids": ["app1"]})
    try:
        with (
            deadline_mod.deadline_after(15.0),
            patch.object(access_status, "read_apps", AsyncMock(side_effect=hung_cleanup_apps)),
        ):
            apps_result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
            ))
        assert apps_result["status"] == Status.SUCCESS.value
        assert "accessNotices" not in apps_result
        assert len(mod._BACKGROUND_NOTICE_TASKS) == 1
        await asyncio.sleep(0)
        assert apps_cancelled.is_set()
    finally:
        allow_cleanup.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert mod._BACKGROUND_NOTICE_TASKS == set()


async def test_hung_post_vector_check_access_cleanup_returns_503_before_route_deadline(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_cleanup_check(*_args: object, **_kwargs: object) -> AccessCheck:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise
        return AccessCheck(node_ids=frozenset())

    service.graph_provider.check_access = AsyncMock(side_effect=hung_cleanup_check)

    try:
        with deadline_mod.deadline_after(15.0):
            async with asyncio.timeout(15.0):
                result = await settle(_search(service))
        assert result["status_code"] == 503
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert not allow_cleanup.is_set()
        assert len(deadline_mod._DETACHED_TIMED_OUT_TASKS) == 1
        await asyncio.sleep(0)
        assert cleanup_started.is_set()
    finally:
        allow_cleanup.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()


async def test_hung_pre_vector_access_cleanup_returns_503_before_route_deadline(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_cleanup_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_cleanup_containers)

    try:
        with deadline_mod.deadline_after(15.0):
            async with asyncio.timeout(15.0):
                result = await settle(_search(service))
        assert result["status_code"] == 503
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert not allow_cleanup.is_set()
        assert len(mod._BACKGROUND_ACCESS_TASKS) == 1
        await asyncio.sleep(0)
        assert cleanup_started.is_set()
    finally:
        allow_cleanup.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert mod._BACKGROUND_ACCESS_TASKS == set()


async def test_end_turn_does_not_block_on_hung_optional_notice_lookup(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.org_context import for_org
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.utils import request_deadline as deadline_mod
    from app.utils import turn_memo

    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 0.05)

    provider = Neo4jProvider(logger=logging.getLogger("test.neo4j"), config_service=MagicMock())
    provider.client = AsyncMock()
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_notice_query(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise
        return []

    provider.client.execute_query = AsyncMock(side_effect=hung_notice_query)
    service.graph_provider = provider

    with for_org("o1", job="t"):
        lookups = turn_memo.begin_turn()
        try:
            with deadline_mod.deadline_after(15.0):
                apps = await settle(service._notice_app_ids(None, {"_key": "uk1"}, "o1", None))
            assert apps == frozenset()
            await settle(turn_memo.end_turn(lookups))
            await asyncio.sleep(0)
            assert cleanup_started.is_set()
        finally:
            allow_cleanup.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert mod._BACKGROUND_NOTICE_TASKS == set()
        assert turn_memo._DETACHED_TURN_TASKS == set()


async def test_narrowing_later_chunks_and_fusion_get_fresh_access_budget(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "15.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    plan = VectorNarrowing(key="virtualRecordId", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    records_by_key = {
        "rec1": dict(_RECORD),
        "rec2": {**_RECORD, "_key": "rec2", "id": "rec2", "virtualRecordId": "vr2"},
    }
    service.graph_provider.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, _org: [records_by_key[i] for i in ids if i in records_by_key],
    )
    container_timeouts: list[float | None] = []
    check_timeouts: list[float | None] = []

    async def containers_with_timeout(*_args: object, timeout: float | None = None, **_kwargs: object) -> AccessibleContainers:
        container_timeouts.append(timeout)
        return AccessibleContainers(app_ids=frozenset({"app1"}))

    async def check_with_timeout(*_args: object, virtual_record_ids=(), timeout: float | None = None, **_kwargs: object) -> AccessCheck:
        check_timeouts.append(timeout)
        vrids = list(virtual_record_ids)
        granted_vrids = {v: ("rec1" if v == "vr1" else "rec2") for v in vrids if v in ("vr1", "vr2")}
        return AccessCheck(node_ids=frozenset(granted_vrids.values()), records_by_vrid=granted_vrids)

    vector_calls = 0

    async def vector_by_chunk(*_args: object, **_kwargs: object) -> list[list[SimpleNamespace]]:
        nonlocal vector_calls
        vector_calls += 1
        if vector_calls == 1:
            now[0] += 17.0  # Spend past Chunk 1's 15s access deadline while 13s remain for narrowing.
            return [[_point("vr1")]]
        if vector_calls == 2:
            p2 = _point("vr2")
            p2.payload["metadata"]["recordId"] = "rec2"
            return [[p2]]
        return [[_point("vr1")]]

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=containers_with_timeout)
    service.graph_provider.check_access = AsyncMock(side_effect=check_with_timeout)
    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=vector_by_chunk)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        result = await service.search_with_filters(
            queries=["how do I roll back"],
            user_id="u1",
            org_id="o1",
            filter_groups={"projectApps": ["app1"]},
        )

    assert result["status"] == Status.SUCCESS.value
    assert len(container_timeouts) == 3
    assert len(check_timeouts) == 3
    assert container_timeouts[1] == pytest.approx(13.0 * 0.4)
    assert container_timeouts[2] == pytest.approx(13.0 * 0.4)
    assert all(t is not None and 0 < t <= 13.0 for t in check_timeouts[1:])


async def test_narrowing_preserves_verified_chunks_and_marks_incomplete_when_time_runs_out_between_passes(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "15.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    plan = VectorNarrowing(key="virtualRecordId", values=["v1", "v2", "v3"], chunks=[["c1"], ["c2"], ["c3"]])
    records_by_key = {
        "rec1": dict(_RECORD),
        "rec2": {**_RECORD, "_key": "rec2", "id": "rec2", "virtualRecordId": "vr2"},
    }

    async def records_and_expire_after_chunk2(ids: list[str], _org: str) -> list[dict[str, object]]:
        if "rec2" in ids:
            now[0] += 16.0  # Exhaust 30s narrowing window after Chunk 2 verifies, before Chunk 3 starts.
        return [records_by_key[i] for i in ids if i in records_by_key]

    service.graph_provider.get_records_by_record_ids = AsyncMock(side_effect=records_and_expire_after_chunk2)
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )

    async def check_by_vrid(*_args: object, virtual_record_ids=(), **_kwargs: object) -> AccessCheck:
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids if v in ("vr1", "vr2")}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    service.graph_provider.check_access = AsyncMock(side_effect=check_by_vrid)

    calls = 0

    async def chunks_until_deadline(*_args: object, **_kwargs: object) -> list[list[SimpleNamespace]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            now[0] += 15.0  # Chunk 1 finishes inside 30s narrowing window.
            return [[_point("vr1")]]
        p2 = _point("vr2")
        p2.payload["metadata"]["recordId"] = "rec2"
        return [[p2]]

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=chunks_until_deadline)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        result = await service.search_with_filters(
            queries=["how do I roll back"],
            user_id="u1",
            org_id="o1",
            filter_groups={"projectApps": ["app1"]},
        )

    assert result["status"] == Status.SUCCESS.value
    assert result["narrowingIncomplete"] is True
    assert len(result["searchResults"]) == 2
    assert mock_vector_db_service.query_nearest_points.await_count == 2

    # Also verify a later chunk whose access budget runs out as narrowing expires keeps verified Chunk 1 hits.
    now[0] = 100.0
    calls = 0
    service.graph_provider.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, _org: [records_by_key[i] for i in ids if i in records_by_key],
    )

    async def expire_inside_chunk2_vector(*_args: object, **_kwargs: object) -> list[list[SimpleNamespace]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            now[0] += 15.0
            return [[_point("vr1")]]
        now[0] += 16.0  # Expires remaining narrowing time right before Chunk 2 post-vector access check.
        p2 = _point("vr2")
        p2.payload["metadata"]["recordId"] = "rec2"
        return [[p2]]

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=expire_inside_chunk2_vector)
    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        expired = await service.search_with_filters(
            queries=["how do I roll back"],
            user_id="u1",
            org_id="o1",
            filter_groups={"projectApps": ["app1"]},
        )

    assert expired["status"] == Status.SUCCESS.value
    assert expired["narrowingIncomplete"] is True
    assert len(expired["searchResults"]) == 1


async def test_search_lexical_unscoped_container_hits_forward_timeout_to_check_access(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.org_context import for_org
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.5")
    service._capabilities = VectorDBCapabilities(supports_server_side_text_search=True)
    provider = Neo4jProvider(logger=logging.getLogger("test.neo4j"), config_service=MagicMock())
    seen_check_calls: list[tuple[str, str, float | None, object]] = []

    async def fake_check_access(
        user_key: str,
        org_id: str,
        *,
        connector_ids: object = None,
        timeout: float | None = None,
        **_kwargs: object,
    ) -> AccessCheck:
        seen_check_calls.append((user_key, org_id, timeout, connector_ids))
        return AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"})

    provider.get_org_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]
    provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "id": "uk1"})  # type: ignore[method-assign]
    provider.get_accessible_containers = AsyncMock(  # type: ignore[method-assign]
        return_value=AccessibleContainers(
            app_ids=frozenset({"app1"}),
            scope_connector_ids=frozenset({"app1"}),
        ),
    )
    provider.check_access = AsyncMock(side_effect=fake_check_access)  # type: ignore[method-assign]
    service.graph_provider = provider
    service._lexical_legs = AsyncMock(return_value=[(None, "rollback")])  # type: ignore[method-assign]
    service._lexical_fan_out = AsyncMock(return_value=([("records", [[_point("vr1")]])], 0))  # type: ignore[method-assign]

    with for_org("o1", job="t"):
        result = await service.search_lexical(
            ["rollback"], user_id="u1", org_id="o1", filter_groups={"apps": ["app1"]},
        )

    assert len(result.hits) == 1 and [h.virtual_record_id for h in result.hits[0]] == ["vr1"]
    assert len(seen_check_calls) == 1
    user_key, org_id, timeout_used, connector_ids = seen_check_calls[0]
    assert (user_key, org_id) == ("uk1", "o1")
    assert connector_ids == frozenset({"app1"})
    assert timeout_used is not None and 0 < timeout_used <= 2.5
